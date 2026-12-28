# ProcureAI / kolaytedarik — Satın Alma ve Tedarik Platformu

Şirketlerin kritik stok tespitinden onaylı siparişe ve mal kabule kadar satın alma süreçlerini **LangGraph**, **Pydantic v2**, **SQLite** *(kalıcı `SqliteSaver` checkpoint + denetim günlüğü)*, **ChromaDB + BM25 + RRF** ve çok kullanıcılı rol tabanlı yetkilendirme (**RBAC + Görevler Ayrılığı**) ile yöneten çok kiracılı (multi-tenant) bitirme projesidir.

> **Önemli Dürüstlük Notları:**
> - Finansal hesapların (indirim, KDV, bütçe, toplam tutar) tamamı deterministik olarak **Python'da** yapılır; yapay zeka modeli asla para hesabı yapmaz.
> - Sipariş oluşturulduğunda tedarikçiye e-posta/API iletilmez; sistem açıkça *"Sipariş oluşturuldu, tedarikçiye henüz iletilmedi."* mesajını gösterir.
> - E-posta gönderimi, herkese açık kayıt (public sign-up), Excel/PDF yükleme, ERP entegrasyonu, PostgreSQL ve canlı döviz kuru kapsam dışıdır.

---

## Klasör Yapısı

```text
.
├── .env.example                 # API anahtarı, EMBEDDING_PROVIDER, DEMO_MODE şablonu
├── DEMO_SENARYOSU.md            # 3 dakikalık jüri sunumu (Anadolu Bisiklet A.Ş.)
├── EVAL_RAPORU.md               # Dürüst çevrimdışı + canlı Gemini ölçüm raporu
├── PROGRESS.md                  # Faz bazlı geliştirme ve test günlüğü
├── pyproject.toml               # Python 3.12+ bağımlılıkları ve pytest ayarları
├── requirements-lock.txt        # Testlerin geçtiği birebir sabit paket sürümleri (yerel yol yok)
├── data/
│   ├── procurement.db           # Yerel SQLite DB (+ *_checkpoints.db LangGraph kalıcı durumu)
│   ├── adventureworks/          # Microsoft AdventureWorks (MIT) ham CSV + README_DATA_SOURCE.md
│   ├── contracts/               # Temel 4 sözleşme (11 madde: Alpha & Beta)
│   │   └── anadolu/             # 12 kurgusal Türkçe sözleşme (31 madde: Anadolu Bisiklet A.Ş.)
│   └── eval/                    # Sabit 50 soru (a97f15f), 10 eval-only madde, ham Gemini çıktısı
├── src/
│   ├── api/app.py               # FastAPI sunucusu, e-posta/oturum güvenliği, güvenlik başlıkları
│   ├── web/                     # 6 sayfalık sade Türkçe + mobil uyumlu (375px) arayüz
│   ├── config/                  # settings.py (.env) ve llm_factory.py (timeout=12s, max_retries=1)
│   ├── schemas/                 # Pydantic v2 modelleri ve LangGraph ProcurementState
│   ├── db/                      # SQLiteRepository, CLI kullanıcı/şirket aracı, seed & importer
│   ├── tools/                   # Deterministik Python/SQL araçları (tenant_id izolasyonlu)
│   ├── rag/                     # Madde bazlı chunker, embeddings, ChromaDB + BM25 + RRF + fallback
│   ├── agents/                  # 5 uzman ajan (Inventory, Supplier, Contract, Procurement, Logistics)
│   ├── graph/                   # LangGraph orkestrasyonu ve SqliteSaver HITL onayı
│   ├── security/                # TenantContext, PBKDF2 parola/token hash, RBAC ve SoD
│   ├── observability/           # WorkflowTracer (admin-only Teknik Detaylar)
│   └── eval/                    # Golden Eval Suite (9 kural senaryosu) + qa_benchmark + live runner
└── tests/                       # 167+ otomatik birim, entegrasyon, restart ve güvenlik testi
```

