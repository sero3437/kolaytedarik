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

from src.agents.contract_agent import _extract_discount_tiers, run_contract_agent
from src.db.repository import ProcurementRepository
from src.rag.store import ContractSearchStore
from src.schemas.models import (
    ContractClause,
    CostBreakdown,
    InventoryAnalysis,
    PurchaseRecommendation,
    SupplierComparisonItem,
    SupplierQuote,
)
from src.schemas.state import ProcurementState
from src.tools.procurement_tools import create_procurement_tools

# Sabit sade Türkçe seçim kuralı (tüm arayüzlerde ve denetim kayıtlarında tek kaynaktan kullanılır)
SELECTION_RULE_TR = (
    "Koşulları sağlayan teklifler arasında KDV dahil en düşük toplam tutar seçilir; "
    "tutarlar eşitse güvenilirlik puanı yüksek olan öne geçer."
)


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


def _format_date_tr_short(value: Optional[str]) -> str:
    """YYYY-MM-DD tarihini DD.MM.YYYY biçiminde döndürür."""
    if not value:
        return "Bilinmiyor"
    parts = str(value).strip().split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return str(value)


def _explain_supplier_discount(
    tenant_id: str,
    supplier_id: str,
    product_id: Optional[str],
    quantity: int,
    clauses: list[ContractClause],
    applied_discount: float,
    applied_citations: list[str],
    payment_days: Optional[int],
    store: Optional[ContractSearchStore] = None,
) -> tuple[str, list[str]]:
    """
    'Hesabı göster' bölümü için sözleşme indiriminin neden uygulandığını veya neden
    uygulanmadığını sade Türkçe açıklar. Süresi dolmuş sözleşmeler yalnızca bilgi
    amaçlı not üretir; indirim oranı olarak ASLA uygulanmaz.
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

    if applied_discount > 0:
        disc_clauses = [
            c for c in supplier_clauses
            if c.discount_rate is not None and abs(c.discount_rate - applied_discount) < 1e-6
        ]
        cites = list(dict.fromkeys(c.citation for c in disc_clauses)) or applied_citations
        disc_txt = f"{applied_discount:g}".replace(".", ",")
        cite_txt = ", ".join(cites) if cites else "aktif sözleşme maddesi"
        vade_txt = f" ({payment_days} gün vade)" if payment_days is not None else ""
        return (
            f"%{disc_txt} sözleşme indirimi uygulandı — kaynak: {cite_txt}{vade_txt}.",
            cites,
        )

    for c in supplier_clauses:
        tiers = _extract_discount_tiers(c.summary or "")
        if tiers:
            min_qty = tiers[0][0]
            min_pct = f"{tiers[0][1]:g}".replace(".", ",")
            if quantity < min_qty:
                return (
                    f"Aktif sözleşmedeki indirim eşiği ({min_qty} adet için %{min_pct}) "
                    f"karşılanmadı; sipariş {quantity} adet. Kaynak: {c.citation}.",
                    [c.citation],
                )

    if payment_days is not None:
        pay_cites = list(dict.fromkeys(c.citation for c in supplier_clauses if c.payment_terms_days is not None))
        cite_note = f" Kaynak: {', '.join(pay_cites)}." if pay_cites else ""
        return (
            f"Aktif sözleşmede yalnızca ödeme vadesi ({payment_days} gün) maddesi var; indirim maddesi yok.{cite_note}",
            pay_cites,
        )

    if store is not None:
        try:
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            past_hits = store.hybrid_search(
                tenant_id=tenant_id,
                query="toplu alım indirimi iskonto",
                supplier_id=supplier_id,
                active_only=False,
                top_k=3,
            )
            expired_chunks = [
                h.chunk for h in past_hits
                if h.chunk.status == "expired" or (h.chunk.end_date and h.chunk.end_date < today_str)
            ]
            if expired_chunks:
                end_date = expired_chunks[0].end_date
                end_txt = f" (Bitiş: {_format_date_tr_short(end_date)})" if end_date else ""
                return (
                    f"Sözleşme süresi dolduğu için indirim uygulanmadı{end_txt}.",
                    [],
                )
        except Exception:
            pass

    return "Bu tedarikçi için aktif sözleşme indirimi yok.", []


def _mark_comparison_badges(items: list[SupplierComparisonItem]) -> None:
    """Tüm teklif satırlarında en ucuz (sadece TRY), en hızlı ve en güvenilir bayraklarını işaretler."""
    try_items = [
        item for item in items
        if (item.currency or "TRY").upper() == "TRY" and item.grand_total is not None
    ]
    if try_items:
        min_total = min(float(item.grand_total) for item in try_items)
        for item in try_items:
            item.is_cheapest = abs(float(item.grand_total) - min_total) <= 1e-6

    if items:
        min_days = min(int(item.lead_time_days) for item in items)
        max_rel = max(float(item.reliability_score) for item in items)
        for item in items:
            item.is_fastest = int(item.lead_time_days) == min_days
            item.is_most_reliable = abs(float(item.reliability_score) - max_rel) <= 1e-6


def _build_snapshot_dict(
    quantity: int,
    max_lead_time_days: int,
    unit_budget_limit: Optional[float],
    max_total_budget: Optional[float],
    days_until_stockout: Optional[float],
    compared_suppliers: list[SupplierComparisonItem],
    selected_supplier_id: Optional[str] = None,
    selected_supplier_name: Optional[str] = None,
) -> dict:
    """Karşılaştırma tablosu ve uygulanan sınırların serileştirilmiş özet sözlüğünü üretir."""
    return {
        "quantity": int(quantity),
        "max_lead_time_days": int(max_lead_time_days),
        "unit_budget_limit": unit_budget_limit,
        "max_total_budget": max_total_budget,
        "days_until_stockout": days_until_stockout,
        "selection_rule": SELECTION_RULE_TR,
        "selected_supplier_id": selected_supplier_id,
        "selected_supplier_name": selected_supplier_name,
        "compared_suppliers": [item.model_dump() for item in compared_suppliers],
    }


def _evaluate_quote_breakdown(
    tenant_id: str,
    product_id: str,
    quote: SupplierQuote,
    quantity: int,
    clauses: list[ContractClause],
    calc_tool,
    store: Optional[ContractSearchStore] = None,
) -> tuple[CostBreakdown, list[str], Optional[int], str, list[str]]:
    """Tek bir TRY teklif için Python maliyet dökümü ve sözleşme indirimi açıklamasını döndürür."""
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
    discount_note, note_cites = _explain_supplier_discount(
        tenant_id=tenant_id,
        supplier_id=quote.supplier_id,
        product_id=product_id,
        quantity=quantity,
        clauses=clauses,
        applied_discount=discount_rate,
        applied_citations=citations,
        payment_days=payment_days,
        store=store,
    )
    return breakdown, citations, payment_days, discount_note, note_cites


def _stock_arrives_in_time(lead_time_days: int, days_until_stockout: Optional[float]) -> Optional[bool]:
    """Teklif teslim süresinin stok bitmeden yetişip yetişmediğini hesaplar."""
    if days_until_stockout is None:
        return None
    return int(lead_time_days) <= float(days_until_stockout)


def _build_filtered_out_item(
    tenant_id: str,
    product_id: str,
    raw_q: SupplierQuote,
    quantity: int,
    max_lead_time_days: int,
    days_until_stockout: Optional[float],
    clauses: list[ContractClause],
    calc_tool,
    today_str: str,
    store: Optional[ContractSearchStore] = None,
    selected_total: Optional[float] = None,
) -> SupplierComparisonItem:
    """Ön elemede (tarih, MOQ, teslim süresi, para birimi) elenen teklifin şeffaf satırını üretir."""
    reasons: list[str] = []
    q_curr = (raw_q.currency or "TRY").strip().upper()
    if q_curr != "TRY":
        reasons.append(f"Para birimi uyuşmazlığı: {q_curr} teklifi TRY ile doğrudan karşılaştırılamaz")
    if raw_q.valid_until < today_str:
        reasons.append(f"Teklif geçerlilik tarihi dolmuş ({_format_date_tr_short(raw_q.valid_until)})")
    if raw_q.moq > quantity:
        reasons.append(f"En az {raw_q.moq} adet alım şartı var, ihtiyaç {quantity} adet")
    if raw_q.lead_time_days > max_lead_time_days:
        reasons.append(f"Teslim süresi {raw_q.lead_time_days} gün, sınır {max_lead_time_days} gün")

    breakdown: Optional[CostBreakdown] = None
    discount_note: Optional[str] = None
    note_cites: list[str] = []
    if q_curr == "TRY":
        breakdown, _, _, discount_note, note_cites = _evaluate_quote_breakdown(
            tenant_id=tenant_id,
            product_id=product_id,
            quote=raw_q,
            quantity=quantity,
            clauses=clauses,
            calc_tool=calc_tool,
            store=store,
        )
    else:
        discount_note = "Yabancı para birimli teklif TL maliyet hesabına dahil edilmedi."

    cheaper = False
    reason_prefix = ", ".join(reasons) if reasons else "Kriter dışı"
    if breakdown is not None and selected_total is not None and breakdown.grand_total < selected_total - 1e-6:
        cheaper = True
        diff = round(selected_total - breakdown.grand_total, 2)
        reason_text = (
            f"Önerilen tekliften {_format_money_tr(diff, q_curr)} daha ucuz, ancak elendi: {reason_prefix}."
        )
    else:
        reason_text = f"Ön elemede elendi ({reason_prefix})."

    return SupplierComparisonItem(
        supplier_id=raw_q.supplier_id,
        supplier_name=raw_q.supplier_name,
        unit_price=raw_q.unit_price,
        grand_total=breakdown.grand_total if breakdown is not None else None,
        discount_rate=breakdown.discount_rate if breakdown is not None else 0.0,
        lead_time_days=raw_q.lead_time_days,
        moq=raw_q.moq,
        reliability_score=raw_q.reliability_score,
        status="filtered_out",
        reason=reason_text,
        currency=q_curr,
        subtotal=breakdown.subtotal if breakdown is not None else None,
        discount_amount=breakdown.discount_amount if breakdown is not None else None,
        net_total=breakdown.net_total if breakdown is not None else None,
        tax_rate=breakdown.tax_rate if breakdown is not None else None,
        tax_amount=breakdown.tax_amount if breakdown is not None else None,
        valid_until=raw_q.valid_until,
        contract_citations=note_cites,
        discount_note=discount_note,
        stock_arrives_in_time=_stock_arrives_in_time(raw_q.lead_time_days, days_until_stockout),
        cheaper_than_selected=cheaper,
        elimination_reasons=reasons,
    )


def run_procurement_agent(
    state: ProcurementState,
    repo: ProcurementRepository,
    llm: Optional[BaseChatModel] = None,
    store: Optional[ContractSearchStore] = None,
    initial_max_lead_time_days: int = 10,
    retry_lead_time_step_days: int = 10,
) -> dict:
    """
    LangGraph grafında paralel kolların (Supplier + Contract) birleşiminden sonra çalışır.
    Tüm para ve bütçe hesaplarını Python tool'larıyla yapıp PurchaseRecommendation ve
    hiçbir teklif kaybolmadan şeffaf comparison_snapshot üretir.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]
    inventory = state.get("inventory_analysis")
    quotes: list[SupplierQuote] = state.get("supplier_quotes") or []
    clauses: list[ContractClause] = state.get("contract_clauses") or []
    retry_count = int(state.get("retry_count", 0) or 0)
    max_lead_time_days = int(initial_max_lead_time_days) + (retry_count * int(retry_lead_time_step_days))
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    proc_tools = {t.name: t for t in create_procurement_tools()}
    calc_tool = proc_tools["calculate_order_cost"]
    budget_tool = proc_tools["check_budget_compliance"]

    if inventory is None:
        reason_tr = "Ürün envanterde bulunamadığı için talep oluşturulamadı."
        return {
            "recommendation": None,
            "comparison_snapshot": None,
            "current_step": "procurement_no_quotes",
            "errors": [reason_tr],
            "audit_log": [f"Procurement Agent: {reason_tr}"],
        }

    quantity = inventory.recommended_quantity
    days_out = inventory.days_until_stockout
    product = repo.get_product(tenant_id=tenant_id, product_id=product_id)
    unit_budget_limit = product.unit_budget_limit if product is not None else None
    max_total_budget: Optional[float] = None
    if unit_budget_limit is not None:
        max_total_budget = round(unit_budget_limit * quantity * 1.20, 2)

    all_raw_quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)

    if not quotes:
        if not all_raw_quotes:
            reason_tr = "Bu ürün için kayıtlı bir tedarikçi teklifi bulunamadı."
        elif all(q.valid_until < today_str for q in all_raw_quotes):
            reason_tr = "Tüm tedarikçi tekliflerinin geçerlilik süresi dolmuş."
        else:
            reason_tr = "Uygun tedarikçi teklifi bulunamadı (teslim süresi veya en az alım adedi şartı karşılanmadı)."

        filtered_items = [
            _build_filtered_out_item(
                tenant_id=tenant_id,
                product_id=product_id,
                raw_q=raw_q,
                quantity=quantity,
                max_lead_time_days=max_lead_time_days,
                days_until_stockout=days_out,
                clauses=clauses,
                calc_tool=calc_tool,
                today_str=today_str,
                store=store,
            )
            for raw_q in all_raw_quotes
        ]
        _mark_comparison_badges(filtered_items)
        snapshot = _build_snapshot_dict(
            quantity=quantity,
            max_lead_time_days=max_lead_time_days,
            unit_budget_limit=unit_budget_limit,
            max_total_budget=max_total_budget,
            days_until_stockout=days_out,
            compared_suppliers=filtered_items,
        )
        return {
            "recommendation": None,
            "comparison_snapshot": snapshot,
            "current_step": "procurement_no_quotes",
            "errors": [reason_tr],
            "audit_log": [f"Procurement Agent: {reason_tr}"],
        }

    # Her teklif için para birimi uyumluluğu + sözleşme indirimi + Python maliyet + bütçe kontrolü
    base_currency = "TRY"
    candidates: list[dict] = []
    rejected_for_budget: list[str] = []
    over_budget_items: list[SupplierComparisonItem] = []
    currency_mismatch_items: list[SupplierComparisonItem] = []

    for quote in quotes:
        quote_currency = (quote.currency or "TRY").strip().upper()
        if quote_currency != base_currency:
            reason_msg = (
                f"Para birimi uyuşmazlığı: {quote_currency} teklifi "
                f"{base_currency} baz para birimiyle doğrudan karşılaştırılamaz."
            )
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
                    reason=reason_msg,
                    currency=quote_currency,
                    valid_until=quote.valid_until,
                    discount_note="Yabancı para birimli teklif TL maliyet hesabına dahil edilmedi.",
                    stock_arrives_in_time=_stock_arrives_in_time(quote.lead_time_days, days_out),
                    elimination_reasons=[reason_msg],
                )
            )
            continue

        breakdown, citations, payment_days, discount_note, note_cites = _evaluate_quote_breakdown(
            tenant_id=tenant_id,
            product_id=product_id,
            quote=quote,
            quantity=quantity,
            clauses=clauses,
            calc_tool=calc_tool,
            store=store,
        )

        within_budget = True
        if max_total_budget is not None:
            budget_check = budget_tool.invoke(
                {"grand_total": breakdown.grand_total, "max_budget": max_total_budget}
            )
            within_budget = bool(budget_check["within_budget"])

        if not within_budget:
            diff_budget = round(breakdown.grand_total - max_total_budget, 2)
            budget_reason = (
                f"Toplam {_format_money_tr(breakdown.grand_total, quote.currency)}, "
                f"bütçe sınırını ({_format_money_tr(max_total_budget, quote.currency)}) "
                f"{_format_money_tr(diff_budget, quote.currency)} aşıyor."
            )
            rejected_for_budget.append(
                f"{quote.supplier_id} (toplam {breakdown.grand_total} > bütçe {max_total_budget})"
            )
            over_budget_items.append(
                SupplierComparisonItem(
                    supplier_id=quote.supplier_id,
                    supplier_name=quote.supplier_name,
                    unit_price=quote.unit_price,
                    grand_total=breakdown.grand_total,
                    discount_rate=breakdown.discount_rate,
                    lead_time_days=quote.lead_time_days,
                    moq=quote.moq,
                    reliability_score=quote.reliability_score,
                    status="over_budget",
                    reason=budget_reason,
                    currency=quote_currency,
                    subtotal=breakdown.subtotal,
                    discount_amount=breakdown.discount_amount,
                    net_total=breakdown.net_total,
                    tax_rate=breakdown.tax_rate,
                    tax_amount=breakdown.tax_amount,
                    valid_until=quote.valid_until,
                    contract_citations=note_cites or citations,
                    discount_note=discount_note,
                    stock_arrives_in_time=_stock_arrives_in_time(quote.lead_time_days, days_out),
                    elimination_reasons=[budget_reason],
                )
            )
            continue

        candidates.append(
            {
                "quote": quote,
                "breakdown": breakdown,
                "citations": citations,
                "note_cites": note_cites,
                "payment_days": payment_days,
                "discount_note": discount_note,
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

        all_failed_items = [*over_budget_items, *currency_mismatch_items]
        seen_ids = {item.supplier_id for item in all_failed_items}
        for raw_q in all_raw_quotes:
            if raw_q.supplier_id in seen_ids:
                continue
            all_failed_items.append(
                _build_filtered_out_item(
                    tenant_id=tenant_id,
                    product_id=product_id,
                    raw_q=raw_q,
                    quantity=quantity,
                    max_lead_time_days=max_lead_time_days,
                    days_until_stockout=days_out,
                    clauses=clauses,
                    calc_tool=calc_tool,
                    today_str=today_str,
                    store=store,
                )
            )
        _mark_comparison_badges(all_failed_items)
        snapshot = _build_snapshot_dict(
            quantity=quantity,
            max_lead_time_days=max_lead_time_days,
            unit_budget_limit=unit_budget_limit,
            max_total_budget=max_total_budget,
            days_until_stockout=days_out,
            compared_suppliers=all_failed_items,
        )
        return {
            "recommendation": None,
            "comparison_snapshot": snapshot,
            "current_step": "procurement_over_budget",
            "errors": [reason_tr],
            "audit_log": [
                f"Procurement Agent: {reason_tr} -> " + ", ".join(rejected_for_budget)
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
        c_cites = c["note_cites"] or c["citations"]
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
                    currency=(bd.currency or "TRY").upper(),
                    subtotal=bd.subtotal,
                    discount_amount=bd.discount_amount,
                    net_total=bd.net_total,
                    tax_rate=bd.tax_rate,
                    tax_amount=bd.tax_amount,
                    valid_until=q.valid_until,
                    contract_citations=c_cites,
                    discount_note=c["discount_note"],
                    stock_arrives_in_time=_stock_arrives_in_time(q.lead_time_days, days_out),
                )
            )
        else:
            diff = round(bd.grand_total - selected_total, 2)
            cheaper = bd.grand_total < selected_total - 1e-6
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
                    reason=(
                        f"Önerilen tekliften {_format_money_tr(abs(diff), bd.currency)} daha ucuz."
                        if cheaper
                        else f"Önerilen tekliften +{_format_money_tr(diff, bd.currency)} daha pahalı."
                    ),
                    currency=(bd.currency or "TRY").upper(),
                    subtotal=bd.subtotal,
                    discount_amount=bd.discount_amount,
                    net_total=bd.net_total,
                    tax_rate=bd.tax_rate,
                    tax_amount=bd.tax_amount,
                    valid_until=q.valid_until,
                    contract_citations=c_cites,
                    discount_note=c["discount_note"],
                    stock_arrives_in_time=_stock_arrives_in_time(q.lead_time_days, days_out),
                    cheaper_than_selected=cheaper,
                )
            )

    for ob_item in over_budget_items:
        if ob_item.grand_total is not None and ob_item.grand_total < selected_total - 1e-6:
            ob_item.cheaper_than_selected = True
    compared_suppliers.extend(over_budget_items)
    compared_suppliers.extend(currency_mismatch_items)

    evaluated_ids = {item.supplier_id for item in compared_suppliers}
    for raw_q in all_raw_quotes:
        if raw_q.supplier_id in evaluated_ids:
            continue
        compared_suppliers.append(
            _build_filtered_out_item(
                tenant_id=tenant_id,
                product_id=product_id,
                raw_q=raw_q,
                quantity=quantity,
                max_lead_time_days=max_lead_time_days,
                days_until_stockout=days_out,
                clauses=clauses,
                calc_tool=calc_tool,
                today_str=today_str,
                store=store,
                selected_total=selected_total,
            )
        )

    _mark_comparison_badges(compared_suppliers)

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
        selection_rule=SELECTION_RULE_TR,
        max_lead_time_days=max_lead_time_days,
        unit_budget_limit=unit_budget_limit,
        max_total_budget=max_total_budget,
    )
    snapshot = _build_snapshot_dict(
        quantity=quantity,
        max_lead_time_days=max_lead_time_days,
        unit_budget_limit=unit_budget_limit,
        max_total_budget=max_total_budget,
        days_until_stockout=days_out,
        compared_suppliers=compared_suppliers,
        selected_supplier_id=recommendation.selected_supplier_id,
        selected_supplier_name=recommendation.selected_supplier_name,
    )

    return {
        "recommendation": recommendation,
        "comparison_snapshot": snapshot,
        "current_step": "recommendation_ready",
        "audit_log": [
            f"Procurement Agent: {recommendation.selected_supplier_id} seçildi "
            f"(genel toplam={recommendation.cost_breakdown.grand_total} {recommendation.cost_breakdown.currency}, "
            f"indirim=%{recommendation.cost_breakdown.discount_rate})."
        ],
    }


