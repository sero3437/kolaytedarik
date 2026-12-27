# ==============================================================================
# HİBRİT ARAMA DEPOSU: VEKTÖR (ChromaDB) + KELİME (BM25) + RRF (store.py)
# Amacı:
# 1) ContractSearchStore arayüzü ile vektör veritabanını soyutlamak (yarın
#    PostgreSQL + pgvector'a geçmek istersek sadece yeni bir sınıf ekleriz).
# 2) PRE-FILTERING (Ön Filtreleme): Arama yapılmadan ÖNCE tenant_id ve
#    status="active" filtresi uygulanır -> ne vektör arama ne de BM25,
#    başka şirketin veya süresi dolmuş sözleşmelerin metnine dokunamaz!
# 3) HYBRID SEARCH + RRF: Anlamsal (vektör) arama ile tam kelime (BM25)
#    aramasını Reciprocal Rank Fusion (RRF) formülüyle birleştirir.
# ==============================================================================

import logging
import re
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def collection_name_for_provider(base_name: str, provider_name: str) -> str:
    """
    Sağlayıcı değiştiğinde çalışan eski indeksi silmeden ayrı koleksiyon tutmak için
    güvenli ChromaDB koleksiyon adı üretir.
    """
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", provider_name).strip("_").lower() or "default"
    raw = f"{base_name}__{slug}"
    return raw[:63].rstrip("_")
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

import chromadb
from pydantic import BaseModel, Field
from rank_bm25 import BM25Okapi

from src.rag.chunker import ContractChunk
from src.rag.embeddings import EmbeddingProvider, tokenize_turkish


class SearchResult(BaseModel):
    """Hibrit aramadan dönen tek bir sözleşme maddesi ve sıralama skorları."""

    chunk: ContractChunk
    vector_rank: Optional[int] = Field(
        default=None,
        description="Vektör (anlamsal) aramadaki sırası (1 = en iyi)",
    )
    bm25_rank: Optional[int] = Field(
        default=None,
        description="BM25 (kelime) aramasındaki sırası (1 = en iyi)",
    )
    rrf_score: float = Field(..., description="Reciprocal Rank Fusion birleşik puanı")


class ContractSearchStore(ABC):
    """Tüm sözleşme arama depolarının (ChromaDB, pgvector vb.) ortak arayüzü."""

    @abstractmethod
    def upsert_chunks(self, chunks: list[ContractChunk]) -> int:
        """Sözleşme parçalarını vektör deposuna ekler veya günceller."""

    @abstractmethod
    def hybrid_search(
        self,
        tenant_id: str,
        query: str,
        supplier_id: Optional[str] = None,
        active_only: bool = True,
        top_k: int = 5,
    ) -> list[SearchResult]:
        """Şirket ve aktiflik filtresiyle Hibrit (Vektör + BM25) arama yapar."""


def _build_chroma_where(
    tenant_id: str,
    supplier_id: Optional[str] = None,
    active_only: bool = True,
) -> dict[str, Any]:
    """
    ChromaDB'nin 'where' filtre sözdizimini güvenli şekilde oluşturur.
    Not: Chroma tek koşulda düz sözlük, 2+ koşulda {"$and": [...]} bekler.
    """
    if not tenant_id or not tenant_id.strip():
        raise ValueError("Güvenlik hatası: RAG aramasında tenant_id boş olamaz!")

    conditions: list[dict[str, Any]] = [{"tenant_id": tenant_id.strip()}]
    if active_only:
        conditions.append({"status": "active"})
    if supplier_id and supplier_id.strip():
        conditions.append({"supplier_id": supplier_id.strip()})

    if len(conditions) == 1:
        return conditions[0]
    return {"$and": conditions}


def _parse_product_scope_meta(raw_value: Any) -> list[str]:
    """ChromaDB'den virgülle ayrılmış metin olarak gelen product_scope değerini listeye çevirir."""
    if raw_value is None:
        return ["all"]
    text = str(raw_value).strip()
    if not text or text.lower() == "all":
        return ["all"]
    parts = [p.strip() for p in text.split(",") if p.strip()]
    return parts or ["all"]


