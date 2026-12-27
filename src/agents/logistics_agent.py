# ==============================================================================
# UZMAN AJAN 5: LOJİSTİK VE SİPARİŞ AJANI — LOGISTICS AGENT (logistics_agent.py)
# Amacı:
# 1) Human-in-the-Loop (yetkili onayı) aşamasından "approved" kararı çıktıktan
#    sonra resmi satın alma siparişini veritabanına kaydetmektir.
# 2) Derinlemesine Savunma (Defense-in-Depth): Yetkili onayı yoksa veya kiracı
#    (tenant_id) uyuşmazlığı varsa ASLA sipariş oluşturmaz, güvenli hata döndürür.
# 3) Sipariş numarası, tutar ve teslimat tarihi gibi kritik verileri deterministik
#    Python/veritabanı araçlarıyla üretir (LLM bunları asla uyduramaz).
#
# Kısa Python Rehberi:
# - class SinifAdi(BaseModel): Pydantic doğrulamalı bir veri şablonu tanımlar.
# - def fonksiyon_adi(...) -> dict: Girdi alıp sözlük (dict) döndüren fonksiyon.
# - Optional[Tip]: Değer o tipte olabilir veya "None" (boş) olabilir demektir.
# - dict: Anahtar -> değer çiftleri tutan Python sözlük veri yapısıdır.
# ==============================================================================

from typing import Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.db.repository import ProcurementRepository
from src.schemas.models import LogisticsOrder
from src.schemas.state import ProcurementState
from src.tools.logistics_tools import create_logistics_tools


class LogisticsSummary(BaseModel):
    """LLM kullanıldığında sadece kısa Türkçe sevkiyat/takip notu üretmek için şema."""

    # Field(..., min_length=1): Boş metin üretilmesini engelleyen zorunlu alan kuralı
    dispatch_note: str = Field(..., min_length=1, description="Kısa Türkçe sevkiyat ve takip notu")


