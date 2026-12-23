# ProcureAI — Agentic AI Satın Alma ve Tedarik Platformu

Şirketlerin kritik stok tespitinden sipariş ve lojistik takibine kadar tüm satın alma süreçlerini **Hibrit State-Graph (LangGraph)**, **Pydantic v2**, **Hybrid RAG (ChromaDB + BM25 + RRF)**, **Human-in-the-Loop (HITL)** ve **RBAC + Multi-Tenant Güvenlik** mimarisiyle yöneten çok kiracılı (Multi-Tenant) Agentic AI platformudur.

## Klasör Yapısı

```text
.
├── .env.example                 # API anahtarı, DEMO_MODE ve güvenlik ayar şablonu
├── pyproject.toml               # Python 3.12+ bağımlılıkları ve pytest ayarları
├── data/
│   ├── procurement.db           # Yerel SQLite veritabanı (boşsa otomatik seed edilir)
│   └── contracts/               # Sözleşme RAG belgeleri (aktif 2026 & süresi dolmuş 2024)
├── src/
│   ├── api/                     # FastAPI sunucusu, token doğrulama, güvenlik başlıkları
│   ├── web/                     # Çok sayfalı SaaS arayüzü (/, /orders, /contracts, /eval)
│   ├── config/                  # Ayarlar (.env) ve sağlayıcıdan bağımsız LLMFactory
│   ├── schemas/                 # Pydantic v2 veri modelleri ve LangGraph Shared State
│   ├── db/                      # Repository arayüzü, SQLite implementasyonu ve seed
│   ├── tools/                   # Deterministik Python/SQL araçları (güvenli tenant_id enjeksiyonu)
│   ├── rag/                     # Madde bazlı chunker, embedding, ChromaDB + BM25 + RRF
│   ├── agents/                  # 5 uzman ajan (Inventory, Supplier, Contract, Procurement, Logistics)
│   ├── graph/                   # LangGraph orkestrasyonu, HITL Checkpoint & Interrupt
│   ├── security/                # TenantContext ve RBAC rol izin matrisi
│   ├── observability/           # WorkflowTracer kara kutu süre/span ölçümü
│   └── eval/                    # Altın senaryolu otomatik değerlendirme (Eval) motoru
└── tests/                       # Otomatik birim, entegrasyon ve güvenlik regresyon testleri
```

## Kurulum ve Sunucuyu Başlatma

1. `.env.example` dosyasını `.env` olarak kopyalayın (isteğe bağlı olarak `GEMINI_API_KEY` girin; boşsa sistem deterministik/offline modda çalışır).
2. Web sunucusunu başlatın:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn src.api.app:app --host 127.0.0.1 --port 8000
   ```
3. Tarayıcıda **`http://127.0.0.1:8000`** adresini açın.
4. Tüm testleri çalıştırmak için:
   ```powershell
   .\.venv\Scripts\pytest.exe -v
   ```

## Web Arayüzü Sayfaları

- **Kontrol Merkezi (`/`):** Kritik stok tablosu, `-50 Tüket` stok simülasyonu, 5 ajanı başlatma, aday tedarikçi karşılaştırmalı **HITL Yetkili Onay Kapısı** ve canlı **WorkflowTracer** adım/süre çizelgesi.
- **Siparişler & Lojistik (`/orders`):** Onaylanan resmi `PO-...` siparişleri, **PO PDF / Belge** yazdırma çıktısı ve **Teslim Al (Mal Kabul)** işlemi.
- **Sözleşmeler & RAG (`/contracts`):** Şirkete ait aktif/süresi dolmuş sözleşme kartları, tam metin modalı, `.md` indirme ve canlı Hybrid RAG arama testi.
- **Güvenlik & Eval Karnesi (`/eval`):** Tek tıkla otomatik değerlendirme sınavı ve **RBAC Rol Yetki Matrisi**.

## `DEMO_MODE` ve Demo Hesapları

Güvenlik gereği `DEMO_MODE` varsayılan olarak **`false`** değerindedir:
- **`DEMO_MODE=false` (Varsayılan / Üretim Modu):** Hızlı giriş (`quick_login`), `/api/auth/accounts`, `/api/demo/reset`, admin rol/şirket geçişi (`impersonate`), `/docs`, `/redoc` ve `/openapi.json` kapalıdır. Başlattığınız satın alma sürecini kendiniz onaylayamazsınız (Görevler Ayrılığı / SoD).
- **`DEMO_MODE=true` (Jüri / Sunum Modu):** `.env` içinde `DEMO_MODE=true` ayarlandığında giriş ekranında tek tıkla demo hesap kartları, üst barda admin rol geçişi ve `Sıfırla` butonu açılır.

### Hazır Demo Hesapları (Şifre: `1234`)

| Kullanıcı Adı | Şirket (`tenant_id`) | Ad | Rol (`role`) |
| :--- | :--- | :--- | :--- |
| `alpha_admin` | `tenant_alpha` | Selin Admin | `admin` |
| `alpha_approver` | `tenant_alpha` | Ahmet Müdür | `approver` |
| `alpha_operator` | `tenant_alpha` | Ece Operatör | `operator` |
| `alpha_viewer` | `tenant_alpha` | Ali İzleyici | `viewer` |
| `beta_admin` | `tenant_beta` | Burak Beta Admin | `admin` |
| `beta_approver` | `tenant_beta` | Deniz Beta Müdür | `approver` |
| `beta_operator` | `tenant_beta` | Mert Beta Operatör | `operator` |
