# ==============================================================================
# SÖZLEŞME İNDEKSLEME BORU HATTI (ingest.py)
# Amacı: data/contracts/ klasöründeki tüm sözleşme belgelerini okuyup madde
# bazlı parçalara (chunk) ayırmak ve ChromaDB + BM25 hibrit deposuna yüklemektir.
#
# Çalıştırma komutu:
#   .\.venv\Scripts\python.exe -m src.rag.ingest
# ==============================================================================

from pathlib import Path
from typing import Optional

from src.config.settings import get_settings
from src.rag.chunker import load_all_contract_chunks
from src.rag.embeddings import EmbeddingProvider, get_embedding_provider
from src.rag.store import ChromaHybridContractStore


def ingest_contracts(
    contracts_dir: str | Path = "data/contracts",
    persist_directory: Optional[str] = "data/chroma_db",
    embedding_provider: Optional[EmbeddingProvider] = None,
) -> tuple[ChromaHybridContractStore, int]:
    """
    Sözleşmeleri yükler, parçalar ve vektör deposuna indeksler.
    Geriye (depo_nesnesi, indekslenen_parça_sayısı) ikilisini döndürür.
    """
    embedder = embedding_provider if embedding_provider is not None else get_embedding_provider()
    chunks = load_all_contract_chunks(contracts_dir=contracts_dir)
    store = ChromaHybridContractStore(
        embedding_provider=embedder,
        persist_directory=persist_directory,
    )
    count = store.upsert_chunks(chunks)
    # Diskten silinen sözleşmelerin eski parçalarını ChromaDB'den temizle
    store.remove_missing_contracts({c.chunk_id for c in chunks})
    return store, count


if __name__ == "__main__":
    settings = get_settings()
    embedder = get_embedding_provider(settings)
    store, total_chunks = ingest_contracts(
        contracts_dir=settings.contracts_dir,
        persist_directory=settings.chroma_persist_dir,
        embedding_provider=embedder,
    )

    print(f"Sözleşme indeksleme tamamlandı ({embedder.provider_name}): {total_chunks} madde parçası yüklendi.")
    demo_results = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="100 adet toplu alım indirimi ve ödeme vadesi",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=3,
    )
    print(f"Örnek arama (tenant_alpha, SUP-A1, active_only=True) -> {len(demo_results)} sonuç:")
    for item in demo_results:
        print(
            f"  - RRF={item.rrf_score:.4f} (V:{item.vector_rank}, BM25:{item.bm25_rank}) "
            f"| {item.chunk.citation}"
        )
