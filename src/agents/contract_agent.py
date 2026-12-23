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


# İndirim yüzdesi ve vade günü yakalamak için deterministik regex kalıpları
_PERCENT_RE = re.compile(r"%\s*(\d+(?:[.,]\d+)?)")
_PAYMENT_DAYS_RE = re.compile(r"(\d+)\s*gün\s*(?:vadeli|içinde|vade)", re.IGNORECASE)


def _infer_discount_rate(text: str, title: str) -> Optional[float]:
    """
    Sadece indirim/iskonto maddelerinden oran çıkarır; gecikme cezası yüzdelerini
    yanlışlıkla indirim sanmamak için bağlam kontrolü yapar.
    """
    lowered = normalize_turkish_text(f"{title} {text}")
    if "ceza" in lowered and "indirim" not in lowered and "iskonto" not in lowered:
        return None
    if not any(k in lowered for k in ("indirim", "iskonto", "tenzilat")):
        return None

    matches = _PERCENT_RE.findall(text)
    if not matches:
        return None
    # İlk geçerli indirimi al (ör. 100 adet üstü %10; %0 yazıyorsa 0.0 döner)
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
                discount_rate=_infer_discount_rate(summary, chunk.title),
                payment_terms_days=_infer_payment_days(summary, chunk.title),
                citation=chunk.citation,
            )
        )
    return clauses


def run_contract_agent(
    state: ProcurementState,
    store: ContractSearchStore,
    llm: Optional[BaseChatModel] = None,
) -> dict:
    """
    LangGraph grafının 'contract_rag' düğümünde çalışacak uzman ajan fonksiyonu.
    - State'ten tenant_id, product_id ve tedarikçi listesini okur.
    - Aktif sözleşmelerde Hibrit Arama (Vektör + BM25) yapar.
    - LLM verilmişse Structured Output + Citation Guardrail ile madde çıkarır;
      LLM verilmemişse deterministik çıkarıcıyı çalıştırır.
    """
    tenant_id = state["tenant_id"]
    product_id = state["product_id"]
    quotes = state.get("supplier_quotes") or []

    # Teklif alınan benzersiz tedarikçileri topla (sırasını koruyarak)
    supplier_ids = list(dict.fromkeys(q.supplier_id for q in quotes))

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
    audit_notes: list[str] = []
    errors: list[str] = []

    if llm is None:
        validated_clauses = extract_clauses_deterministic(tenant_id=tenant_id, results=unique_results)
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

        # HALÜSİNASYON VE İZOLASYON KORUMA KATMANI (Citation Guardrail)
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
            validated_clauses.append(clause)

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
