# ==============================================================================
# LLM FABRİKASI (llm_factory.py)
# Amacı: Ajanları tek bir yapay zeka sağlayıcısına kilitlememek (Vendor Lock-in önlemek).
# Tüm ajanlar modeli sadece buradaki get_llm() fonksiyonundan ister.
# Yarın Gemini yerine Claude veya OpenAI kullanmak isterseniz sadece .env değişir.
# ==============================================================================

import re
from typing import Optional
from langchain_core.language_models.chat_models import BaseChatModel  # Tüm LangChain sohbet modellerinin ortak ata sınıfı
from src.config.settings import Settings, get_settings

# API çağrılarında kullanıcının asla ~15 saniyeden fazla beklememesi için kısa zaman aşımı
DEFAULT_GEMINI_TIMEOUT_SECONDS: float = 12.0
DEFAULT_GEMINI_MAX_RETRIES: int = 1

_KEY_REDACT_RE = re.compile(r"(AIza[0-9A-Za-z_\-]{10,}|(?:api_?key|key)\s*[=:]\s*[^\s&'\"]+)", re.IGNORECASE)
_PROGRAMMING_ERRORS = (
    AssertionError,
    AttributeError,
    ImportError,
    IndexError,
    KeyError,
    NameError,
    SyntaxError,
    TypeError,
    ZeroDivisionError,
)
_PROVIDER_MODULE_PREFIXES = ("google", "httpx", "httpcore", "urllib", "requests", "grpc", "openai", "anthropic")


def _sanitize_error_message(raw_message: object) -> str:
    """Hata mesajından API anahtarı benzeri gizli değerleri maskeler."""
    return _KEY_REDACT_RE.sub("REDACTED", str(raw_message))


def is_recoverable_provider_error(exc: BaseException) -> bool:
    """
    Ağ, zaman aşımı, kota veya sağlayıcı kaynaklı hataları True döndürür.
    Programlama hatalarını (TypeError, AttributeError vb.) asla sessizce yutmamak için False döndürür.
    """
    if isinstance(exc, _PROGRAMMING_ERRORS):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    mod = type(exc).__module__ or ""
    if mod.startswith(_PROVIDER_MODULE_PREFIXES):
        return True
    name = type(exc).__name__
    return any(
        tok in name
        for tok in ("Timeout", "Connection", "ServiceUnavailable", "ResourceExhausted", "DeadlineExceeded", "RateLimit", "APIError")
    )


def _is_missing_key(api_key: Optional[str]) -> bool:
    """API anahtarının boş veya .env.example içindeki örnek metin olup olmadığını kontrol eder."""
    if not api_key:
        return True
    cleaned = api_key.strip()
    # Örnek dosyadaki "your_..._here" yazısı değiştirilmemişse anahtar geçersiz sayılır.
    return cleaned == "" or cleaned.startswith("your_")


def get_llm(settings: Optional[Settings] = None, temperature: float = 0.0) -> BaseChatModel:
    """
    Ayarlara göre uygun yapay zeka (LLM) nesnesini oluşturup döndürür.

    Parametreler:
        settings: İsteğe bağlı Settings nesnesi. Verilmezse .env'den otomatik okunur.
        temperature: Modelin yaratıcılık derecesi (0.0 = en tutarlı/deterministik cevaplar).
                     Satın alma ve veri işleme ajanlarında 0.0 tercih edilir.
    """
    # Eğer dışarıdan özel bir settings verilmediyse ("is None"), varsayılan ayarları yükle.
    cfg = settings if settings is not None else get_settings()
    provider = cfg.llm_provider

    # 1) VARSAYILAN SAĞLAYICI: GOOGLE GEMINI
    if provider == "gemini":
        if _is_missing_key(cfg.gemini_api_key):
            # "raise ValueError(...)" anlamlı bir hata mesajı ile programı durdurur.
            raise ValueError(
                "GEMINI_API_KEY tanımlı değil! Lütfen '.env.example' dosyasını '.env' olarak "
                "kopyalayın ve Google AI Studio'dan aldığınız GEMINI_API_KEY değerini girin."
            )
        # Lazy import: İlgili kütüphaneyi sadece gerçekten o sağlayıcı seçildiğinde içeri aktarırız.
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=cfg.gemini_model,
            google_api_key=cfg.gemini_api_key,
            temperature=temperature,
            timeout=DEFAULT_GEMINI_TIMEOUT_SECONDS,
            max_retries=DEFAULT_GEMINI_MAX_RETRIES,
        )

    # 2) OPSİYONEL SAĞLAYICI: OPENAI (GPT-4o-mini vb.)
    if provider == "openai":
        if _is_missing_key(cfg.openai_api_key):
            raise ValueError(
                "OPENAI_API_KEY tanımlı değil! '.env' dosyasına geçerli bir OpenAI anahtarı ekleyin."
            )
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as exc:
            raise ImportError(
                "OpenAI kullanmak için 'langchain-openai' paketini kurmalısınız: "
                "uv pip install langchain-openai"
            ) from exc

        return ChatOpenAI(
            model=cfg.openai_model,
            api_key=cfg.openai_api_key,
            temperature=temperature,
        )

    # 3) OPSİYONEL SAĞLAYICI: ANTHROPIC (CLAUDE)
    if provider == "anthropic":
        if _is_missing_key(cfg.anthropic_api_key):
            raise ValueError(
                "ANTHROPIC_API_KEY tanımlı değil! '.env' dosyasına Anthropic Console anahtarını ekleyin."
            )
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as exc:
            raise ImportError(
                "Claude API kullanmak için 'langchain-anthropic' paketini kurmalısınız: "
                "uv pip install langchain-anthropic"
            ) from exc

        return ChatAnthropic(
            model=cfg.anthropic_model,
            api_key=cfg.anthropic_api_key,
            temperature=temperature,
        )

    # 4) OPSİYONEL SAĞLAYICI: OLLAMA (TAMAMEN LOKAL MODEL)
    if provider == "ollama":
        try:
            from langchain_ollama import ChatOllama
        except ImportError as exc:
            raise ImportError(
                "Ollama kullanmak için 'langchain-ollama' paketini kurmalısınız: "
                "uv pip install langchain-ollama"
            ) from exc

        return ChatOllama(
            model=cfg.ollama_model,
            base_url=cfg.ollama_base_url,
            temperature=temperature,
        )

    raise ValueError(f"Desteklenmeyen LLM sağlayıcısı: {provider}")