def evaluate_live_comparison(
    repo: ProcurementRepository,
    store: ContractSearchStore,
    tenant_id: str,
    product_id: str,
    quantity: int,
    max_lead_time_days: int = 10,
    inventory_analysis: Optional[InventoryAnalysis] = None,
) -> dict:
    """
    Dashboard açılışı ve onay anında güncel DB teklifleri, bütçe ve aktif sözleşmelerle
    tüm karşılaştırmayı deterministik (LLM çağrısız) yeniden hesaplar.
    """
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    product = repo.get_product(tenant_id=tenant_id, product_id=product_id)
    all_quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)
    eligible_quotes = [
        q for q in all_quotes
        if q.valid_until >= today_str
        and q.moq <= quantity
        and q.lead_time_days <= max_lead_time_days
    ]

    inv = inventory_analysis or InventoryAnalysis(
        tenant_id=tenant_id,
        product_id=product_id,
        product_name=product.name if product is not None else product_id,
        current_stock=product.current_stock if product is not None else 0,
        reorder_point=product.reorder_point if product is not None else 0,
        daily_burn_rate=0.0,
        days_until_stockout=None,
        recommended_quantity=max(1, int(quantity)),
        urgency="high",
        reasoning="Güncel kontrol.",
    )
    if inv.recommended_quantity != quantity:
        inv = inv.model_copy(update={"recommended_quantity": int(quantity)})

    # Elenenler dahil teklif veren TÜM tedarikçilerin sözleşmelerini yükle (indirimleri gizlenmesin)
    contract_out = run_contract_agent(
        state={
            "tenant_id": tenant_id,
            "product_id": product_id,
            "supplier_quotes": all_quotes,
            "inventory_analysis": inv,
        },
        store=store,
        llm=None,
        repo=repo,
    )
    proc_out = run_procurement_agent(
        state={
            "tenant_id": tenant_id,
            "product_id": product_id,
            "inventory_analysis": inv,
            "supplier_quotes": eligible_quotes,
            "contract_clauses": contract_out.get("contract_clauses") or [],
            "retry_count": 0,
        },
        repo=repo,
        llm=None,
        store=store,
        initial_max_lead_time_days=max_lead_time_days,
        retry_lead_time_step_days=0,
    )
    return {
        "recommendation": proc_out.get("recommendation"),
        "comparison_snapshot": proc_out.get("comparison_snapshot"),
        "errors": proc_out.get("errors") or [],
    }
