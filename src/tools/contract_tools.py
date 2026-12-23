# ==============================================================================
# SÖZLEŞME RAG ARACI (contract_tools.py)
# Amacı: Contract Agent'ın hibrit arama deposuna (ChromaDB + BM25) güvenli
# şekilde erişmesini sağlamaktır.
#
# Güvenlik Kuralları (Closure ile Sabitleme):
# 1) tenant_id LLM'in parametre listesinden GİZLENİR -> Başka şirketin
#    sözleşmesi sorgulanamaz.
# 2) active_only=True LLM'den GİZLENİR -> Süresi dolmuş (expired) eski
#    sözleşmelerdeki fiyat/indirimler asla gündeme gelemez.
# ==============================================================================

from typing import Optional
from langchain_core.tools import tool

from src.rag.store import ContractSearchStore


def create_contract_tools(store: ContractSearchStore, tenant_id: str) -> list:
    """Belirli bir şirket (tenant_id) için güvenli sözleşme RAG aracını üretir."""

    @tool
    def search_active_contracts(
        query: str,
        supplier_id: Optional[str] = None,
        top_k: int = 4,
    ) -> list[dict]:
        """
        Yalnızca aktif tedarikçi sözleşmelerinde hibrit (vektör + BM25) arama yapar.
        İndirim oranları, ödeme vadeleri, teslimat ve gecikme cezası maddelerini
        zorunlu kaynak referansı (citation) ile birlikte döndürür.
        """
        results = store.hybrid_search(
            tenant_id=tenant_id,
            query=query,
            supplier_id=supplier_id,
            active_only=True,
            top_k=top_k,
        )
        return [
            {
                "contract_id": r.chunk.contract_id,
                "supplier_id": r.chunk.supplier_id,
                "supplier_name": r.chunk.supplier_name,
                "clause_number": r.chunk.clause_number,
                "title": r.chunk.title,
                "text": r.chunk.text,
                "citation": r.chunk.citation,
                "rrf_score": r.rrf_score,
            }
            for r in results
        ]

    return [search_active_contracts]