def run_logistics_agent(
    state: ProcurementState,
    repo: ProcurementRepository,
    llm: Optional[BaseChatModel] = None,
) -> dict:
    """
    LangGraph grafında yetkili onayı ('approved') alındıktan sonra çalışır.
    Güvenlik doğrulamalarını geçtikten sonra Python araçlarıyla resmi sipariş
    kaydı (LogisticsOrder) oluşturur ve siparişin DB'den okunabildiğini doğrular.
    """
    tenant_id = state["tenant_id"]
    approval = state.get("approval")
    recommendation = state.get("recommendation")

    # 1. GÜVENLİK KONTROLÜ (Defense-in-Depth): Yetkili onayı olmadan ASLA sipariş açma!
    if approval is None or approval.status != "approved":
        current_approval = approval.status if approval is not None else "None"
        error_msg = (
            f"Logistics Agent Engeli: Yetkili onayı olmadan sipariş oluşturulamaz "
            f"(mevcut onay durumu: {current_approval})."
        )
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_blocked",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    # 2. GÜVENLİK KONTROLÜ: Satın alma önerisi yoksa sipariş oluşturulamaz.
    if recommendation is None:
        error_msg = "Logistics Agent Engeli: Onaylanacak satın alma önerisi (recommendation) bulunamadı."
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_blocked",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    # 3. GÜVENLİK KONTROLÜ (Multi-Tenant İzolasyon): Önerideki şirket ile State şirketi aynı olmalı.
    if recommendation.tenant_id != tenant_id:
        error_msg = (
            f"Logistics Agent Engeli: Multi-Tenant uyuşmazlığı! State şirketi='{tenant_id}', "
            f"öneri şirketi='{recommendation.tenant_id}'."
        )
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_blocked",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    # 4. GÜVENLİK KONTROLÜ: Sipariş yazılmadan hemen önce tedarikçi ve toplam tutar
    # onaylanan değerlerle birebir karşılaştırılır; fark varsa ASLA sipariş oluşturulmaz.
    expected_sup_id = getattr(approval, "approved_supplier_id", None)
    expected_total = getattr(approval, "approved_grand_total", None)
    if expected_sup_id is not None and recommendation.selected_supplier_id != expected_sup_id:
        error_msg = (
            f"Onay güvenliği engeli: Onaylanan tedarikçi ({expected_sup_id}) ile "
            f"sipariş verisi ({recommendation.selected_supplier_id}) uyuşmuyor; sipariş oluşturulmadı."
        )
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_blocked",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }
    if (
        expected_total is not None
        and abs(float(recommendation.cost_breakdown.grand_total) - float(expected_total)) > 0.01
    ):
        error_msg = (
            f"Onay güvenliği engeli: Onaylanan toplam tutar ({expected_total}) ile "
            f"sipariş tutarı ({recommendation.cost_breakdown.grand_total}) uyuşmuyor; sipariş oluşturulmadı."
        )
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_blocked",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    # Güvenli Tool Factory: tenant_id kapalı kapsamda (closure) sabitlenir; dışarıdan değiştirilemez.
    tools = {t.name: t for t in create_logistics_tools(repo=repo, tenant_id=tenant_id)}
    create_order_tool = tools["create_purchase_order_tool"]
    get_status_tool = tools["get_order_status_tool"]

    # Resmi siparişi deterministik Python/veritabanı aracı üzerinden oluştur
    initiated_by_user_id = state.get("initiated_by_user_id")  # type: ignore[arg-type]
    approved_by_user_id = getattr(approval, "approver_user_id", None)
    order_dict = create_order_tool.invoke(
        {
            "product_id": recommendation.product_id,
            "supplier_id": recommendation.selected_supplier_id,
            "quantity": recommendation.quantity,
            "grand_total": recommendation.cost_breakdown.grand_total,
            "lead_time_days": recommendation.expected_delivery_days,
            "currency": recommendation.cost_breakdown.currency,
            "thread_id": state.get("thread_id"),
            "initiated_by_user_id": initiated_by_user_id,
            "approved_by_user_id": approved_by_user_id,
        }
    )
    # "**order_dict" sözlükteki tüm anahtarları Pydantic LogisticsOrder alanlarına eşler ve doğrular
    order = LogisticsOrder(**order_dict)

    # Oluşturulan siparişin veritabanından gerçekten okunabildiğini (tenant izolasyonuyla) doğrula
    status_check = get_status_tool.invoke({"order_id": order.order_id})
    if not status_check.get("found"):
        error_msg = (
            f"Logistics Agent Hatası: Oluşturulan sipariş ({order.order_id}) "
            f"veritabanından doğrulanamadı."
        )
        return {
            "logistics_order": None,
            "status": "failed",
            "current_step": "logistics_verification_failed",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    approver_label = approval.approver_name or "Yetkili"
    dispatch_note = (
        f"Onaylayan: {approver_label}. Sipariş oluşturuldu, tedarikçiye henüz iletilmedi. "
        f"Tahmini teslimat tarihi: {order.estimated_delivery_date}."
    )

    # Opsiyonel LLM yalnızca sevkiyat/takip açıklamasını zenginleştirir; sipariş verilerine dokunamaz
    if llm is not None:
        system_prompt = (
            "Sen kurumsal lojistik ve sipariş takip ajanısın. Verilen resmi sipariş kaydı için "
            "kısa, net bir Türkçe sevkiyat ve takip notu (dispatch_note) yaz. "
            "Sipariş numarasını, tutarı veya tarihi değiştirme."
        )
        user_prompt = (
            f"Sipariş No: {order.order_id}, Ürün: {order.product_id}, "
            f"Tedarikçi: {recommendation.selected_supplier_name} ({order.supplier_id}), "
            f"Miktar: {order.quantity}, Toplam: {order.grand_total} {order.currency}, "
            f"Tahmini Teslimat: {order.estimated_delivery_date}, Onaylayan: {approver_label}"
        )
        structured_llm = llm.with_structured_output(LogisticsSummary)
        summary: LogisticsSummary = structured_llm.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        )
        dispatch_note = summary.dispatch_note

    return {
        "logistics_order": order,
        "status": "completed",
        "current_step": "order_created",
        "audit_log": [
            f"Logistics Agent: Resmi sipariş oluşturuldu ({order.order_id}) — "
            f"Tedarikçi={order.supplier_id}, Miktar={order.quantity}, "
            f"Toplam={order.grand_total} {order.currency}, "
            f"Tahmini Teslimat={order.estimated_delivery_date}. {dispatch_note}"
        ],
    }
