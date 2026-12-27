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

        structured_llm = llm.with_structured_output(ContractExtractionOutput)
        raw_output: ContractExtractionOutput = structured_llm.invoke(
            [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        )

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
                expected_rate = _infer_discount_rate(
                    source_chunk.text,
                    source_chunk.title,
                    order_quantity=order_quantity,
                )
                allowed_rates = (
                    {expected_rate}
                    if expected_rate is not None
                    else set()
                )
                if order_quantity is None:
                    allowed_rates.update(pct for _, pct in _extract_discount_tiers(source_chunk.text))
                if clause.discount_rate not in allowed_rates:
                    blocked_count += 1
                    errors.append(
                        f"Contract Agent indirim doğrulama engeli: '{clause.citation}' için "
                        f"bildirilen %{clause.discount_rate} oranı madde metniyle uyuşmuyor."
                    )
                    continue

            # Ödeme vadesi (payment_terms_days) doğrulaması: uydurma vade günlerini engelle
            if clause.payment_terms_days is not None:
                expected_days = _infer_payment_days(source_chunk.text, source_chunk.title)
                if expected_days is None or clause.payment_terms_days != expected_days:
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
