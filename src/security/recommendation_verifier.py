# ==============================================================================
# BAĞIMSIZ SATIN ALMA ÖNERİSİ DOĞRULAYICISI (recommendation_verifier.py)
# Amacı:
# - Dashboard açılışındaki "Kontrol edildi" rozetinin ve onay anındaki kontrolün
#   run_procurement_agent fonksiyonuna KESİNLİKLE bağımlı olmadan çalışmasını
#   sağlamaktır.
# - Procurement Agent'ın fiyat sıralaması, filtrelemesi veya maliyet hesabı
#   hatalı olsa bile bu bağımsız modül güncel veritabanı kayıtlarından ve tüm
#   teklif verilen tedarikçilerin aktif sözleşmelerinden kendi hesabını yapar.
#
# Kısa Python Rehberi:
# - dict: Anahtar -> değer çiftlerini tutan sözlük yapısı.
# - list: Sıralı eleman listesi.
# - round(sayi, 2): Ondalık sayıyı kuruş hassasiyetine (2 basamak) yuvarlar.
# - min(liste, key=...): Verilen kurala göre listedeki en küçük öğeyi bulur.
# ==============================================================================

from datetime import datetime, timezone
from typing import Optional

from src.agents.contract_agent import extract_clauses_deterministic
from src.db.repository import ProcurementRepository
from src.rag.store import ContractSearchStore
from src.schemas.models import ContractClause, SupplierQuote


def _format_money_tr(value: float, currency: str = "TRY") -> str:
    """Tutarı Türkçe para biçiminde (ör. 179.114,40 TL) döndürür."""
    formatted = f"{float(value):,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    unit = "TL" if str(currency or "TRY").upper() == "TRY" else str(currency).upper()
    return f"{formatted} {unit}"


def _calc_independent_cost(
    unit_price: float,
    quantity: int,
    discount_rate: float,
    tax_rate: float = 20.0,
) -> dict:
    """Procurement Agent veya araçlarına dokunmadan bağımsız KDV dahil maliyet hesabı yapar."""
    subtotal = round(float(unit_price) * int(quantity), 2)
    discount_amount = round(subtotal * (float(discount_rate) / 100.0), 2)
    net_total = round(subtotal - discount_amount, 2)
    tax_amount = round(net_total * (float(tax_rate) / 100.0), 2)
    grand_total = round(net_total + tax_amount, 2)
    return {
        "subtotal": subtotal,
        "discount_amount": discount_amount,
        "net_total": net_total,
        "tax_amount": tax_amount,
        "grand_total": grand_total,
    }


def _clause_matches_product(clause: ContractClause, product_id: str) -> bool:
    """Sözleşme maddesinin ürün kapsamının ('all' veya ilgili product_id) uyduğunu denetler."""
    scope = [str(s).strip().lower() for s in (clause.product_scope or ["all"])]
    return "all" in scope or product_id.strip().lower() in scope


def _load_active_clauses_for_all_quotes(
    store: ContractSearchStore,
    tenant_id: str,
    product_id: str,
    all_quotes: list[SupplierQuote],
    quantity: int,
) -> list[ContractClause]:
    """
    Elenenler dahil teklif veren TÜM tedarikçilerin aktif sözleşme maddelerini yükler.
    store.hybrid_search hata verirse yutmadan yukarı fırlatır ki çağıran katman
    'Şu anda kontrol edilemedi' / 503 döndürebilsin.
    """
    supplier_ids = list(dict.fromkeys(q.supplier_id for q in all_quotes))
    query = f"{product_id} toplu alım indirimi iskonto ödeme vadesi teslimat süresi gecikme cezası"
    collected: dict[str, object] = {}

    if supplier_ids:
        for sid in supplier_ids:
            hits = store.hybrid_search(
                tenant_id=tenant_id,
                query=query,
                supplier_id=sid,
                active_only=True,
                top_k=4,
            )
            for hit in hits:
                collected.setdefault(hit.chunk.chunk_id, hit)
    else:
        hits = store.hybrid_search(
            tenant_id=tenant_id,
            query=query,
            supplier_id=None,
            active_only=True,
            top_k=5,
        )
        for hit in hits:
            collected[hit.chunk.chunk_id] = hit

    unique_hits = list(collected.values())
    if not unique_hits:
        return []
    return extract_clauses_deterministic(
        tenant_id=tenant_id,
        results=unique_hits,
        order_quantity=quantity,
    )