def _chunk_from_chroma_record(chunk_id: str, document: str, meta: dict[str, Any]) -> ContractChunk:
    """ChromaDB'den dönen ham kayıt ve metadata sözlüğünü tekrar ContractChunk nesnesine çevirir."""
    return ContractChunk(
        chunk_id=chunk_id,
        text=document,
        tenant_id=str(meta["tenant_id"]),
        contract_id=str(meta["contract_id"]),
        supplier_id=str(meta["supplier_id"]),
        supplier_name=str(meta["supplier_name"]),
        status=meta["status"],
        effective_year=int(meta["effective_year"]),
        clause_number=str(meta["clause_number"]),
        title=str(meta["title"]),
        source_file=str(meta["source_file"]),
        citation=str(meta["citation"]),
        product_scope=_parse_product_scope_meta(meta.get("product_scope")),
        start_date=str(meta["start_date"]) if meta.get("start_date") else None,
        end_date=str(meta["end_date"]) if meta.get("end_date") else None,
    )


class ChromaHybridContractStore(ContractSearchStore):
    """ChromaDB (Vektör) + BM25 (Kelime) + RRF birleştiricili yerel hibrit arama deposu."""

    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        persist_directory: Optional[str] = "data/chroma_db",
        collection_name: str = "procurement_contracts",
    ) -> None:
        self._embedder = embedding_provider

        if persist_directory is None:
            # Bellek içi mod (testler): Testlerin birbirine karışmaması için her kurulumda
            # benzersiz bir koleksiyon adı kullanılır.
            self._client = chromadb.EphemeralClient()
            resolved_name = f"{collection_name}_{uuid.uuid4().hex[:8]}"
        else:
            Path(persist_directory).mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(path=persist_directory)
            resolved_name = collection_name

        self._collection = self._client.get_or_create_collection(
            name=resolved_name,
            metadata={
                "hnsw:space": "cosine",
                "embedding_provider": self._embedder.provider_name,
            },
        )

        # Altın Kural Kontrolü: Kayıtlı koleksiyon başka bir Embedding modeliyle açıldıysa uyar!
        existing_provider = (self._collection.metadata or {}).get("embedding_provider")
        if existing_provider and existing_provider != self._embedder.provider_name:
            raise ValueError(
                f"Embedding modeli uyuşmazlığı! Koleksiyon '{existing_provider}' ile oluşturulmuş "
                f"ancak şu an '{self._embedder.provider_name}' kullanılıyor. "
                "Lütfen koleksiyonu yeniden indeksleyin (re-index) veya aynı modeli kullanın."
            )

    def upsert_chunks(self, chunks: list[ContractChunk]) -> int:
        """Sözleşme parçalarını embedding vektörleriyle birlikte ChromaDB'ye yazar."""
        if not chunks:
            return 0

        ids = [c.chunk_id for c in chunks]
        documents = [c.text for c in chunks]
        vectors = self._embedder.embed_documents(documents)
        metadatas = [
            {
                "tenant_id": c.tenant_id,
                "contract_id": c.contract_id,
                "supplier_id": c.supplier_id,
                "supplier_name": c.supplier_name,
                "status": c.status,
                "effective_year": c.effective_year,
                "clause_number": c.clause_number,
                "title": c.title,
                "source_file": c.source_file,
                "citation": c.citation,
                "product_scope": ",".join(c.product_scope) if c.product_scope else "all",
                "start_date": c.start_date or "",
                "end_date": c.end_date or "",
            }
            for c in chunks
        ]

        self._collection.upsert(
            ids=ids,
            embeddings=vectors,
            documents=documents,
            metadatas=metadatas,
        )
        return len(chunks)

    def remove_missing_contracts(self, valid_chunk_ids: set[str]) -> int:
        """Diskten silinen veya kaldırılan sözleşmelerin eski parçalarını ChromaDB'den siler."""
        existing = self._collection.get(include=[])
        existing_ids = list(existing.get("ids") or [])
        stale_ids = [cid for cid in existing_ids if cid not in valid_chunk_ids]
        if stale_ids:
            self._collection.delete(ids=stale_ids)
        return len(stale_ids)

    def delete_contract_chunks(self, contract_id: str, tenant_id: Optional[str] = None) -> int:
        """Belirli bir sözleşmenin tüm parçalarını ChromaDB'den kaldırır."""
        where_clause: dict[str, Any] = (
            {"$and": [{"tenant_id": tenant_id}, {"contract_id": contract_id}]}
            if tenant_id
            else {"contract_id": contract_id}
        )
        existing = self._collection.get(where=where_clause, include=[])
        ids = list(existing.get("ids") or [])
        if ids:
            self._collection.delete(ids=ids)
        return len(ids)

    def hybrid_search(
        self,
        tenant_id: str,
        query: str,
        supplier_id: Optional[str] = None,
        active_only: bool = True,
        top_k: int = 5,
    ) -> list[SearchResult]:
        """
        1. Önce metadata ile (tenant_id + status + supplier_id) filtreler.
        2. Filtrelenen havuzda Vektör araması yapar.
        3. Aynı filtrelenmiş havuzda BM25 kelime araması yapar.
        4. İki sıralamayı RRF (k=60) ile birleştirip en iyi 'top_k' sonucu döndürür.
        """
        where_filter = _build_chroma_where(
            tenant_id=tenant_id,
            supplier_id=supplier_id,
            active_only=active_only,
        )

        # Adım 1: ÖN FİLTRELEME — sadece yetkili ve geçerli parçaları çek
        filtered_records = self._collection.get(
            where=where_filter,
            include=["documents", "metadatas"],
        )
        filtered_ids: list[str] = filtered_records.get("ids") or []
        if not filtered_ids:
            return []

        filtered_docs: list[str] = filtered_records["documents"]
        filtered_metas: list[dict[str, Any]] = filtered_records["metadatas"]

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        chunk_by_id: dict[str, ContractChunk] = {}
        for cid, doc, meta in zip(filtered_ids, filtered_docs, filtered_metas):
            chunk = _chunk_from_chroma_record(cid, doc, meta)
            # Sorgu anında (query time) başlangıç/bitiş tarihi kontrolü:
            # Sunucu çalışırken günü dolan sözleşmeler active_only aramadan elenir.
            if active_only:
                if chunk.end_date and today_str > chunk.end_date:
                    continue
                if chunk.start_date and today_str < chunk.start_date:
                    continue
            chunk_by_id[cid] = chunk

        filtered_ids = list(chunk_by_id.keys())
        if not filtered_ids:
            return []

        # Adım 2: VEKTÖR ARAMASI (Chroma HNSW kosinüs benzerliği + aynı where filtresi)
        query_vector = self._embedder.embed_query(query)
        candidate_count = min(len(filtered_ids), max(top_k * 2, 10))
        vector_raw = self._collection.query(
            query_embeddings=[query_vector],
            where=where_filter,
            n_results=candidate_count,
            include=["metadatas", "distances"],
        )
        vector_ranked_ids: list[str] = [
            cid for cid in ((vector_raw.get("ids") or [[]])[0]) if cid in chunk_by_id
        ]
        vector_distances: list[float] = [
            dist
            for cid, dist in zip(
                (vector_raw.get("ids") or [[]])[0],
                (vector_raw.get("distances") or [[]])[0],
            )
            if cid in chunk_by_id
        ]
        vector_rank_map = {cid: rank for rank, cid in enumerate(vector_ranked_ids, start=1)}
        # Cosine space'de similarity = 1.0 - distance
        vector_sim_map = {
            cid: (1.0 - float(dist))
            for cid, dist in zip(vector_ranked_ids, vector_distances)
        }

        # Adım 3: BM25 KELİME ARAMASI (Yalnızca filtrelenmiş belgeler üzerinde!)
        tokenized_corpus = [tokenize_turkish(chunk_by_id[cid].text) for cid in filtered_ids]
        query_tokens = tokenize_turkish(query)
        bm25_rank_map: dict[str, int] = {}

        if query_tokens and any(tokenized_corpus):
            bm25 = BM25Okapi(tokenized_corpus)
            scores = bm25.get_scores(query_tokens)
            # Sadece pozitif BM25 eşleşmesi alan parçaları yüksekten düşüğe sırala
            scored_pairs = sorted(
                ((cid, float(score)) for cid, score in zip(filtered_ids, scores) if score > 0.0),
                key=lambda item: item[1],
                reverse=True,
            )
            bm25_rank_map = {cid: rank for rank, (cid, _) in enumerate(scored_pairs[:candidate_count], start=1)}

        # Adım 4: RECIPROCAL RANK FUSION (RRF, k=60) + ALAKA EŞİĞİ (Relevance Threshold)
        # Alakasız sorgularda (ör. "uzay gemisi pizza") sahte eşleşme dönmemesi için
        # ya BM25 kelime eşleşmesi bulunmalı ya da vektör benzerliği >= 0.20 olmalıdır.
        min_vector_similarity = 0.20
        rrf_k = 60
        results: list[SearchResult] = []
        for cid, chunk in chunk_by_id.items():
            v_rank = vector_rank_map.get(cid)
            b_rank = bm25_rank_map.get(cid)
            v_sim = vector_sim_map.get(cid, 0.0)
            if v_rank is None and b_rank is None:
                continue
            if b_rank is None and v_sim < min_vector_similarity:
                continue

            score = 0.0
            if v_rank is not None:
                score += 1.0 / (rrf_k + v_rank)
            if b_rank is not None:
                score += 1.0 / (rrf_k + b_rank)

            results.append(
                SearchResult(
                    chunk=chunk,
                    vector_rank=v_rank,
                    bm25_rank=b_rank,
                    rrf_score=round(score, 6),
                )
            )

        results.sort(key=lambda item: item.rrf_score, reverse=True)
        return results[:top_k]


