# ==============================================================================
# UZMAN AJAN 2: ENVANTER ANALİZ AJANI — INVENTORY AGENT (inventory_agent.py)
# Amacı:
# 1) Kritik stok tespit edilen ürünün son dönem tüketim hızını Python tool'u ile
#    hatasız şekilde hesaplamak.
# 2) Stoğun kaç gün yeteceğini ve hedef stoğa ulaşmak için kaç adet sipariş
#    edilmesi gerektiğini belirleyip Pydantic InventoryAnalysis çıktısı üretmek.
# ==============================================================================

from typing import Literal, Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.db.repository import ProcurementRepository
from src.schemas.models import InventoryAnalysis
from src.schemas.state import ProcurementState
from src.tools.inventory_tools import create_inventory_tools


class InventoryNarrative(BaseModel):
    """LLM kullanıldığında modelden sadece yorum ve aciliyet değerlendirmesi alırız."""

    urgency: Literal["low", "medium", "high", "critical"] = Field(
        ...,
        description="Stok durumuna göre aciliyet seviyesi",
    )
    reasoning: str = Field(..., min_length=1, description="Kısa Türkçe karar gerekçesi")


def run_inventory_agent(
    state: ProcurementState,
    repo: ProcurementRepository,
    llm: Optional[BaseChatModel] = None,
) -> dict:
    """
    LangGraph grafının ilk düğümüdür.
    Önce güvenli Python aracını çağırarak sayısal stok hesabını yapar;
    ardından (varsa LLM ile, yoksa deterministik olarak) InventoryAnalysis üretir.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]

    # Güvenli Tool Factory: tenant_id kapalı kapsamda (closure) sabitlenir
    tools = {t.name: t for t in create_inventory_tools(repo=repo, tenant_id=tenant_id)}
    metrics = tools["analyze_stock_consumption"].invoke({"product_id": product_id, "days": 30})

    if not metrics.get("found"):
        error_msg = f"Inventory Agent: '{product_id}' kodlu ürün '{tenant_id}' şirketi için bulunamadı."
        return {
            "inventory_analysis": None,
            "current_step": "inventory_failed",
            "errors": [error_msg],
            "audit_log": [error_msg],
        }

    # Sayısal alanlar her zaman Python aracından gelir; LLM bunları değiştiremez!
    urgency = metrics["suggested_urgency"]
    days_left = metrics["days_until_stockout"]
    days_text = f"{days_left} gün" if days_left is not None else "tüketim verisi yok"
    open_qty = int(metrics.get("open_order_quantity", 0))
    if metrics["current_stock"] <= metrics["reorder_point"]:
        stock_status_text = (
            f"Mevcut stok ({metrics['current_stock']} adet) kritik eşiğin "
            f"({metrics['reorder_point']} adet) altında veya eşit."
        )
    else:
        stock_status_text = (
            f"Mevcut stok ({metrics['current_stock']} adet) kritik eşiğin "
            f"({metrics['reorder_point']} adet) üzerinde (sağlıklı seviye)."
        )
    open_order_text = (
        f" Açık siparişlerde bekleyen {open_qty} adet bulunuyor (etkin stok: {metrics.get('effective_stock', metrics['current_stock'])} adet)."
        if open_qty > 0
        else ""
    )
    order_text = (
        f"Hedef stok ({metrics['target_stock']} adet) için {metrics['recommended_quantity']} adet sipariş önerildi."
        if metrics["recommended_quantity"] > 0
        else f"Hedef stok ({metrics['target_stock']} adet) açık siparişlerle zaten karşılandığı için yeni sipariş gerekmiyor."
    )
    reasoning = (
        f"{stock_status_text}{open_order_text} Günlük ortalama tüketim {metrics['daily_burn_rate']} adet; "
        f"tahmini tükenme süresi: {days_text}. {order_text}"
    )

    if llm is not None:
        system_prompt = (
            "Sen kurumsal envanter analisti bir ajansın. "
            "Verilen sayısal stok metriklerini yorumlayarak aciliyet seviyesi (urgency) "
            "ve kısa, net bir Türkçe gerekçe (reasoning) üret. Sayıları değiştirme."
        )
        user_prompt = f"Stok Analiz Metrikleri: {metrics}"
        structured_llm = llm.with_structured_output(InventoryNarrative)
        narrative: InventoryNarrative = structured_llm.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        )
        urgency = narrative.urgency
        reasoning = narrative.reasoning

    analysis = InventoryAnalysis(
        tenant_id=tenant_id,
        product_id=metrics["product_id"],
        product_name=metrics["product_name"],
        current_stock=metrics["current_stock"],
        reorder_point=metrics["reorder_point"],
        daily_burn_rate=metrics["daily_burn_rate"],
        days_until_stockout=metrics["days_until_stockout"],
        recommended_quantity=metrics["recommended_quantity"],
        urgency=urgency,
        reasoning=reasoning,
    )

    return {
        "inventory_analysis": analysis,
        "current_step": "inventory_analyzed",
        "audit_log": [
            f"Inventory Agent: {analysis.product_id} için önerilen miktar={analysis.recommended_quantity} "
            f"adet, aciliyet={analysis.urgency} (tüketim={analysis.daily_burn_rate}/gün)."
        ],
    }
