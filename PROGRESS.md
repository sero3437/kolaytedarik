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

## Açık Fazlar
- [ ] Phase 2 — Kullanıcılar, güvenlik ve kalıcılık
- [ ] Phase 3 — Sade yönetici arayüzü
- [ ] Phase 4 — Gerçekçi demo verisi (AdventureWorks)
- [ ] Phase 5 — Dürüst AI değerlendirmesi

## Nasıl Devam Edilir?
1. Yeni sohbet açıldığında önce bu dosyayı (`PROGRESS.md`) oku.
2. `git branch --show-current` ile `hardening` dalında olunduğunu doğrula.
3. Yukarıdaki sıradaki işaretlenmemiş maddeden TDD (fail test -> fix -> pass test) ile devam et.