---

## Kurulum ve Başlatma (Windows — Adım Adım)

### Gereksinimler
- **Windows** + **Python 3.12** *(testlerin doğrulandığı sürüm: `Python 3.12.16`)*
- **Git**

### 1. Depoyu klonlayın
```powershell
git clone https://github.com/sero3437/kolaytedarik.git
cd kolaytedarik
```

### 2. Sanal ortam (`.venv`) oluşturun ve bağımlılıkları kurun
Testlerin geçtiği birebir sürümler yerel yol içermeden **`requirements-lock.txt`** içinde sabitlenmiştir (`119` paket):
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```
*(İsteğe bağlı: `uv` kullanıyorsanız `uv venv --python 3.12 .venv` ve `uv pip install -r requirements-lock.txt` komutları da çalışır.)*

### 3. İsteğe bağlı `.env` ayar dosyası
Canlı Gemini kullanmak istemiyorsanız bu adımı atlayabilirsiniz; sistem çevrimdışı modda açılır. Ayarları özelleştirmek için `.env.example` dosyasını `.env` olarak kopyalayın:
- Varsayılan LLM modeli: **`gemini-3.5-flash-lite`** *(`gemini-2.5-flash` 1 Aralık 2026 itibarıyla kapatılıp bu modele yönlendirildi)*.
- Varsayılan embedding modeli: **`models/gemini-embedding-001`**.
- `EMBEDDING_PROVIDER`: **`local` (varsayılan)** | `auto` | `gemini`. Gemini embedding için `0.20` alaka eşiği henüz kalibre edilmediğinden (cevap-yok setinde `10/10` yanlışlıkla madde döndürdüğü için) varsayılan **`local`** tutulur; canlı Gemini ile madde okuma seçeneği kullanılabilir olmaya devam eder. Sağlayıcı değiştiğinde her sağlayıcı ayrı ChromaDB koleksiyonunda tutulduğu için çalışan eski indeks silinmez.

### 4. Demo verilerini yükleyin
```powershell
.\.venv\Scripts\python.exe -m src.db.seed
.\.venv\Scripts\python.exe -m src.db.import_adventureworks
```
*(Not: `seed` temel Alpha/Beta şirketlerini kurar; `import_adventureworks` ise Microsoft AdventureWorks verisinden kurgusal **Anadolu Bisiklet A.Ş.** şirketini ekler.)*

### 5. Sunucuyu başlatın
- **Jüri sunumu / demo modu (`DEMO_MODE=true`, internetten bağımsız):**
  ```powershell
  $env:DEMO_MODE = "true"
  $env:EMBEDDING_PROVIDER = "local"
  .\.venv\Scripts\uvicorn.exe src.api.app:app --host 127.0.0.1 --port 8000
  ```
  Tarayıcıda **`http://127.0.0.1:8000`** adresini açın.
- **Üretim / güvenli mod (`DEMO_MODE=false` varsayılan):**
  ```powershell
  $env:DEMO_MODE = "false"
  .\.venv\Scripts\uvicorn.exe src.api.app:app --host 127.0.0.1 --port 8000
  ```

### 6. Testleri çalıştırın
```powershell
.\.venv\Scripts\pytest.exe -q
```
*(Testler `.env` içinde anahtar olsa bile `tests/conftest.py` sayesinde her zaman `EMBEDDING_PROVIDER=local` ile çalışır.)*

### Yardımcı Komutlar
- **İlk gerçek şirket + yönetici oluşturma** *(parola `getpass` ile gizli sorulur, varsayılan parola yok, en az 10 karakter)*:
  `.\.venv\Scripts\python.exe -m src.security.auth_cli create-tenant-admin --tenant-id tenant_acme --tenant-name "Acme A.Ş." --email admin@acme.com --display-name "Acme Admin"`
- **Demo teklif tarihlerini yenileme** *(gerçek şirketlere, stok ve siparişlere dokunmaz)*:
  `.\.venv\Scripts\python.exe -m src.db.seed --refresh-quotes`
