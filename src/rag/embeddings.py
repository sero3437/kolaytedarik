# ==============================================================================
# EMBEDDING (VEKTÖRLEŞTİRME) KATMANI (embeddings.py)
# Amacı: Metinleri anlamlarını temsil eden sayısal vektörlere çevirmektir.
#
# Tasarım Kararı (Vendor Lock-in Önleme + Offline Test Desteği):
# 1) EmbeddingProvider soyut sınıfı sayesinde Gemini veya başka bir modele
#    kolayca geçebiliriz.
# 2) LocalDeterministicEmbeddingProvider: İnternet veya API anahtarı olmadan
#    birim testleri (pytest) ve yerel denemeleri saniyeler içinde çalıştırmak için
#    Türkçe eş anlamlı kavram projeksiyonlu, 256 boyutlu deterministik vektör üretir.
# 3) GeminiEmbeddingProvider: Gerçek ortamda GEMINI_API_KEY ile çalışır.
# ==============================================================================

import hashlib
import math
import re
from abc import ABC, abstractmethod
from typing import Optional

from src.config.llm_factory import _is_missing_key
from src.config.settings import Settings, get_settings


def normalize_turkish_text(text: str) -> str:
    """Türkçe büyük/küçük harf duyarlılığını düzgün şekilde küçük harfe çevirir."""
    # Python'da standart .lower() Türkçe "İ" ve "I" harflerini bozabilir; önce elle çeviriyoruz.
    return text.replace("İ", "i").replace("I", "ı").lower()


def tokenize_turkish(text: str) -> list[str]:
    """Metni temiz kelime parçalarına (token) ayırır; hem RAG embedding hem BM25 kullanır."""
    lowered = normalize_turkish_text(text)
    return re.findall(r"[0-9a-zçğıöşü]+", lowered)


# Satın alma sözleşmelerindeki önemli eş anlamlı kavram kümeleri:
# Aynı gruptaki kelimeler (ör. "indirim" ve "iskonto") ortak kavram etiketine bağlanır.
_CONCEPT_GROUPS: dict[str, tuple[str, ...]] = {
    "concept_discount": ("indirim", "iskonto", "tenzilat", "ucuz", "kampanya"),
    "concept_penalty": ("ceza", "yaptırım", "gecikme", "ihlal", "tazminat"),
    "concept_payment": ("vade", "ödeme", "fatura", "peşin", "gün"),
    "concept_delivery": ("teslimat", "teslim", "sevkiyat", "ekspres", "kargo", "nakliye", "saat"),
    "concept_volume": ("toplu", "hacim", "miktar", "adet", "seferde"),
}


