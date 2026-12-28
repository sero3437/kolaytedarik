# ==============================================================================
# AYARLAR MODÜLÜ (settings.py)
# Amacı: .env dosyasındaki gizli API anahtarlarını ve proje ayarlarını güvenli
# şekilde okuyup doğrulamaktır. Böylece kodun içine şifre/anahtar yazılmaz.
# ==============================================================================

from typing import Literal, Optional  # Tip ipuçları: Literal = sadece belirli sabit değerler, Optional = boş (None) olabilir
from pydantic import Field  # Ayar alanlarına varsayılan değer ve açıklama eklemek için
from pydantic_settings import BaseSettings, SettingsConfigDict  # .env dosyasını otomatik okuyan Pydantic sınıfı


# "class" Python'da bir kalıp (şablon) tanımlar.
# Parantez içindeki (BaseSettings) ise bu kalıbın .env dosyasından otomatik veri okuyabilmesini sağlar.
class Settings(BaseSettings):
    """Uygulamanın tüm yapılandırma ayarlarını tutan ve doğrulayan sınıf."""

    # model_config: Pydantic Settings'e ".env" dosyasını nasıl okuyacağını söyler.
    # env_file=".env" -> Kök dizindeki .env dosyasını oku (yoksa varsayılanları kullan).
    # env_file_encoding="utf-8" -> Türkçe karakterlerde sorun çıkmasın.
    # extra="ignore" -> .env içinde fazladan başka değişken varsa hata verme, görmezden gel.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Hangi yapay zeka sağlayıcısı kullanılacak?
    # Literal[...] sayesinde sadece bu 4 kelimeden biri kabul edilir; yazım hatası olursa sistem baştan uyarır.
    llm_provider: Literal["gemini", "openai", "anthropic", "ollama"] = Field(
        default="gemini",
        description="Kullanılacak LLM sağlayıcısı",
    )

    # Google Gemini API ayarları (varsayılan sağlayıcımız)
    gemini_api_key: Optional[str] = Field(
        default=None,
        description="Google AI Studio'dan alınan Gemini API anahtarı",
    )
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        description="Kullanılacak kararlı Gemini model adı (gemini-2.5-flash 1 Aralık 2026'da kapatılıp bu modele yönlendirildi)",
    )

    # İleride tek satırla geçiş yapabilmemiz için diğer sağlayıcıların ayarları (opsiyonel)
    openai_api_key: Optional[str] = Field(default=None)
    openai_model: str = Field(default="gpt-4o-mini")

    anthropic_api_key: Optional[str] = Field(default=None)
    anthropic_model: str = Field(default="claude-3-5-haiku-latest")

    ollama_base_url: str = Field(default="http://localhost:11434")
    ollama_model: str = Field(default="llama3.1")

    # Veritabanı ve döngü kontrol ayarları
    database_path: str = Field(
        default="data/procurement.db",
        description="SQLite veritabanı dosyasının yolu",
    )
    max_procurement_retries: int = Field(
        default=2,
        ge=0,  # ge=0 -> "0 veya daha büyük tam sayı" olmak zorunda (negatif olamaz)
        description="Uygun teklif bulunamadığında en fazla kaç kez geri dönülebileceği",
    )

    # Sözleşme RAG ve Vektör Veritabanı ayarları
    # Not: Gemini embedding için 0.20 benzerlik eşiği henüz kalibre edilmediğinden (10/10
    # cevap-yok sorusunda madde döndürdü) varsayılan sağlayıcı 'local' olarak tutulur.
    embedding_provider: Literal["auto", "gemini", "local"] = Field(
        default="local",
        description="Embedding sağlayıcısı: varsayılan local (offline/kalibreli); isteğe bağlı auto veya gemini",
    )
    gemini_embedding_model: str = Field(
        default="models/gemini-embedding-001",
        description="Kullanılacak Gemini Embedding model adı",
    )
    chroma_persist_dir: str = Field(
        default="data/chroma_db",
        description="ChromaDB vektör veritabanının kaydedileceği klasör",
    )
    contracts_dir: str = Field(
        default="data/contracts",
        description="Sözleşme belgelerinin bulunduğu klasör",
    )

    # Güvenlik, Oturum ve Demo Modu ayarları
    demo_mode: bool = Field(
        default=False,
        description="Demo modu (True ise hızlı giriş, demo sıfırlama ve admin rol geçişi açılır)",
    )
    session_ttl_seconds: int = Field(
        default=3600,
        ge=60,
        description="Oturum token geçerlilik süresi (saniye)",
    )
    login_max_attempts: int = Field(
        default=5,
        ge=1,
        description="Zaman penceresi içinde izin verilen azami başarısız giriş denemesi",
    )
    login_window_seconds: int = Field(
        default=60,
        ge=10,
        description="Giriş hız sınırı (rate limit) zaman penceresi (saniye)",
    )


# "def" Python'da bir fonksiyon (iş yapan kod bloğu) tanımlar.
# "-> Settings" bu fonksiyonun geriye bir Settings nesnesi döndüreceğini belirtir.
def get_settings() -> Settings:
    """Ortam değişkenlerinden (.env) güncel ayarları yükleyip döndürür."""
    return Settings()