def _best_active_discount_for_supplier(
    supplier_id: str,
    product_id: str,
    clauses: list[ContractClause],
) -> float:
    """İlgili tedarikçi ve ürüne uyan en yüksek aktif sözleşme indirim oranını döndürür."""
    rates = [
        float(c.discount_rate)
        for c in clauses
        if c.supplier_id == supplier_id
        and c.discount_rate is not None
        and _clause_matches_product(c, product_id)
    ]
    return max(rates) if rates else 0.0


def verify_recommendation_independently(
    repo: ProcurementRepository,
    store: ContractSearchStore,
    tenant_id: str,
    product_id: str,
    recommendation: dict,
    max_lead_time_days: int = 10,
) -> dict:
    """
    Bir öneriyi run_procurement_agent fonksiyonunu ÇAĞIRMADAN, kendi bağımsız
    uygunluk, indirim, KDV/bütçe ve sıralama kurallarıyla doğrular.

    Döndürdüğü 'status' değerleri:
      - 'verified': Güncel kayıtlarla ve en iyi uygun teklif kuralıyla uyumlu.
      - 'outdated': Öneri geçersiz, değişmiş veya daha iyi uygun bir teklif var.
    Not: Sözleşme araması (store.hybrid_search) başarısız olursa hata yukarı
    fırlatılır; çağıran uç nokta bunu 'check_failed' / 503 olarak ele alır.
    """
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rec_qty = int(recommendation.get("quantity") or 0)
    rec_sup_id = str(recommendation.get("selected_supplier_id") or "").strip()
    rec_bd = recommendation.get("cost_breakdown") or {}
    rec_unit_price = float(rec_bd.get("unit_price") or 0.0)
    rec_currency = str(rec_bd.get("currency") or "TRY").strip().upper()
    rec_discount = float(rec_bd.get("discount_rate") or 0.0)
    rec_grand_total = float(rec_bd.get("grand_total") or 0.0)
    rec_lead_time = int(recommendation.get("expected_delivery_days") or 0)

    prev_comp = next(
        (
            c for c in (recommendation.get("compared_suppliers") or [])
            if c.get("supplier_id") == rec_sup_id
        ),
        None,
    )
    rec_moq = int(prev_comp["moq"]) if prev_comp and prev_comp.get("moq") is not None else None

    product = repo.get_product(tenant_id=tenant_id, product_id=product_id)
    if product is None:
        return {
            "status": "outdated",
            "message": "Ürün artık envanterde bulunmuyor.",
            "reasons": ["Ürün artık envanterde bulunmuyor."],
            "best_supplier_id": None,
            "best_supplier_name": None,
            "best_grand_total": None,
            "best_currency": "TRY",
        }

    open_qty = repo.get_open_order_quantity(tenant_id=tenant_id, product_id=product_id)
    required_qty = max(0, int(product.target_stock) - (int(product.current_stock) + int(open_qty)))
    if required_qty < rec_qty:
        msg = (
            f"Gerekli sipariş miktarı onaylanan miktarın altına düştü "
            f"(onaylanan: {rec_qty} adet, güncel ihtiyaç: {required_qty} adet)."
        )
        return {
            "status": "outdated",
            "message": msg,
            "reasons": [msg],
            "best_supplier_id": None,
            "best_supplier_name": None,
            "best_grand_total": None,
            "best_currency": "TRY",
        }

    all_quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)
    # Sözleşme arama hatası varsa burada yutulmaz; çağıran katmana fırlatılır (Problem 3)
    active_clauses = _load_active_clauses_for_all_quotes(
        store=store,
        tenant_id=tenant_id,
        product_id=product_id,
        all_quotes=all_quotes,
        quantity=rec_qty,
    )

    max_total_budget: Optional[float] = None
    if product.unit_budget_limit is not None:
        max_total_budget = round(float(product.unit_budget_limit) * rec_qty * 1.20, 2)

    # Bağımsız uygunluk + bağımsız fiyat hesabı (her teklif ayrı değerlendirilir)
    eligible_rows: list[dict] = []
    quote_by_sup: dict[str, tuple[SupplierQuote, float, Optional[float]]] = {}
    for q in all_quotes:
        q_curr = (q.currency or "TRY").strip().upper()
        disc = (
            _best_active_discount_for_supplier(q.supplier_id, product_id, active_clauses)
            if q_curr == "TRY"
            else 0.0
        )
        grand_total: Optional[float] = None
        if q_curr == "TRY":
            cost = _calc_independent_cost(q.unit_price, rec_qty, disc, tax_rate=20.0)
            grand_total = cost["grand_total"]

        quote_by_sup[q.supplier_id] = (q, disc, grand_total)

        is_eligible = (
            q_curr == "TRY"
            and q.valid_until >= today_str
            and int(q.moq) <= rec_qty
            and int(q.lead_time_days) <= int(max_lead_time_days)
            and grand_total is not None
            and (max_total_budget is None or grand_total <= max_total_budget)
        )
        if is_eligible:
            eligible_rows.append(
                {
                    "supplier_id": q.supplier_id,
                    "supplier_name": q.supplier_name,
                    "unit_price": float(q.unit_price),
                    "discount_rate": float(disc),
                    "grand_total": float(grand_total),
                    "currency": q_curr,
                    "lead_time_days": int(q.lead_time_days),
                    "moq": int(q.moq),
                    "reliability_score": float(q.reliability_score),
                }
            )

    reasons: list[str] = []
    selected_entry = quote_by_sup.get(rec_sup_id)
    if selected_entry is None:
        reasons.append("Önerilen tedarikçinin güncel teklifi artık mevcut değil.")
    else:
        sel_q, sel_disc, sel_total = selected_entry
        if sel_q.valid_until < today_str:
            reasons.append(f"Önerilen tedarikçinin teklif süresi dolmuş ({sel_q.valid_until}).")
        if abs(float(sel_q.unit_price) - rec_unit_price) > 1e-6:
            reasons.append(
                f"Birim fiyat değişmiş (eski: {_format_money_tr(rec_unit_price, rec_currency)}, "
                f"güncel: {_format_money_tr(sel_q.unit_price, sel_q.currency)})."
            )
        if int(sel_q.lead_time_days) != rec_lead_time:
            reasons.append(
                f"Teslim süresi değişmiş (eski: {rec_lead_time} gün, güncel: {sel_q.lead_time_days} gün)."
            )
        if str(sel_q.currency).strip().upper() != rec_currency:
            reasons.append(f"Para birimi değişmiş (eski: {rec_currency}, güncel: {sel_q.currency}).")
        if rec_moq is not None and int(sel_q.moq) != rec_moq:
            reasons.append(f"En az alım şartı değişmiş (eski: {rec_moq} adet, güncel: {sel_q.moq} adet).")
        elif rec_qty < int(sel_q.moq):
            reasons.append(f"Sipariş miktarı ({rec_qty} adet) en az alım şartının ({sel_q.moq} adet) altında.")
        if abs(sel_disc - rec_discount) > 1e-6:
            reasons.append(f"Sözleşme indirim oranı değişmiş (eski: %{rec_discount:g}, güncel: %{sel_disc:g}).")
        if sel_total is not None and abs(sel_total - rec_grand_total) > 0.01:
            reasons.append(
                f"Toplam tutar hesaplamayla uyuşmuyor "
                f"(öneri: {_format_money_tr(rec_grand_total, rec_currency)}, "
                f"doğru hesap: {_format_money_tr(sel_total, sel_q.currency)})."
            )

    if not eligible_rows:
        msg = "Güncel koşullarda uygun teklif kalmadı."
        if msg not in reasons:
            reasons.append(msg)
        return {
            "status": "outdated",
            "message": " ".join(reasons),
            "reasons": reasons,
            "best_supplier_id": None,
            "best_supplier_name": None,
            "best_grand_total": None,
            "best_currency": "TRY",
        }

    # Bağımsız kazanan seçimi: en düşük KDV dahil toplam, eşitlikte yüksek güvenilirlik puanı
    best = min(eligible_rows, key=lambda r: (r["grand_total"], -r["reliability_score"]))
    if best["supplier_id"] != rec_sup_id:
        reasons.append(
            f"Önerilen teklif artık en iyi uygun seçenek değil. Güncel en iyi teklif: "
            f"{best['supplier_name']} ({_format_money_tr(best['grand_total'], best['currency'])})."
        )
    elif abs(best["grand_total"] - rec_grand_total) > 0.01 and not any("Toplam tutar" in r for r in reasons):
        reasons.append(
            f"Seçilen tedarikçinin güncel toplam tutarı değişti "
            f"(yeni: {_format_money_tr(best['grand_total'], best['currency'])})."
        )

    if reasons:
        return {
            "status": "outdated",
            "message": " ".join(reasons),
            "reasons": reasons,
            "best_supplier_id": best["supplier_id"],
            "best_supplier_name": best["supplier_name"],
            "best_grand_total": best["grand_total"],
            "best_currency": best["currency"],
        }

    return {
        "status": "verified",
        "message": "Kontrol edildi — güncel kayıtlarla uyumlu.",
        "reasons": [],
        "best_supplier_id": best["supplier_id"],
        "best_supplier_name": best["supplier_name"],
        "best_grand_total": best["grand_total"],
        "best_currency": best["currency"],
    }
