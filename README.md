# Agentic AI Satın Alma ve Tedarik Platformu

Şirketlerin kritik stok tespitinden sipariş ve lojistik takibine kadar tüm satın alma süreçlerini **Hibrit State-Graph (LangGraph)**, **Pydantic v2**, **RAG** ve **Human-in-the-Loop** mimarisiyle yöneten çok kiracılı (Multi-Tenant) Agentic AI platformudur.

## Klasör Yapısı

```text
.
├── .env.example                 # API anahtarı ve model ayar şablonu
├── pyproject.toml               # Python 3.12+ bağımlılıkları ve pytest ayarları
├── data/
│   ├── procurement.db           # Yerel SQLite veritabanı (seed sonrası oluşur)
│   └── contracts/               # Adım 3: Sözleşme RAG belgeleri
├── src/
│   ├── config/                  # Ayarlar (.env) ve sağlayıcıdan bağımsız LLMFactory
│   ├── schemas/                 # Pydantic v2 veri modelleri ve LangGraph Shared State
│   ├── db/                      # Repository arayüzü, SQLite implementasyonu ve örnek veri
│   ├── tools/                   # Deterministik Python/SQL araçları (güvenli tenant_id enjeksiyonu)
│   ├── agents/                  # Adım 3 & 4: 5 uzman ajan
│   └── graph/                   # Adım 4 & 5: LangGraph orkestrasyonu ve Checkpoint
└── tests/
    └── test_step2_foundation.py # Adım 2 doğrulama testleri
```

## Kurulum ve Çalıştırma

1. `.env.example` dosyasını kopyalayıp `.env` oluşturun ve `GEMINI_API_KEY` değerini girin.
2. Veritabanını örnek verilerle (`tenant_alpha` ve `tenant_beta`) başlatın:
   ```powershell
   .\.venv\Scripts\python.exe -m src.db.seed
   ```
3. Birim testlerini çalıştırın:
   ```powershell
   .\.venv\Scripts\pytest.exe -v
   ```
