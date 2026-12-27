# ==============================================================================
# UZMAN AJAN 4: SATIN ALMA KARAR AJANI — PROCUREMENT AGENT (procurement_agent.py)
# Amacı:
# 1) Paralel kollardan gelen Tedarikçi Tekliflerini (SupplierQuote) ve Sözleşme
#    Maddelerini (ContractClause) tek masada birleştirmek.
# 2) Sözleşmeden doğan indirim oranlarını uygulayıp KDV ve Genel Toplamı
#    KESİNLİKLE Python araçlarıyla (calculate_order_cost & check_budget_compliance)
#    hesaplamak.
# 3) Bütçeye uyan en iyi satın alma önerisini (PurchaseRecommendation) hazırlamak;
#    uygun aday yoksa 'recommendation=None' döndürerek Router'ın geri döngüyü
#    tetiklemesini sağlamak.
# ==============================================================================

from datetime import datetime, timezone
from typing import Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.db.repository import ProcurementRepository
from src.schemas.models import (
    ContractClause,
    CostBreakdown,
    PurchaseRecommendation,
    SupplierComparisonItem,
    SupplierQuote,
)
from src.schemas.state import ProcurementState
from src.tools.procurement_tools import create_procurement_tools


class ProcurementNarrative(BaseModel):
    """LLM kullanıldığında tedarikçi seçimi, gerekçe ve risk notları için şema."""

    selected_supplier_id: str = Field(..., min_length=1)
    justification: str = Field(..., min_length=1)
    risk_notes: list[str] = Field(default_factory=list)


def _format_money_tr(value: float, currency: str = "TRY") -> str:
    """Tutarı Türkçe para biçiminde (ör. 23.587,20 TL) döndürür."""
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    unit = "TL" if currency.upper() == "TRY" else currency.upper()
    return f"{formatted} {unit}"


def _match_supplier_contract_benefits(
    supplier_id: str,
    clauses: list[ContractClause],
    product_id: Optional[str] = None,
) -> tuple[float, list[str], Optional[int]]:
    """
    Belirli bir tedarikçiye ait aktif sözleşme maddelerinden, ürün kapsamına
    (product_scope: ['all'] veya ilgili product_id) uyan en yüksek indirim oranını,
    ödeme vadesini ve tüm kaynak referanslarını (citation) toplar.
    """
    def _matches_product(clause: ContractClause) -> bool:
        if product_id is None:
            return True
        scope = [s.strip().lower() for s in (clause.product_scope or ["all"])]
        return "all" in scope or product_id.strip().lower() in scope

    supplier_clauses = [
        c for c in clauses
        if c.supplier_id == supplier_id and _matches_product(c)
    ]
    if not supplier_clauses:
        return 0.0, [], None

    discount_rates = [c.discount_rate for c in supplier_clauses if c.discount_rate is not None]
    best_discount = max(discount_rates) if discount_rates else 0.0

    payment_days = [c.payment_terms_days for c in supplier_clauses if c.payment_terms_days is not None]
    best_payment_terms = max(payment_days) if payment_days else None

    citations = list(dict.fromkeys(c.citation for c in supplier_clauses))
    return best_discount, citations, best_payment_terms


