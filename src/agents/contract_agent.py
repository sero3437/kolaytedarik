# ==============================================================================
# UZMAN AJAN 1: SÖZLEŞME ANALİZ AJANI — CONTRACT AGENT (contract_agent.py)
# Amacı:
# 1) Şirketin aktif sözleşmelerinde RAG (Hybrid Search) ile ilgili tedarikçi
#    koşullarını (indirim, vade, teslimat/ceza) bulmak.
# 2) Bulunan maddeleri Pydantic ContractClause şemasına dönüştürmek.
# 3) HALÜSİNASYON KORUMASI (Citation Guardrail): LLM veya herhangi bir çıktı,
#    gerçekte RAG'dan dönmeyen sahte bir kaynak (citation) uydurursa anında
#    engellemek ve denetim kaydına yazmak!
# ==============================================================================

import re
from typing import Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.db.repository import ProcurementRepository
from src.rag.embeddings import normalize_turkish_text
from src.rag.store import ContractSearchStore, SearchResult
from src.schemas.models import ContractClause
from src.schemas.state import ProcurementState


class ContractExtractionOutput(BaseModel):
    """LLM'den Structured Output ile beklenen sözleşme maddeleri paketi."""

    clauses: list[ContractClause] = Field(
        default_factory=list,
        description="Yalnızca verilen sözleşme metinlerinden çıkarılan maddeler",
    )
    notes: str = Field(default="", description="Kısa analiz notu")