- **AdventureWorks `tenant_anadolu` içe aktarma / prova sıfırlama** *(yedek alır; kullanıcıları korur)*:
  `.\.venv\Scripts\python.exe -m src.db.import_adventureworks`
  `.\.venv\Scripts\python.exe -m src.db.import_adventureworks --reset-demo`
- **Sözleşme indeksleme:**
  `.\.venv\Scripts\python.exe -m src.rag.ingest`
- **Sabit soru seti ölçümü:**
  `.\.venv\Scripts\python.exe -m src.eval.qa_benchmark` *(çevrimdışı)*

---

## Web Arayüzü — 6 Sayfa ve Yetki Sınırları

- **Kontrol Merkezi (`/`):** En üstte **"Onayınızı bekleyen siparişler"** kartı, ucuz-yavaş / pahalı-hızlı karşılaştırması, gerekçeli alternatif tedarikçi seçimi, onay/red penceresi ve stok tablosu. **`-50 Stok Düş`** butonu yalnızca `DEMO_MODE=true` iken görünür ve sunucuda da bu koşula bağlıdır. **`Teknik Detaylar`** (`WorkflowTracer`) yalnızca `admin` için varsayılanı kapalı `<details>` altındadır.
- **Siparişler (`/orders`):** Ürün/tedarikçi adı + küçük kod + `219.779,04 TL` biçiminde resmi siparişler, **PO PDF / Belge** çıktısı ve **Teslim Al** *(mal kabul — Görevler Ayrılığı korumalı)*. Normal kullanıcılara sade Türkçe gösterilir; `Logistics Agent`/`HITL` gibi teknik terimler yalnızca `admin`'e görünür.
- **Sözleşmeler (`/contracts`):** Aktif/süresi dolmuş sözleşme arşivi, tam metin modalı, `.md` indirme ve şirkete özel örnek aramalar. Teknik terimler (`RAG`, `BM25`, `RRF`, `Pre-Filtering`) yalnızca `admin`'e görünür.
- **Karar Geçmişi (`/history` — yalnızca `approver` & `admin`):** Talep, onay, red, tedarikçi değişikliği, teslim alma, güncelliğini yitirme ve başarısız talep kayıtları (`Europe/Istanbul` `DD.MM.YYYY HH:MM`). `375px` telefonlarda kart düzenindedir.
- **Sistem Testleri (`/eval` — yalnızca `admin`):** 9 senaryoluk kural tabanlı `Golden Eval Suite` ve RBAC izin matrisi.
- **Kullanıcılar (`/users` — yalnızca `admin`):** Kullanıcı ekleme (tek seferlik geçici şifre, en az 10 karakter, ilk girişte zorunlu şifre değişimi), rol güncelleme, pasife alma/aktifleştirme ve şifre sıfırlama. Kullanıcılar geçmiş onay kayıtlarını korumak için silinmez.

---

## `DEMO_MODE` ve Demo Hesapları (E-posta ile Giriş, Şifre: `1234`)

Güvenlik gereği `DEMO_MODE` varsayılan olarak **`false`** değerindedir. Demo hesaplar **yalnızca `DEMO_MODE=true` iken** oluşur ve giriş yapabilir; `DEMO_MODE=false` olduğunda mevcut demo oturumları da geçersiz sayılır.