class EmbeddingProvider(ABC):
    """Tüm embedding sağlayıcılarının uymak zorunda olduğu ortak arayüz."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Sağlayıcı adını döndürür (aynı koleksiyonda model tutarlılığı için)."""

    @property
    @abstractmethod
    def dimension(self) -> int:
        """Üretilen vektörlerin boyut sayısını döndürür."""

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Birden fazla sözleşme parçasını vektör listesine çevirir."""

    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """Tek bir arama sorgusunu vektöre çevirir."""


class LocalDeterministicEmbeddingProvider(EmbeddingProvider):
    """
    Tamamen çevrimdışı (offline), hızlı ve sıfır maliyetli lokal embedding sağlayıcısı.
    Kelime kökleri, 3-gram alt parçalar ve satın alma kavram gruplarını 256 boyutlu
    birim (L2-normalize) vektöre yansıtır.
    """

    def __init__(self, dim: int = 256) -> None:
        self._dim = dim

    @property
    def provider_name(self) -> str:
        return f"local-deterministic-{self._dim}"

    @property
    def dimension(self) -> int:
        return self._dim

    def _hash_feature_to_index(self, feature: str) -> tuple[int, float]:
        """Bir özelliği (kelime veya kavramı) deterministik olarak bir vektör indeksine eşler."""
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        raw_int = int.from_bytes(digest, "little")
        idx = raw_int % self._dim
        # Çakışma gürültüsünü azaltmak için +1 veya -1 işaret belirleriz (Feature Hashing)
        sign = 1.0 if ((raw_int >> 8) & 1) == 0 else -1.0
        return idx, sign

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self._dim
        tokens = tokenize_turkish(text)

        for tok in tokens:
            # 1) Tam kelime özelliği
            idx, sign = self._hash_feature_to_index(f"w:{tok}")
            vector[idx] += sign * 1.5

            # 2) Kelimenin ilk 4 harfi (basit Türkçe gövde/ek toleransı: "indirimler" ~ "indirimi")
            if len(tok) >= 4:
                stem_idx, stem_sign = self._hash_feature_to_index(f"s:{tok[:4]}")
                vector[stem_idx] += stem_sign * 1.2

            # 3) Karakter 3-gram'ları (küçük yazım/ek farklarını yakalar)
            if len(tok) >= 3:
                for i in range(len(tok) - 2):
                    gram = tok[i : i + 3]
                    g_idx, g_sign = self._hash_feature_to_index(f"g:{gram}")
                    vector[g_idx] += g_sign * 0.4

            # 4) Satın alma eş anlamlı kavram projeksiyonu ("iskonto" <-> "indirim")
            for concept, roots in _CONCEPT_GROUPS.items():
                if any(tok.startswith(root) for root in roots):
                    c_idx, c_sign = self._hash_feature_to_index(f"c:{concept}")
                    vector[c_idx] += c_sign * 3.0

        # L2 Normalizasyon: Vektör uzunluğunu 1.0 yaparak kosinüs benzerliğini doğru kılarız
        norm = math.sqrt(sum(v * v for v in vector))
        if norm == 0.0:
            vector[0] = 1.0
            return vector
        return [round(v / norm, 6) for v in vector]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class GeminiEmbeddingProvider(EmbeddingProvider):
    """
    Google GenAI SDK (google.genai.Client) kullanan üretim seviyesi sağlayıcı.
    Not: langchain_google_genai içindeki request_options gerçek zaman aşımını
    uygulamadığı için doğrudan HttpOptions(timeout=<milisaniye>) kullanılır.
    """

    def __init__(
        self,
        api_key: str,
        model_name: str = "models/gemini-embedding-001",
        timeout_seconds: Optional[float] = None,
        base_url: Optional[str] = None,
    ) -> None:
        from google import genai
        from google.genai import types

        from src.config.llm_factory import DEFAULT_GEMINI_TIMEOUT_SECONDS

        effective_timeout_s = (
            float(timeout_seconds) if timeout_seconds is not None else float(DEFAULT_GEMINI_TIMEOUT_SECONDS)
        )
        timeout_ms = max(100, int(effective_timeout_s * 1000))
        http_opts_kwargs: dict = {
            "timeout": timeout_ms,
            "retry_options": types.HttpRetryOptions(attempts=1),
        }
        if base_url:
            http_opts_kwargs["base_url"] = base_url

        self._model_name = model_name
        self._timeout_seconds = effective_timeout_s
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(**http_opts_kwargs),
        )
        self._cached_dim: Optional[int] = None

    @property
    def provider_name(self) -> str:
        return f"gemini:{self._model_name}"

    @property
    def dimension(self) -> int:
        if self._cached_dim is None:
            sample = self.embed_query("dimension probe")
            self._cached_dim = len(sample)
        return self._cached_dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        resp = self._client.models.embed_content(model=self._model_name, contents=texts)
        return [list(emb.values) for emb in (resp.embeddings or [])]

    def embed_query(self, text: str) -> list[float]:
        resp = self._client.models.embed_content(model=self._model_name, contents=text)
        return list((resp.embeddings or [])[0].values)


def get_embedding_provider(settings: Optional[Settings] = None) -> EmbeddingProvider:
    """
    Ayarlara göre uygun Embedding sağlayıcısını döndürür:
    - 'local': Her zaman çevrimdışı lokal embedding.
    - 'gemini': Geçerli GEMINI_API_KEY zorunludur, yoksa hata verir.
    - 'auto': Geçerli GEMINI_API_KEY varsa Gemini'yi, yoksa lokal embedding'i seçer.
    """
    cfg = settings if settings is not None else get_settings()
    mode = cfg.embedding_provider

    if mode == "local":
        return LocalDeterministicEmbeddingProvider()

    if mode == "gemini":
        if _is_missing_key(cfg.gemini_api_key):
            raise ValueError(
                "EMBEDDING_PROVIDER=gemini seçili ancak GEMINI_API_KEY tanımlı değil!"
            )
        assert cfg.gemini_api_key is not None
        return GeminiEmbeddingProvider(
            api_key=cfg.gemini_api_key,
            model_name=cfg.gemini_embedding_model,
        )

    # 'auto' modu
    if not _is_missing_key(cfg.gemini_api_key):
        assert cfg.gemini_api_key is not None
        return GeminiEmbeddingProvider(
            api_key=cfg.gemini_api_key,
            model_name=cfg.gemini_embedding_model,
        )
    return LocalDeterministicEmbeddingProvider()