# İndirim yüzdesi, kademeli indirim ve vade günü yakalamak için deterministik regex kalıpları
_PERCENT_RE = re.compile(r"%\s*(\d+(?:[.,]\d+)?)")
_TIER_DISCOUNT_RE = re.compile(
    r"(\d+)\s*adet\s*(?:ve\s*)?(?:üzeri|üstü)[^%]{0,80}?%\s*(\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)
_PAYMENT_DAYS_RE = re.compile(r"(\d+)\s*gün\s*(?:vadeli|içinde|vade)", re.IGNORECASE)


def _extract_discount_tiers(text: str) -> list[tuple[int, float]]:
    """Metindeki '(min_adet, indirim_orani)' kademelerini küçükten büyüğe sıralı döndürür."""
    tiers: list[tuple[int, float]] = []
    for min_qty_str, pct_str in _TIER_DISCOUNT_RE.findall(text):
        tiers.append((int(min_qty_str), float(pct_str.replace(",", "."))))
    tiers.sort(key=lambda item: item[0])
    return tiers


def _infer_discount_rate(
    text: str,
    title: str,
    order_quantity: Optional[int] = None,
) -> Optional[float]:
    """
    Sadece indirim/iskonto maddelerinden oran çıkarır; gecikme cezası yüzdelerini
    yanlışlıkla indirim sanmamak için bağlam kontrolü yapar.
    Kademeli indirim (ör. 100+ -> %10, 250+ -> %14) varsa order_quantity'ye göre seçer.
    """
    lowered = normalize_turkish_text(f"{title} {text}")
    if "ceza" in lowered and "indirim" not in lowered and "iskonto" not in lowered:
        return None
    if not any(k in lowered for k in ("indirim", "iskonto", "tenzilat")):
        return None

    tiers = _extract_discount_tiers(text)
    if tiers:
        if order_quantity is None:
            return tiers[0][1]
        matched = [pct for min_qty, pct in tiers if order_quantity >= min_qty]
        return max(matched) if matched else 0.0

    matches = _PERCENT_RE.findall(text)
    if not matches:
        return None
    return float(matches[0].replace(",", "."))


_TR_UNITS: dict[str, int] = {
    "sıfır": 0, "bir": 1, "iki": 2, "üç": 3, "dört": 4, "beş": 5,
    "altı": 6, "yedi": 7, "sekiz": 8, "dokuz": 9,
}
_TR_TENS: dict[str, int] = {
    "on": 10, "yirmi": 20, "otuz": 30, "kırk": 40, "elli": 50,
    "altmış": 60, "yetmiş": 70, "seksen": 80, "doksan": 90,
}


def _extract_tr_word_numbers(text: str) -> set[int]:
    """Metindeki Türkçe yazıyla yazılmış sayıları (ör. 'kırk beş', 'iki yüz', 'dokuz') çıkarır."""
    tokens = re.findall(r"[a-zçğıöşü]+", normalize_turkish_text(text))
    found: set[int] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        val: Optional[int] = None
        step = 1
        if tok in _TR_UNITS and i + 1 < len(tokens) and tokens[i + 1] == "yüz":
            val = _TR_UNITS[tok] * 100
            step = 2
            if i + step < len(tokens) and tokens[i + step] in _TR_TENS:
                val += _TR_TENS[tokens[i + step]]
                step += 1
            if i + step < len(tokens) and tokens[i + step] in _TR_UNITS:
                val += _TR_UNITS[tokens[i + step]]
                step += 1
        elif tok == "yüz":
            val = 100
            if i + step < len(tokens) and tokens[i + step] in _TR_TENS:
                val += _TR_TENS[tokens[i + step]]
                step += 1
            if i + step < len(tokens) and tokens[i + step] in _TR_UNITS:
                val += _TR_UNITS[tokens[i + step]]
                step += 1
        elif tok in _TR_TENS:
            val = _TR_TENS[tok]
            if i + 1 < len(tokens) and tokens[i + 1] in _TR_UNITS:
                val += _TR_UNITS[tokens[i + 1]]
                step = 2
        elif tok in _TR_UNITS:
            val = _TR_UNITS[tok]
        if val is not None:
            found.add(val)
        i += step
    return found


def _extract_segment_rates(seg: str) -> list[float]:
    """Tek bir cümle/parça içindeki tüm yüzde indirim oranlarını (%8, %6,5, yüzde dokuz) çıkarır."""
    rates: list[float] = []
    # 1) %X / %X,Y
    for m in re.finditer(r"%\s*(\d+(?:[.,]\d+)?)", seg):
        rates.append(float(m.group(1).replace(",", ".")))
    # 2) "yüzde 9" / "yüzde 6,5"
    for m in re.finditer(r"yüzde\s+(\d+(?:[.,]\d+)?)", seg):
        rates.append(float(m.group(1).replace(",", ".")))
    # 3) "yüzde sekiz" / "yüzde on beş" (rakam olmayan kelime sayısı)
    for m in re.finditer(r"yüzde\s+([a-zçğıöşü]+(?:\s+[a-zçğıöşü]+)?)", seg):
        words = m.group(1).split()
        # Yalnızca baştan Türkçe sayı sözcüğüyle başlayan kelimeleri al
        collected = []
        for w in words:
            if w in _TR_UNITS or w in _TR_TENS or w == "yüz":
                collected.append(w)
            else:
                break
        if collected:
            for wval in _extract_tr_word_numbers(" ".join(collected)):
                if 0 <= wval <= 100:
                    rates.append(float(wval))
    return rates


def _extract_segment_thresholds(seg: str) -> tuple[list[tuple[int, Optional[int]]], bool]:
    """
    Tek bir cümle/parça içindeki adet/birim aralıklarını ve alt sınır eşiklerini döndürür.
    Geri dönüş: ([(min_qty, max_qty_or_None), ...], miktardan_bagimsiz_mi)
    """
    if "miktardan bağımsız" in seg or "miktara bakılmaksızın" in seg:
        return [], True

    found: list[tuple[int, Optional[int]]] = []
    # 1) Aralık: "100-199 adet" / "100 - 199 birim"
    for m in re.finditer(r"(\d+)\s*-\s*(\d+)\s*(?:adet|birim|parça)?", seg):
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi >= lo:
            found.append((lo, hi))

    # 2) Sayısal eşik: "100+", "en az 120 birimlik", "250 adet ve üzeri", "80 ve yukarısı"
    # Aralık içinde yakalanmış sayıları tekrar eklememek için basit kontrol yapıyoruz.
    range_nums = {lo for lo, _ in found} | {hi for _, hi in found if hi is not None}
    for m in re.finditer(
        r"(?:en\s+az\s+)?(\d+)\s*(?:\+|(?:adet|birim|parça|ve\s+üzeri|ve\s+yukarısı|ve\s+fazlası|üzeri|yukarısı|fazlası|birimlik))",
        seg,
    ):
        num = int(m.group(1))
        if num not in range_nums:
            found.append((num, None))

    # 3) Yazı ile Türkçe eşik: "yüz adet ve üzeri", "iki yüz elli adet", "iki yüz adet ve fazlası"
    tr_num_pat = r"(?:(?:bir|iki|üç|dört|beş|altı|yedi|sekiz|dokuz)\s+)?yüz(?:\s+(?:on|yirmi|otuz|kırk|elli|altmış|yetmiş|seksen|doksan))?(?:\s+(?:bir|iki|üç|dört|beş|altı|yedi|sekiz|dokuz))?"
    for m in re.finditer(
        rf"\b({tr_num_pat})\s*(?:adet|birim|parça|birimlik|ve\s+üzeri|ve\s+yukarısı|ve\s+fazlası)",
        seg,
    ):
        for wval in _extract_tr_word_numbers(m.group(1)):
            if wval >= 10:
                found.append((wval, None))

    return found, False


def _live_text_supports_discount(
    text: str,
    title: str,
    rate: float,
    order_quantity: Optional[int],
) -> tuple[bool, str]:
    """
    Canlı LLM tarafından okunan indirim oranını KENDİ eşiği veya aralığıyla eşleştirerek
    doğrular (rakam ve Türkçe yazı dahil). Eşleşme belirsizse indirimi uygulamaz.
    """
    body_norm = normalize_turkish_text(text)
    combined_norm = normalize_turkish_text(f"{title} {text}")

    # Ondalık virgülleri (%6,5) bozmadan cümle / kademe parçalarına ayır
    segments = [
        s.strip()
        for s in re.split(r"[.;\n]+|,(?!\d)", body_norm)
        if s.strip()
    ]

    tiers: list[tuple[int, Optional[int], float]] = []
    explicit_zero = any(
        p in combined_norm
        for p in (
            "sıfır",
            "indirim yok",
            "iskonto yok",
            "iskonto uygulanmaz",
            "indirim yapılmaz",
            "tanımlanmamıştır",
            "düşüş yoktur",
            "herhangi bir düşüş yoktur",
        )
    )
    ambiguous_seen = False

    for seg in segments:
        # Olumsuz sınır cümleleri ("120 birimin altındaki alımlarda indirim yapılmaz") pozitif kademe değildir
        if any(neg in seg for neg in ("altında", "altındaki")):
            continue
        seg_rates = _extract_segment_rates(seg)
        if not seg_rates:
            continue
        seg_thresholds, unconditional = _extract_segment_thresholds(seg)
        if len(seg_rates) != 1:
            ambiguous_seen = True
            continue
        seg_rate = seg_rates[0]
        if seg_rate == 0.0:
            explicit_zero = True
            continue
        if len(seg_thresholds) == 1:
            lo, hi = seg_thresholds[0]
            tiers.append((lo, hi, seg_rate))
        elif unconditional and not seg_thresholds:
            tiers.append((0, None, seg_rate))
        else:
            # Oran metinde var ama hangi adet eşiğine ait olduğu belirsiz
            ambiguous_seen = True

    if rate == 0.0:
        if order_quantity is not None and tiers:
            matching = [
                (lo, hi, r) for (lo, hi, r) in tiers
                if order_quantity >= lo and (hi is None or order_quantity <= hi)
            ]
            if matching:
                return False, f"sipariş adedi ({order_quantity}) için metinde aktif indirim kademesi var"
            return True, ""
        if explicit_zero:
            return True, ""
        return False, "metinde %0 indirim koşulu doğrulanamadı"

    # rate > 0.0
    if not tiers:
        if ambiguous_seen:
            return False, f"bildirilen %{rate} oranının hangi adet eşiğine ait olduğu metinde belirsiz"
        return False, f"bildirilen %{rate} oranı ve koşulu madde metninde bulunmuyor"

    if order_quantity is None:
        if any(round(r, 4) == round(rate, 4) for _, _, r in tiers):
            return True, ""
        return False, f"bildirilen %{rate} oranı madde kademelerinde bulunmuyor"

    matching = [
        (lo, hi, r) for (lo, hi, r) in tiers
        if order_quantity >= lo and (hi is None or order_quantity <= hi)
    ]
    if not matching:
        min_req = min(lo for lo, _, _ in tiers)
        return False, f"sipariş adedi ({order_quantity}) madde eşiğinin ({min_req}) altında"

    best_lo = max(lo for lo, _, _ in matching)
    best_rates = {round(r, 4) for lo, _, r in matching if lo == best_lo}
    if len(best_rates) != 1:
        return False, f"sipariş adedi ({order_quantity}) için birden fazla çelişkili oran bulundu"
    expected_rate = next(iter(best_rates))
    if round(rate, 4) != expected_rate:
        return (
            False,
            f"sipariş adedi ({order_quantity}) için bildirilen %{rate} oranı doğru kademe (%{expected_rate}) ile uyuşmuyor",
        )
    return True, ""


def _live_text_supports_payment_days(text: str, title: str, days: int) -> bool:
    """Canlı LLM'in okuduğu vade gününün madde metninde (rakam, yazı veya 'N ay') geçtiğini doğrular."""
    combined = normalize_turkish_text(f"{title} {text}")
    supported: set[int] = set()
    for m in re.finditer(r"(\d+)\s*(?:takvim\s+|iş\s+)?gün", combined):
        supported.add(int(m.group(1)))
    for m in re.finditer(r"(\d+)\s*ay", combined):
        supported.add(int(m.group(1)) * 30)
    # "kırk beş takvim günü" gibi yazı ile yazılmış vadeler
    for m in re.finditer(r"([a-zçğıöşü]+(?:\s+[a-zçğıöşü]+){0,2})\s*(?:takvim\s+|iş\s+)?gün", combined):
        supported.update(_extract_tr_word_numbers(m.group(1)))
    return days in supported


def _infer_payment_days(text: str, title: str) -> Optional[int]:
    """Ödeme veya vade maddesinden gün sayısını ayıklar."""
    lowered = normalize_turkish_text(f"{title} {text}")
    if not any(k in lowered for k in ("ödeme", "vade", "fatura")):
        return None
    match = _PAYMENT_DAYS_RE.search(text)
    return int(match.group(1)) if match else None


def extract_clauses_deterministic(
    tenant_id: str,
    results: list[SearchResult],
    order_quantity: Optional[int] = None,
) -> list[ContractClause]:
    """
    API anahtarı olmadığında (veya offline testlerde) çalışan deterministik çıkarıcı.
    Sadece RAG'dan dönen gerçek maddeleri gerçek citation değerleriyle dönüştürür.
    """
    clauses: list[ContractClause] = []
    for res in results:
        chunk = res.chunk
        # Madde gövdesindeki ilk satır başlık bilgisidir; özet olarak temiz gövdeyi alalım
        body_lines = chunk.text.splitlines()
        summary = " ".join(body_lines[1:]).strip() if len(body_lines) > 1 else chunk.text

        clauses.append(
            ContractClause(
                tenant_id=tenant_id,
                contract_id=chunk.contract_id,
                supplier_id=chunk.supplier_id,
                clause_number=chunk.clause_number,
                title=chunk.title,
                summary=summary,
                discount_rate=_infer_discount_rate(
                    summary,
                    chunk.title,
                    order_quantity=order_quantity,
                ),
                payment_terms_days=_infer_payment_days(summary, chunk.title),
                citation=chunk.citation,
                product_scope=list(chunk.product_scope),
            )
        )
    return clauses


def run_contract_agent(
    state: ProcurementState,
    store: ContractSearchStore,
    llm: Optional[BaseChatModel] = None,
    repo: Optional[ProcurementRepository] = None,
) -> dict:
    """
    LangGraph grafının 'contract_rag' düğümünde çalışacak uzman ajan fonksiyonu.
    - State'ten tenant_id, product_id ve tedarikçi listesini okur.
    - Paralel çalıştığında supplier_quotes boş olabilir; repo verilmişse ürünün
      tedarikçi ID'lerini doğrudan veritabanından okuyup her birini ayrı arar.
    - Aktif sözleşmelerde Hibrit Arama (Vektör + BM25) yapar.
    - LLM verilmişse Structured Output + Citation/Metadata/Vade Guardrail uygular.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]
    quotes = state.get("supplier_quotes") or []

    # Teklif alınan benzersiz tedarikçileri topla (sırasını koruyarak)
    supplier_ids = list(dict.fromkeys(q.supplier_id for q in quotes))
    # Paralel çalışmada supplier_quotes henüz boşsa tedarikçileri repo üzerinden oku
    if not supplier_ids and repo is not None:
        repo_quotes = repo.get_supplier_quotes(tenant_id=tenant_id, product_id=product_id)
        supplier_ids = list(dict.fromkeys(q.supplier_id for q in repo_quotes))

    search_query = f"{product_id} toplu alım indirimi iskonto ödeme vadesi teslimat süresi gecikme cezası"

    # Her tedarikçinin kendi aktif sözleşmesinde ara; henüz teklif yoksa şirket genelinde ara
    collected_by_chunk_id: dict[str, SearchResult] = {}
    if supplier_ids:
        for sid in supplier_ids:
            hits = store.hybrid_search(
                tenant_id=tenant_id,
                query=search_query,
                supplier_id=sid,
                active_only=True,
                top_k=4,
            )
            for hit in hits:
                collected_by_chunk_id.setdefault(hit.chunk.chunk_id, hit)
    else:
        hits = store.hybrid_search(
            tenant_id=tenant_id,
            query=search_query,
            supplier_id=None,
            active_only=True,
            top_k=5,
        )
        for hit in hits:
            collected_by_chunk_id[hit.chunk.chunk_id] = hit

    unique_results = list(collected_by_chunk_id.values())
    if not unique_results:
        return {
            "contract_clauses": [],
            "audit_log": ["Contract Agent: Aktif sözleşmelerde ilgili madde bulunamadı."],
        }

    allowed_citations = {r.chunk.citation for r in unique_results}
    chunk_by_citation = {r.chunk.citation: r.chunk for r in unique_results}
    inventory = state.get("inventory_analysis")
    order_quantity = inventory.recommended_quantity if inventory is not None else None
    audit_notes: list[str] = []
    errors: list[str] = []

    if llm is None:
        validated_clauses = extract_clauses_deterministic(
            tenant_id=tenant_id,
            results=unique_results,
            order_quantity=order_quantity,
        )
        audit_notes.append(
            f"Contract Agent (deterministik): {len(validated_clauses)} aktif sözleşme maddesi çıkarıldı."
        )
    else:
        # Bağlam metnini her maddenin kesin citation etiketiyle birlikte LLM'e veriyoruz
        context_blocks = [
            f"KAYNAK: {r.chunk.citation}\n"
            f"TEDARİKÇİ_ID: {r.chunk.supplier_id} | SÖZLEŞME_ID: {r.chunk.contract_id} | MADDE: {r.chunk.clause_number}\n"
            f"METİN: {r.chunk.text}"
            for r in unique_results
        ]
        system_prompt = (
            "Sen kurumsal satın alma sözleşme analisti bir ajansın. "
            "SADECE aşağıda verilen sözleşme parçalarındaki bilgileri kullan. "
            "Asla dışarıdan bilgi veya sahte kaynak (citation) uydurma. "
            "Her ContractClause öğesinde 'citation' alanını verilen KAYNAK satırıyla birebir aynı yaz "
            f"ve 'tenant_id' alanını '{tenant_id}' olarak doldur."
        )
        user_prompt = "İlgili sözleşme maddeleri:\n\n" + "\n\n---\n\n".join(context_blocks)

        # Gerçekte yanıt veren model adını yakalamak için include_raw=True deneriz;
        # eski/sahte (mock) LLM'ler desteklemiyorsa normal çağrıya düşeriz.
        responding_model: Optional[str] = None
        try:
            structured_llm = llm.with_structured_output(ContractExtractionOutput, include_raw=True)
            wrapped_output = structured_llm.invoke(
                [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
            )
            if isinstance(wrapped_output, dict) and "parsed" in wrapped_output:
                raw_output = wrapped_output["parsed"]
                raw_msg = wrapped_output.get("raw")
                meta = getattr(raw_msg, "response_metadata", None) or {}
                responding_model = meta.get("model_name") or meta.get("model")
            else:
                raw_output = wrapped_output
        except TypeError:
            structured_llm = llm.with_structured_output(ContractExtractionOutput)
            raw_output = structured_llm.invoke(
                [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
            )
        if responding_model is None:
            responding_model = getattr(llm, "model", None) or getattr(llm, "model_name", None)
        if responding_model:
            audit_notes.append(f"Contract Agent (canlı LLM): Yanıtlayan model='{responding_model}'.")

        # HALÜSİNASYON, İZOLASYON VE İNDİRİM ORANI DOĞRULAMA KATMANI
        validated_clauses = []
        blocked_count = 0
        for clause in raw_output.clauses:
            if clause.tenant_id != tenant_id:
                blocked_count += 1
                errors.append(
                    f"Contract Agent güvenlik uyarısı: Farklı tenant_id ({clause.tenant_id}) reddedildi."
                )
                continue
            if clause.citation not in allowed_citations:
                blocked_count += 1
                errors.append(
                    f"Contract Agent halüsinasyon engeli: Geçersiz kaynak '{clause.citation}' reddedildi."
                )
                continue

            source_chunk = chunk_by_citation[clause.citation]
            # LLM metadata alanlarını uyduramasın diye kimlik/madde/kapsam doğrudan kaynak parçadan alınır
            if (
                clause.supplier_id != source_chunk.supplier_id
                or clause.contract_id != source_chunk.contract_id
                or clause.clause_number != source_chunk.clause_number
            ):
                audit_notes.append(
                    f"Contract Agent guardrail: '{clause.citation}' için LLM metadata değerleri "
                    "kaynak parçadaki gerçek değerlerle değiştirildi."
                )

            if clause.discount_rate is not None:
                ok_disc, disc_reason = _live_text_supports_discount(
                    source_chunk.text,
                    source_chunk.title,
                    rate=clause.discount_rate,
                    order_quantity=order_quantity,
                )
                if not ok_disc:
                    blocked_count += 1
                    errors.append(
                        f"Contract Agent indirim doğrulama engeli: '{clause.citation}' için "
                        f"{disc_reason}."
                    )
                    continue

            # Ödeme vadesi (payment_terms_days) doğrulaması: uydurma vade günlerini engelle
            if clause.payment_terms_days is not None:
                if not _live_text_supports_payment_days(
                    source_chunk.text,
                    source_chunk.title,
                    days=clause.payment_terms_days,
                ):
                    blocked_count += 1
                    errors.append(
                        f"Contract Agent vade doğrulama engeli: '{clause.citation}' için "
                        f"bildirilen {clause.payment_terms_days} gün vade madde metniyle uyuşmuyor."
                    )
                    continue

            validated_clause = clause.model_copy(
                update={
                    "supplier_id": source_chunk.supplier_id,
                    "contract_id": source_chunk.contract_id,
                    "clause_number": source_chunk.clause_number,
                    "product_scope": list(source_chunk.product_scope),
                }
            )
            validated_clauses.append(validated_clause)

        audit_notes.append(
            f"Contract Agent (LLM): {len(validated_clauses)} kaynaklı madde doğrulandı"
            + (f", {blocked_count} geçersiz/halüsinasyon madde engellendi." if blocked_count else ".")
        )

    payload: dict = {
        "contract_clauses": validated_clauses,
        "audit_log": audit_notes,
    }
    if errors:
        payload["errors"] = errors
    return payload