| E-posta | Şirket | Ad | Rol |
| :--- | :--- | :--- | :--- |
| `anadolu.admin@example.com` | Anadolu Bisiklet A.Ş. *(AdventureWorks MIT)* | Zeynep Anadolu Admin | Yönetici |
| `anadolu.approver@example.com` | Anadolu Bisiklet A.Ş. | Kemal Anadolu Müdür | Onay Yetkilisi |
| `anadolu.operator@example.com` | Anadolu Bisiklet A.Ş. | Emre Anadolu Operatör | Operatör |
| `anadolu.viewer@example.com` | Anadolu Bisiklet A.Ş. | Elif Anadolu İzleyici | İzleyici |
| `alpha.admin@example.com` | Alpha Endüstriyel Elektronik A.Ş. | Selin Admin | Yönetici |
| `alpha.approver@example.com` | Alpha Endüstriyel Elektronik A.Ş. | Ahmet Müdür | Onay Yetkilisi |
| `alpha.operator@example.com` | Alpha Endüstriyel Elektronik A.Ş. | Ece Operatör | Operatör |
| `alpha.viewer@example.com` | Alpha Endüstriyel Elektronik A.Ş. | Ali İzleyici | İzleyici |
| `beta.admin@example.com` | Beta Medikal Cihazlar Ltd. | Burak Beta Admin | Yönetici |
| `beta.approver@example.com` | Beta Medikal Cihazlar Ltd. | Deniz Beta Müdür | Onay Yetkilisi |
| `beta.operator@example.com` | Beta Medikal Cihazlar Ltd. | Mert Beta Operatör | Operatör |

*(Not: `anadolu.*@example.com` hesapları yalnızca `tenant_anadolu` içe aktarıldıysa oluşturulur. AdventureWorks verilerinin dönüşümünde tek sabit kur kullanılmıştır: **`51,5492 TRY`**, TCMB `25.12.2026`, Bülten `2026/244`.)*

---

## Ölçülen Gerçek Sonuçlar (Özet)

- **Otomatik test paketi:** **`167 passed in 245.16s (0:04:05)`** *(`.env` içinde gerçek anahtar varken bile `tests/conftest.py` yerel sağlayıcıyı zorlar)*.
- **Kural tabanlı `Golden Eval Suite`:** **`9/9` (`%100`)** — *(sabit kural/güvenlik/matematik senaryoları; AI doğruluğu değildir)*.
- **Sabit `50` soruluk sözleşme değerlendirmesi** *(ayrıntılar: [EVAL_RAPORU.md](EVAL_RAPORU.md), ham veri: `data/eval/gemini_live_raw_results.json`)*:
  - *Sınırlılık uyarısı:* Kümeler küçüktür (`6`, `10`, `10`, `24`), tek kez çalıştırılmıştır ve aynı ekip tarafından yazılmıştır; genel bir doğruluk iddiası değildir. `24` erişim sorusunun `19`'unda aday havuzu `<= 5` maddedir (yalnızca `RET-04`, `RET-07`, `RET-20`, `RET-22`, `RET-23` daha büyük havuza sahiptir); bu yüzden ana erişim ölçütü **Rank 1**'dir (rastgele seçim beklenen değeri: `~7/24`).

| Bölüm | Kural Tabanlı / Çevrimdışı (`local-deterministic-256`) | Canlı Gemini (`gemini-3.5-flash-lite` + `models/gemini-embedding-001`) |
|---|---:|---:|
| Erişim — Rank 1 (`24`; rastgele `~7/24`) | `13/24` | `17/24` |
| Çıkarım — Mevcut (`6`) / Yeni Eval-Only (`10`) | `6/6` / `2/10` | `5/6` / `10/10` *(doğrulayıcı sonrası; `0` hatalı red)* |
| Cevap Yok (`10`) | `7/10` | `0/10` *(`0.20` eşiği kalibresiz — varsayılan `EMBEDDING_PROVIDER=local`)* |
| Güvenlik (Süresi Dolmuş / Başka Şirket) | `0` / `0` | `0` / `0` |

- **Bilinen kısıt / gelecek çalışma:** Gemini embedding (`models/gemini-embedding-001`) için sağlayıcıya özel alaka eşiği kalibrasyonu henüz yapılmamıştır; bu nedenle varsayılan arama sağlayıcısı `local` olarak ayarlanmıştır. Canlı Gemini ile sözleşme maddesi okuma (`LLM`) seçeneği mevcuttur.
