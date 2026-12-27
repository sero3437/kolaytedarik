# PROGRESS.md — ProcureAI / kolaytedarik Sertleştirme Günlüğü

## Temel Bilgiler
- **Başlangıç Commit:** `926504f` (62/62 Pytest PASSED)
- **Çalışma Dalı:** `hardening`
- **Veritabanı Yedeği:** `data/procurement.db.backup_20261227`
- **Ortam:** `.venv\Scripts\python.exe` / `.venv\Scripts\pytest.exe -q`

## Alınan Kararlar
- **1.1 Demo teklif yenileme:** Mevcut siparişlere ve ürün stoklarına dokunmadan yalnızca `supplier_quotes.valid_until` tarihlerini yenileyen CLI komutu (`python -m src.db.seed --refresh-quotes`).
- **1.4 Sözleşme ürün kapsamı:** Eski/test `.md` sözleşmelerinde `product_scope` yoksa geriye dönük uyumluluk için `"all"` varsayılır; mevcut `data/contracts/*.md` dosyalarına açık `product_scope` eklenir.
- **1.6 Para birimi kıyaslaması:** Referans baz para birimi varsayılan `"TRY"`; farklı para birimindeki teklifler kıyaslamadan çıkarılır ve `compared_suppliers` içinde görünür gerekçeyle listelenir.

## Phase 1 — Yanlış Sipariş Bugları (TAMAMLANDI — ONAY BEKLİYOR, COMMIT EDİLMEDİ)
- [x] **1.1** Sabitlenmiş `"2027-01-01"` tarihleri göreli yapıldı + `python -m src.db.seed --refresh-quotes` CLI eklendi
- [x] **1.2** Çift sipariş engeli (`awaiting_approval` varken yeni workflow `409` + DB transaction içi açık sipariş kontrolü)
- [x] **1.3** Bayat onay engeli (onay anında fiyat, `valid_until`, stok ve miktar kontrolü; değiştiyse `409` + eski oturum kapatılır)
- [x] **1.4** Sözleşme ürün kapsamı (`product_scope`: `list[str]` veya `["all"]`) ve indirim eşleştirme kontrolü
- [x] **1.5** Paralel `contract_agent` aramasında repo'dan `supplier_id` listesi alıp her tedarikçiyi ayrı arama (`0, 3, 10, 30` ekstra sözleşme testi geçti)
- [x] **1.6** Karışık para birimi engeli (`USD` teklifi `TRY` ile kıyaslanmaz, `filtered_out` olarak görünür gerekçeyle elenir)
- [x] **1.7** LLM güvenlik koruması (`supplier_id`, `contract_id`, `clause_number` kaynak parçadan alınır + `payment_terms_days` madde metninden doğrulanır)
- **Ek Düzeltmeler:**
  - Bellek-içi (`:memory:`) SQLite paralel thread çakışması için `SQLiteRepository` içine `threading.RLock()` eklendi.
  - `decide_workflow_endpoint` içinde Cross-Tenant kontrolü (`403`) bayat onay kontrolünden (`409`) önceye alındı.
- **Bağımsız İnceleme Düzeltmeleri (Gap 1–5):**
  - [x] **Gap 1:** `AppRuntime._in_flight_starts` ile graf öncesi `(tenant_id, product_id)` atomik rezervasyonu (`finally` ile serbest bırakma) + `create_purchase_order` içinde `BEGIN IMMEDIATE` manuel yazma transaction'ı (`busy_timeout=5000`). Dosya tabanlı SQLite ve gerçek thread'lerle 5'er kez doğrulandı.
  - [x] **Gap 2:** `decide_workflow_endpoint` içinde yalnızca `status == "awaiting_approval"` talepler kabul ediliyor (aksi halde `409`). Bayat onay iptalinde graf thread'i de `update_state(..., as_node="reject_order")` ile kapatılıyor.
  - [x] **Gap 3:** Bayat onay kontrolüne `lead_time_days`, `currency`, `moq` ve deterministik sözleşme indirimi (`discount_rate`) yeniden doğrulaması eklendi.
  - [x] **Gap 4:** Miktar kontrolü gevşetildi: `required_qty_now >= rec_qty` ise (ör. 1 adet tüketim: `183 >= 182`) orijinal onaylanan miktarla (`182`) onay verilir; yalnızca `required_qty_now < rec_qty` olduğunda `409` ile iptal edilir.
  - [x] **Gap 5:** `.gitignore` içine `data/*.backup*` eklendi; yerel yedek dosyası korundu.
- **Son Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **84 passed in 21.35s** (62 mevcut + 13 Phase 1 + 9 review-gap testi).