class FallbackContractStore(ContractSearchStore):
    """
    Birincil (ör. Gemini) arama deposu çalışma anında ağ/zaman aşımı/kota hatası
    verdiğinde o istek için yerel (local) indekse düşen; hata sonrası cooldown_seconds
    (varsayılan 60 sn) boyunca birincil sağlayıcıyı atlayıp tüm isteğin ~15 sn içinde
    dönmesini sağlayan sarmalayıcı sınıf. Programlama hatalarını (TypeError vb.) gizlemez.
    """

    def __init__(
        self,
        primary_store: ContractSearchStore,
        fallback_store: ContractSearchStore,
        primary_provider_name: str,
        fallback_provider_name: str,
        cooldown_seconds: float = 60.0,
    ) -> None:
        self.primary_store = primary_store
        self.fallback_store = fallback_store
        self.primary_provider_name = primary_provider_name
        self.fallback_provider_name = fallback_provider_name
        self.cooldown_seconds: float = float(cooldown_seconds)
        self._cooldown_until: float = 0.0
        self.last_fallback_active: bool = False
        self.last_fallback_message: str = ""

    def upsert_chunks(self, chunks: list[ContractChunk]) -> int:
        return self.primary_store.upsert_chunks(chunks)

    def hybrid_search(
        self,
        tenant_id: str,
        query: str,
        supplier_id: Optional[str] = None,
        active_only: bool = True,
        top_k: int = 5,
    ) -> list[SearchResult]:
        import time
        from src.config.llm_factory import _sanitize_error_message, is_recoverable_provider_error

        now = time.monotonic()
        if now < self._cooldown_until:
            return self.fallback_store.hybrid_search(
                tenant_id=tenant_id,
                query=query,
                supplier_id=supplier_id,
                active_only=active_only,
                top_k=top_k,
            )

        try:
            results = self.primary_store.hybrid_search(
                tenant_id=tenant_id,
                query=query,
                supplier_id=supplier_id,
                active_only=active_only,
                top_k=top_k,
            )
            self._cooldown_until = 0.0
            self.last_fallback_active = False
            self.last_fallback_message = ""
            return results
        except Exception as exc:
            if not is_recoverable_provider_error(exc):
                raise
            self._cooldown_until = time.monotonic() + self.cooldown_seconds
            logger.warning(
                "Birincil arama sağlayıcısı (%s) geçici olarak erişilemedi (%s: %s); "
                "%.0f sn boyunca yerel indeks kullanılacak.",
                self.primary_provider_name,
                type(exc).__name__,
                _sanitize_error_message(exc),
                self.cooldown_seconds,
            )
            self.last_fallback_active = True
            self.last_fallback_message = (
                "Yapay zeka arama hizmetine geçici olarak ulaşılamadı; sonuçlar çevrimdışı modda getirildi."
            )
            return self.fallback_store.hybrid_search(
                tenant_id=tenant_id,
                query=query,
                supplier_id=supplier_id,
                active_only=active_only,
                top_k=top_k,
            )