def run_procurement_agent(
    state: ProcurementState,
    repo: ProcurementRepository,
    llm: Optional[BaseChatModel] = None,
) -> dict:
    """
    LangGraph grafında paralel kolların (Supplier + Contract) birleşiminden sonra çalışır.
    Tüm para ve bütçe hesaplarını Python tool'larıyla yapıp PurchaseRecommendation üretir.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]
    inventory = state.get("inventory_analysis")
    quotes: list[SupplierQuote] = state.get("supplier_quotes") or []
    clauses: list[ContractClause] = state.get("contract_clauses") or []

    if inventory is None or not quotes:
        raw_quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id) if inventory is not None else []
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if inventory is None:
            reason_tr = "Ürün envanterde bulunamadığı için talep oluşturulamadı."
        elif not raw_quotes:
            reason_tr = "Bu ürün için kayıtlı bir tedarikçi teklifi bulunamadı."
        elif all(q.valid_until < today_str for q in raw_quotes):
            reason_tr = "Tüm tedarikçi tekliflerinin geçerlilik süresi dolmuş."
        else:
            reason_tr = "Uygun tedarikçi teklifi bulunamadı (teslim süresi veya en az alım adedi şartı karşılanmadı)."
        return {
            "recommendation": None,
            "current_step": "procurement_no_quotes",
            "errors": [reason_tr],
            "audit_log": [
                f"Procurement Agent: {reason_tr}"
            ],
        }

    quantity = inventory.recommended_quantity
    product = repo.get_product(tenant_id=tenant_id, product_id=product_id)

    # Ürünün birim bütçe limiti varsa KDV (%20) dahil toplam bütçe tavanını hesapla
    max_total_budget: Optional[float] = None
    if product is not None and product.unit_budget_limit is not None:
        max_total_budget = round(product.unit_budget_limit * quantity * 1.20, 2)

    proc_tools = {t.name: t for t in create_procurement_tools()}
    calc_tool = proc_tools["calculate_order_cost"]
    budget_tool = proc_tools["check_budget_compliance"]

    # Her teklif için para birimi uyumluluğu + sözleşme indirimi + Python maliyet + bütçe kontrolü
    base_currency = "TRY"
    candidates: list[dict] = []
    rejected_for_budget: list[str] = []
    over_budget_items: list[SupplierComparisonItem] = []
    currency_mismatch_items: list[SupplierComparisonItem] = []

    for quote in quotes:
        quote_currency = (quote.currency or "TRY").strip().upper()
        if quote_currency != base_currency:
            currency_mismatch_items.append(
                SupplierComparisonItem(
                    supplier_id=quote.supplier_id,
                    supplier_name=quote.supplier_name,
                    unit_price=quote.unit_price,
                    grand_total=None,
                    discount_rate=0.0,
                    lead_time_days=quote.lead_time_days,
                    moq=quote.moq,
                    reliability_score=quote.reliability_score,
                    status="filtered_out",
                    reason=(
                        f"Para birimi uyuşmazlığı: {quote_currency} teklifi "
                        f"{base_currency} baz para birimiyle doğrudan karşılaştırılamaz."
                    ),
                )
            )
            continue

        discount_rate, citations, payment_days = _match_supplier_contract_benefits(
            supplier_id=quote.supplier_id,
            clauses=clauses,
            product_id=product_id,
        )
        cost_dict = calc_tool.invoke(
            {
                "unit_price": quote.unit_price,
                "quantity": quantity,
                "discount_rate": discount_rate,
                "tax_rate": 20.0,
                "currency": quote.currency,
            }
        )
        breakdown = CostBreakdown(**cost_dict)

        within_budget = True
        if max_total_budget is not None:
            budget_check = budget_tool.invoke(
                {"grand_total": breakdown.grand_total, "max_budget": max_total_budget}
            )
            within_budget = bool(budget_check["within_budget"])

        if not within_budget:
            rejected_for_budget.append(
                f"{quote.supplier_id} (toplam {breakdown.grand_total} > bütçe {max_total_budget})"
            )
            over_budget_items.append(
                SupplierComparisonItem(
                    supplier_id=quote.supplier_id,
                    supplier_name=quote.supplier_name,
                    unit_price=quote.unit_price,
                    grand_total=breakdown.grand_total,
                    discount_rate=discount_rate,
                    lead_time_days=quote.lead_time_days,
                    moq=quote.moq,
                    reliability_score=quote.reliability_score,
                    status="over_budget",
                    reason=f"Bütçe tavanını ({_format_money_tr(max_total_budget, quote.currency)}) aşıyor.",
                )
            )
            continue

        candidates.append(
            {
                "quote": quote,
                "breakdown": breakdown,
                "citations": citations,
                "payment_days": payment_days,
            }
        )

    if not candidates:
        base_currencies = {(q.currency or "TRY").strip().upper() for q in quotes}
        if currency_mismatch_items and not over_budget_items:
            reason_tr = "Tüm tedarikçi teklifleri TRY dışında bir para biriminde olduğu için karşılaştırılamadı."
        elif over_budget_items:
            reason_tr = "Tüm tedarikçi teklifleri belirlenen bütçe sınırını aşıyor."
        else:
            reason_tr = f"Değerlendirilebilecek uygun teklif kalmadı ({', '.join(sorted(base_currencies))})."
        return {
            "recommendation": None,
            "current_step": "procurement_over_budget",
            "errors": [reason_tr],
            "audit_log": [
                f"Procurement Agent: {reason_tr} -> "
                + ", ".join(rejected_for_budget)
            ],
        }

    # En düşük genel toplamı (eşitlikte en yüksek güvenilirlik skorunu) deterministik olarak seç
    candidates.sort(
        key=lambda c: (c["breakdown"].grand_total, -c["quote"].reliability_score)
    )
    selected = candidates[0]

    # Teslimat riski analizi (stok tükenmeden ürün yetişecek mi?)
    default_risks: list[str] = []
    if (
        inventory.days_until_stockout is not None
        and selected["quote"].lead_time_days > inventory.days_until_stockout
    ):
        days_text = f"{inventory.days_until_stockout:.1f}".replace(".", ",")
        default_risks.append(
            f"Teslimat süresi ({selected['quote'].lead_time_days} gün), tahmini stok tükenme "
            f"süresinden ({days_text} gün) uzun; bu arada stok bitebilir."
        )

    payment_note = (
        f", {selected['payment_days']} gün vade" if selected["payment_days"] is not None else ""
    )
    rel_text = f"{selected['quote'].reliability_score:.1f}".replace(".", ",")
    disc_text = f"{selected['breakdown'].discount_rate:g}".replace(".", ",")
    default_justification = (
        f"{selected['quote'].supplier_name} en avantajlı toplam tutar "
        f"({_format_money_tr(selected['breakdown'].grand_total, selected['breakdown'].currency)}, "
        f"%{disc_text} sözleşme indirimi{payment_note}) ve "
        f"{rel_text}/5 güvenilirlik puanı ile önerildi."
    )

    # Eğer LLM aktifse, bütçe içi adaylar arasından seçim gerekçesini ve risk notlarını zenginleştirir
    justification = default_justification
    risk_notes = default_risks

    if llm is not None:
        candidate_summary = [
            {
                "supplier_id": c["quote"].supplier_id,
                "supplier_name": c["quote"].supplier_name,
                "lead_time_days": c["quote"].lead_time_days,
                "reliability_score": c["quote"].reliability_score,
                "grand_total": c["breakdown"].grand_total,
                "discount_rate": c["breakdown"].discount_rate,
                "citations": c["citations"],
            }
            for c in candidates
        ]
        system_prompt = (
            "Sen kurumsal satın alma karar ajanısın. Verilen bütçe-içi adaylar arasından "
            "fiyat, sözleşme indirimi, güvenilirlik ve teslim süresini dengeleyerek bir "
            "'selected_supplier_id' seç ve Türkçe gerekçe ile risk notları yaz."
        )
        user_prompt = (
            f"Ürün: {product_id}, Miktar: {quantity}, Stok Tükenme: {inventory.days_until_stockout} gün\n"
            f"Adaylar: {candidate_summary}"
        )
        structured_llm = llm.with_structured_output(ProcurementNarrative)
        narrative: ProcurementNarrative = structured_llm.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        )

        # LLM yalnızca bütçe-içi geçerli adaylardan birini seçebilir; aksi halde deterministik en iyi kalır
        matched = next(
            (c for c in candidates if c["quote"].supplier_id == narrative.selected_supplier_id),
            None,
        )
        if matched is not None:
            selected = matched
        justification = narrative.justification
        risk_notes = narrative.risk_notes or default_risks

    # Ajanların yarıştırdığı ve elediği tüm tedarikçilerin şeffaf karşılaştırma listesi
    selected_id = selected["quote"].supplier_id
    selected_total = selected["breakdown"].grand_total
    compared_suppliers: list[SupplierComparisonItem] = []

    for c in candidates:
        q = c["quote"]
        bd = c["breakdown"]
        if q.supplier_id == selected_id:
            compared_suppliers.append(
                SupplierComparisonItem(
                    supplier_id=q.supplier_id,
                    supplier_name=q.supplier_name,
                    unit_price=q.unit_price,
                    grand_total=bd.grand_total,
                    discount_rate=bd.discount_rate,
                    lead_time_days=q.lead_time_days,
                    moq=q.moq,
                    reliability_score=q.reliability_score,
                    status="selected",
                    reason=(
                        f"Önerilen tedarikçi: En düşük toplam tutar "
                        f"({_format_money_tr(bd.grand_total, bd.currency)}, "
                        f"%{bd.discount_rate:g} sözleşme indirimi) ve "
                        f"{str(q.reliability_score).replace('.', ',')}/5 güvenilirlik puanı."
                    ),
                )
            )
        else:
            diff = round(bd.grand_total - selected_total, 2)
            compared_suppliers.append(
                SupplierComparisonItem(
                    supplier_id=q.supplier_id,
                    supplier_name=q.supplier_name,
                    unit_price=q.unit_price,
                    grand_total=bd.grand_total,
                    discount_rate=bd.discount_rate,
                    lead_time_days=q.lead_time_days,
                    moq=q.moq,
                    reliability_score=q.reliability_score,
                    status="alternative",
                    reason=f"Önerilen tekliften +{_format_money_tr(diff, bd.currency)} daha pahalı.",
                )
            )

    compared_suppliers.extend(over_budget_items)
    compared_suppliers.extend(currency_mismatch_items)

    # Supplier Research aşamasında tarih, MOQ veya teslim süresi nedeniyle elenen ham teklifleri de ekle
    evaluated_ids = {item.supplier_id for item in compared_suppliers}
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for raw_q in repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id):
        if raw_q.supplier_id in evaluated_ids:
            continue
        reasons = []
        if raw_q.valid_until < today_str:
            reasons.append(f"teklif geçerlilik tarihi dolmuş ({raw_q.valid_until})")
        if raw_q.moq > quantity:
            reasons.append(f"en az {raw_q.moq} adet alım şartı var, ihtiyaç {quantity} adet")
        if raw_q.lead_time_days > selected["quote"].lead_time_days:
            reasons.append(f"teslim süresi {raw_q.lead_time_days} gün")
        compared_suppliers.append(
            SupplierComparisonItem(
                supplier_id=raw_q.supplier_id,
                supplier_name=raw_q.supplier_name,
                unit_price=raw_q.unit_price,
                grand_total=None,
                discount_rate=0.0,
                lead_time_days=raw_q.lead_time_days,
                moq=raw_q.moq,
                reliability_score=raw_q.reliability_score,
                status="filtered_out",
                reason="Ön elemede elendi (" + (", ".join(reasons) if reasons else "kriter dışı") + ").",
            )
        )

    recommendation = PurchaseRecommendation(
        tenant_id=tenant_id,
        product_id=product_id,
        selected_supplier_id=selected["quote"].supplier_id,
        selected_supplier_name=selected["quote"].supplier_name,
        quantity=quantity,
        cost_breakdown=selected["breakdown"],
        expected_delivery_days=selected["quote"].lead_time_days,
        applied_contract_citations=selected["citations"],
        justification=justification,
        risk_notes=risk_notes,
        compared_suppliers=compared_suppliers,
    )

    return {
        "recommendation": recommendation,
        "current_step": "recommendation_ready",
        "audit_log": [
            f"Procurement Agent: {recommendation.selected_supplier_id} seçildi "
            f"(genel toplam={recommendation.cost_breakdown.grand_total} {recommendation.cost_breakdown.currency}, "
            f"indirim=%{recommendation.cost_breakdown.discount_rate})."
        ],
    }