## Phase 2 — Kullanıcılar, Güvenlik ve Kalıcılık
### Part A: 2.1, 2.2, 2.3, 2.5 (TAMAMLANDI — ONAY BEKLİYOR, COMMIT EDİLMEDİ)
- **Hazırlık:** `data/procurement.db.backup_phase2a_20261227` yedeği alındı; `langgraph-checkpoint-sqlite==3.2.0` `.venv`'e kuruldu ve `pyproject.toml`'a eklendi.
- [x] **2.1 Kullanıcı hesapları:** `tenants` ve `users` tabloları (idempotent migration, mevcut ürün/stok/sipariş korunur). E-posta benzersiz (`COLLATE NOCASE`), `trim + lowercase`, format doğrulama. `user_id` bazlı onay/SoD. CLI aracı: `src/security/auth_cli.py` (`getpass` ile şifre, varsayılan yok, min 10 karakter). Admin-only kullanıcı uçları (`GET/POST /api/users`, `PATCH /api/users/{user_id}`, `POST /api/users/{user_id}/reset-password`, `POST /api/auth/change-password`). Geçici şifre kilidi (`403`), son aktif admin koruması (`409`), kullanıcı silme yok.
- [x] **2.2 Demo hesaplar:** `ensure_demo_users` yalnızca `DEMO_MODE=true` iken `@example.com` rezerve demo hesaplarını oluşturur (10 karakter kuralından muaf). `DEMO_MODE=false` olduğunda giriş ve mevcut demo oturumları `401` ile reddedilir.
- [x] **2.3 Oturumlar:** `auth_sessions` tablosu SQLite'ta yalnızca **SHA-256 token hash'i** saklar (1 saat TTL). Pasife alma, rol değişimi ve şifre sıfırlama oturumları anında siler. `email + IP` (5) ve `IP` (20) rate limit; tek tip hata mesajı + `DUMMY_PASSWORD_HASH` zamanlama koruması.
- [x] **2.5 Yetkiler:** `/api/health` yanıtından `tenants` kaldırıldı. `/api/eval/run` ve `/api/traces/{thread_id}` yalnızca `admin` (`403` diğer rollerde); admin dışı dashboard yanıtlarından `spans`/`trace_summary` çıkarıldı. Başlatan `user_id` kendi siparişini onaylayamaz ve mal kabul yapamaz (`403`, tek-admin `DEMO_MODE` istisnası).
- [x] **Kural C:** Sabit `TENANT_CATALOG` kaldırıldı; tüm uç noktalar SQLite `tenants` tablosunu kullanıyor.
- [x] **Kural D:** `src/eval/evaluator.py` kendi bellek-içi DB'sinde geçici kullanıcılar oluşturuyor.
- **Bağımsız İnceleme Düzeltmeleri (Gap 1–6):**
  - [x] **Gap 1 (UI + Gerçek Tarayıcı Doğrulaması):** Admin-only **"Kullanıcılar"** sayfası (`/users`: listeleme, ekleme, rol değiştirme, pasife/aktife alma, şifre sıfırlama, tek seferlik geçici şifre kutusu + `"e-posta gönderilmez"` notu), kapatılamayan zorunlu **"Şifre Değiştirme Zorunlu"** ekranı (`#forcePasswordOverlay`), admin dışı rollerden `Kullanıcılar` ve `Güvenlik & Eval` menü öğelerinin gizlenmesi, çıkışta tablo DOM temizliği ve `/` yönlendirmesi (`replaceState`). Geçici DB ve `http://127.0.0.1:8091` üzerinde gerçek tarayıcıda **tüm akışlar PASS** doğrulandı; geçici sunucu kapatıldı.
  - [x] **Gap 2 (Demo/Gerçek izolasyonu):** Demo admin yalnızca demo kullanıcı (`is_demo=True`) oluşturabilir; gerçek kullanıcıları listeleyemez, değiştiremez veya sıfırlayamaz (`403`).
  - [x] **Gap 3 (`impersonate` kısıtı):** `impersonate` yalnızca `is_demo=True` demo hesaplara izin verir; gerçek admin `DEMO_MODE=true` olsa bile başka şirkete geçemez (`403`).
  - [x] **Gap 4 (Aynı şifre yasağı):** `change-password`, mevcut/geçici şifreyle aynı yeni şifreyi `400` ile reddeder.
  - [x] **Gap 5 (Oturum iptali & rate limit):** Şifre değişince mevcut oturum hariç diğer tüm oturumlar kapatılır (`delete_user_sessions(..., keep_raw_token=...)`). Yanlış `current_password` denemeleri `429` ile sınırlandırılır.
  - [x] **Gap 6 (`LAST_ADMIN` ayrımı):** Son aktif admin kuralı gerçek (`is_demo=0`) ve demo (`is_demo=1`) adminleri ayrı sayar.
- **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **96 passed in 77.76s (0:01:17)** (91 önceki + 5 yeni Part A review-gap testi).

### Part B: 2.4, 2.6, 2.7 (BAŞLANMADI — Part A onayı bekleniyor)
- [ ] **2.4** Kalıcı `SqliteSaver` checkpointer + workflow/approval/audit SQLite tabloları + F/G/H kuralları
- [ ] **2.6** Sözleşme başlangıç/bitiş tarihleri & ChromaDB silme temizliği
- [ ] **2.7** `logistics_agent` dürüst mesajı

## Açık Fazlar
- [ ] Phase 3 — Sade yönetici arayüzü
- [ ] Phase 4 — Gerçekçi demo verisi (AdventureWorks)
- [ ] Phase 5 — Dürüst AI değerlendirmesi

## Nasıl Devam Edilir?
1. Yeni sohbet açıldığında önce bu dosyayı (`PROGRESS.md`) oku.
2. `git branch --show-current` ile `hardening` dalında olunduğunu doğrula.
3. Yukarıdaki sıradaki işaretlenmemiş maddeden TDD (fail test -> fix -> pass test) ile devam et.
