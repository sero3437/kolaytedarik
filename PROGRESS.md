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

## Phase 1 — Yanlış Sipariş Bugları (ONAYLANDI & COMMIT EDİLDİ — `0d30c45`)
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
### Part A: 2.1, 2.2, 2.3, 2.5 (ONAYLANDI & COMMIT EDİLDİ — `749fa49`)
- **Hazırlık:** `data/procurement.db.backup_phase2a_20261227` yedeği alındı; `langgraph-checkpoint-sqlite==3.2.0` `.venv`'e kuruldu ve `pyproject.toml`'a eklendi.
- [x] **2.1–2.3, 2.5 + Gap 1–6:** E-posta girişi, `tenants`/`users`/`auth_sessions` tabloları, CLI, `/users` ve zorunlu şifre değiştirme UI, demo/gerçek izolasyonu, `impersonate` kısıtı, `LAST_ADMIN` ayrımı, tarayıcı doğrulaması.
- **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **96 passed in 77.76s (0:01:17)**.

### Part B: 2.4, 2.6, 2.7 (ONAYLANDI & COMMIT EDİLDİ — `e6bcf11`)
- **Yedek:** `data/procurement.db.backup_phase2b_20261227` yedeği alındı.
- [x] **2.4 Kalıcılık & SqliteSaver:** `MemorySaver` yerine `SqliteSaver` (`<db_stem>_checkpoints.db`). `workflow_sessions` tablosu ve `(tenant_id, product_id)` üzerinde `WHERE status IN ('starting', 'awaiting_approval')` **DB partial unique index** eklendi; çökme sonrası kalan `starting` kayıtları startup'ta ve rezervasyon öncesinde otomatik `failed` yapılır. `audit_events` tablosu eklendi.
- [x] **Restart & Sipariş Aktörleri (`user_id`):** `purchase_orders` tablosuna `initiated_by_user_id` ve `approved_by_user_id` sütunları eklendi (`LogisticsOrder` + `logistics_agent` + `logistics_tools`). Mal kabul SoD kontrolü artık bellek içi `sessions` yerine doğrudan DB'deki `initiated_by_user_id` alanını okuyor. Restart testinde bekleyen onay, çift sipariş, bayat onay, iptal edilmiş talep ve mal kabul SoD doğrulandı.
- [x] **Migration (`tenants` backfill):** `init_schema()` mevcut `products`/`suppliers`/`supplier_quotes`/`purchase_orders`/`stock_movements`/`users` tablolarındaki her `tenant_id` için eksik `tenants` satırını `INSERT OR IGNORE` ile tamamlıyor.
- [x] **2.6 Sözleşme Tarihleri & ChromaDB Temizliği:** `start_date`/`end_date` eklendi (`data/contracts/*.md` dahil); `status != "draft"` iken geçmiş `end_date` otomatik `expired` türetilir. `ChromaHybridContractStore.remove_missing_contracts` ve `delete_contract_chunks` eklendi; `ingest_contracts` diskten silinen sözleşmeleri ChromaDB'den kaldırıyor.
- [x] **2.7 `logistics_agent` Dürüst Mesaj:** `"Sipariş oluşturuldu, tedarikçiye henüz iletilmedi."` olarak güncellendi.
- [x] **Part A Reload Bug Fix:** [app.js](src/web/app.js) ilk açılışında `applyAuthSession` artık `navigateTo(state.route, false)` öncesinde çalışıyor; admin `/users` veya `/eval` yenileyince `/` sayfasına yönlendirilmiyor.
- **Bağımsız İnceleme Düzeltmeleri (Part B Gap 1–3):**
  - [x] **Gap 1:** [store.py](src/rag/store.py) `hybrid_search` artık `active_only=True` iken `start_date`/`end_date` değerlerini **sorgu anında** kontrol ediyor; sunucu çalışırken günü dolan sözleşmeler hem RAG aramasından hem de stale-approval kontrolünden eleniyor.
  - [x] **Gap 2:** [app.py](src/api/app.py) `reset_demo()` artık checkpoint dosyasını kapatıp silmiyor (`WinError 32` önlendi); açık bağlantı üzerinden yalnızca `checkpoints` / `writes` / `checkpoint_writes` tablolarını temizliyor.
  - [x] **Gap 3:** [repository.py](src/db/repository.py) (`get_purchase_order_by_thread`) ve [app.py](src/api/app.py): Sipariş DB'ye yazılmış ama `workflow_sessions` güncellenmeden hata olmuşsa, retry talebi `cancelled` yapmıyor; mevcut PO ve doğru `approved_by_user_id` ile `completed` olarak kurtarıp `workflow_recovered_completed` denetim kaydı ekliyor.
- **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **105 passed in 85.65s (0:01:25)** (102 önceki + 3 yeni Part B gap testi).

## Açık Fazlar
### Phase 3 — Sade Yönetici Arayüzü
- [x] **Parça 3A** *(ONAYLANDI & COMMIT EDİLDİ — `bf60de7`)*:
  - En üstte **"Onayınızı bekleyen siparişler"** kartı (6 gerçek bilgi: *Ne alınıyor, Neden alınıyor, Kimden alınıyor, Toplam tutar `23.587,20 TL`, Tasarruf `2.184,00 TL`, Reddedilirse ne olur*; eksik değer `"Bilinmiyor"`).
  - Trade-off karşılaştırması (*Ucuz Seçenek* / *Hızlı Seçenek*).
  - `1440x900` ekranda kaydırma yapmadan görünür **Onayla / Reddet** butonları (ölçülen `bottom: 491.45px <= 900px`).
  - Onay/red penceresi (`#confirmDecisionModal`), **sunucuda zorunlu red gerekçesi (`400`)**, gönderim sırasında `disabled` butonlar, kart içi sonuç mesajı (`#decisionFeedback`), açık boş durum mesajı.
  - `operator` ve `viewer` için Onayla/Reddet gizli; operatör kendi taleplerini **"Başlattığım Talepler"** bölümünde (`is_mine`) görür.
  - Sade Türkçe sunucu/UI mesajları (`procurement_agent.py`, `api/app.py`, `index.html`, `app.js`); eski `test_step6`/`test_step7` assertion'ları bozulmadan UI'da `humanizeErrorMessage` katmanı eklendi.
  - Admin'e özel varsayılanı kapalı **`Teknik Detaylar (Yalnızca Yönetici)`** bölümü.
  - Kopya DB (`ui_verify_phase3a.db`) ve `http://127.0.0.1:8092` üzerinde `1440x900` gerçek tarayıcıda **13/13 adım PASS** doğrulandı; yakalanan `"PRD-001 için ajanlar çalıştı..."` mesajı ve `<title>` sadeleştirildi; geçici sunucu kapatıldı.
  - **Bağımsız Tarayıcı İncelemesi Düzeltmeleri (Gap 1–4):**
    - [x] **Gap 1:** [procurement_agent.py](src/agents/procurement_agent.py), [app.py](src/api/app.py), [app.js](src/web/app.js): Teklifsiz / süresi dolmuş / bütçe dışı ürünler artık gerçek sade Türkçe `failure_reason` ile `error` bannerı gösteriyor; operatör ve onay yetkilisinin talep listesinde kalıcı olarak görünüyor.
    - [x] **Gap 2:** `-50 Stok Düş` butonu `DEMO_MODE=false` iken gizlendi ve `POST /api/tenants/{tenant_id}/products/{product_id}/consume` sunucuda `403` ile engellendi (`422` Pydantic girdi doğrulaması korundu).
    - [x] **Gap 3:** Dashboard ürün satırları `has_pending_request` ve `open_order_quantity` döndürüyor; UI `"Teklif İste"` yerine **`Onay bekliyor`** veya **`Sipariş yolda`** gösteriyor.
    - [x] **Gap 4:** `#pendingApprovalsPanel` altına `18px` boşluk eklendi.
    - Kopya DB (`ui_verify_p3a_gaps.db`) ve `http://127.0.0.1:8093` üzerinde gerçek tarayıcıda **7/7 PASS** doğrulandı; geçici sunucu kapatıldı.
  - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **112 passed in 56.62s** (109 önceki + 3 yeni Parça 3A gap testi).
- [x] **Parça 3B** *(ONAYLANDI & COMMIT EDİLDİ — `56468d1`)*:
  - [app.py](src/api/app.py): `ApprovalDecisionRequest` modeline `selected_supplier_id`, `override_reason`, `expected_grand_total` eklendi.
  - Alternatif tedarikçi seçiminde gerekçe sunucuda zorunlu (`400`); yalnızca uygun adaylar (`selected`/`alternative`) seçilebiliyor; teklif geçerliliği, para birimi (`TRY`), MOQ, sözleşme indirimi, bütçe, ihtiyaç miktarı ve ekrandaki toplam tutar (`expected_grand_total`, uyuşmazlıkta `409` — sipariş oluşturulmaz, talep açık kalır) yeniden doğrulanıyor.
  - Seçilen tedarikçi LangGraph state (`graph.update_state`), `purchase_orders` ve `audit_events` (`supplier_changed`) kayıtlarına işleniyor; ilk öneri `original_recommendation` ve karar geçmişinde korunuyor.
  - `start_workflow_endpoint` içinde başarısız talepler için `workflow_failed` denetim kaydı ekleniyor.
  - `GET /api/tenants/{tenant_id}/history`: yalnızca `approver` ve `admin` kendi şirketinin karar geçmişini görebiliyor (`operator`/`viewer`/başka şirket `403`); sade Türkçe işlem etiketleri dönüyor, çıplak `usr_...` / `thread_id` sızmıyor; kullanıcı yönetimi kayıtları yalnızca `admin`'e açık.
  - [index.html](src/web/index.html), [styles.css](src/web/styles.css), [app.js](src/web/app.js) (`styles.css?v=4`, `app.js?v=8`): Bekleyen onay kartına alternatif tedarikçi seçici eklendi; tedarikçi değişince fiyat, teslim süresi, tasarruf, trade-off vurgusu ve `#confirmDecisionModal` onay penceresi anlık güncelleniyor; farklı tedarikçi seçildiğinde gerekçe zorunlu.
  - `/history` (**Karar Geçmişi**) sayfası eklendi; menü öğesi ve rota yalnızca `approver`/`admin` için açık; filtreleme, ilk öneri → seçilen tedarikçi gösterimi ve tüm kullanıcı metinlerinde `escapeHtml` XSS koruması aktif.
  - Test dosyası: [test_phase3b_supplier_override_and_history.py](tests/test_phase3b_supplier_override_and_history.py) (önce 3/3 fail, uygulama sonrası 3/3 pass).
  - **Gerçek tarayıcı doğrulaması (`http://127.0.0.1:8094`, `1440x900`, `DEMO_MODE=false`, kopya DB `ui_verify_phase3b.db`):** Operatör teklifsiz ürün kırmızı hata + `/history` yönlendirme, onay yetkilisi alternatif tedarikçi seçimi (`Anadolu Çip Tedarik A.Ş. 23.846,40 TL / 5 gün` → `Hızlı Elektronik Ltd. 29.808,00 TL / 2 gün`), boş gerekçe engeli, `<img src=x onerror=alert(1)>` XSS testi (0 alert, 0 `<img>`), `/history` kayıtları ve filtreleme, izleyici kısıtı; geçici sunucu kapatıldı.
  - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` arka arkaya 2 çalıştırma:
    - Çalıştırma 1: **138 passed in 221.70s (0:03:41)**
    - Çalıştırma 2: **138 passed in 223.95s (0:03:43)**
  - **Son İnceleme Düzeltmeleri (3. checkpoint durumu + 2 süreçli yarış):**
    - [workflow.py](src/graph/workflow.py): `resume_procurement_approval` artık `snapshot.next` değer listesine (`"logistics"` vb.) bağlı kalmıyor; `allow_logistics_retry=True` (oturum `awaiting_approval` ve DB'de PO yok) ve `logistics_order is None` iken `snapshot.next == ()` + `current_step == "human_approved"` dahil her checkpoint durumunun üzerine yeni kararı `as_node="human_approval"` ile yazarak uyguluyor.
    - [repository.py](src/db/repository.py): Tek `BEGIN IMMEDIATE` transaction'ıyla `create_purchase_order` siparişi yalnızca `workflow_sessions.status == 'awaiting_approval'` iken yazıyor; `reject_workflow_session` yalnızca PO yokken ve `status == 'awaiting_approval'` iken reddediyor; `set_pending_override_if_awaiting` ve `clear_pending_override_if_awaiting` reddedilmiş/iptal edilmiş oturumları asla `awaiting_approval` durumuna döndürmüyor.
    - [app.py](src/api/app.py): Reddetme isteğinde PO varsa hemen `409` döner (geçmiş yazılmaz); aksi halde önce `reject_workflow_session` kazanır, kaybeden süreç `409` alır ve hiçbir denetim kaydı yazmaz. Çökme sonrası kalıcı kilit oluşturacak hiçbir ek kilit eklenmedi.
    - Test dosyası: [test_phase3b_crash_recovery.py](tests/test_phase3b_crash_recovery.py) — 3 checkpoint durumu (`human_approval`, `logistics`, `next==() + human_approved`) × 3 karar (`approve`, `override`, `reject`), 10 tekrarlı gerçek `os._exit(99)` testi ve 2 süreçli `approve vs reject` yarış testleri (`reject_wins`, `approve_wins`). Düzeltme öncesi 5/5 fail, düzeltme sonrası 18/18 pass.
  - **Regresyon Düzeltmesi (`after_approval_before_po` 409 kilidi):**
    - [workflow.py](src/graph/workflow.py): `resume_procurement_approval` içine `allow_logistics_retry: bool = False` eklendi. `human_approval` adımı checkpoint edilip `create_purchase_order` yazılmadan süreç ölürse (`snapshot.next == ('logistics',)` ve DB'de PO yoksa), yeni karar (`approved` veya `rejected`) `as_node="human_approval"` ile üzerine yazılarak uygulanır: onay yeni tedarikçi/tutar/onaylayanla tek sipariş oluşturur; red sipariş açmadan talebi kapatır ve yeni talep başlatılabilir.
    - [app.py](src/api/app.py): DB'de PO olmadığı doğrulandıktan sonra `allow_logistics_retry=True` ile çağrılıyor; kesilen önceki override'dan kalan `pending_override` normal onay veya red sırasında temizleniyor.
    - Test dosyası: [test_phase3b_crash_recovery.py](tests/test_phase3b_crash_recovery.py) — ayrı alt süreçlerde `os._exit(99)` ile 4 kesinti noktası (`before_resume`, `after_approval_before_po` ×3, `after_po_written`, `before_session_saved`). Düzeltme öncesi 3/3 `409` fail, düzeltme sonrası 6/6 pass.
  - **Bağımsız İnceleme Düzeltmeleri (Part 3B Gap 1–5):**
    - [x] **Gap 1 (Kritik — yanlış tedarikçi riski):** `graph.update_state` öncesi kirlenme kaldırıldı; hem override hem normal onayda onaylanan `PurchaseRecommendation`, `approved_supplier_id` ve `approved_grand_total` doğrudan `Command(resume=...)` içine konup [workflow.py](src/graph/workflow.py) (`human_approval_node`) içinde atomik uygulanıyor. [logistics_agent.py](src/agents/logistics_agent.py) sipariş yazmadan hemen önce tedarikçi ve toplam tutarı doğruluyor; fark varsa `logistics_blocked` ile sipariş oluşturmuyor.
    - [x] **Gap 2 (Override sonrası çökme kurtarması):** [app.py](src/api/app.py) `resume_procurement_approval` öncesi `pending_override` bilgisini `awaiting_approval` kaydında tutuyor (PO açılmadan hata olursa temizliyor). Kurtarma bloğu LangGraph checkpoint + DB PO + `pending_override` üzerinden gerçek tedarikçiyi, toplam tutarı, gerçek onaylayanı (`approved_by_user_id`), gerekçeyi ve tekrar yazmadan `supplier_changed` denetim olayını geri getiriyor.
    - [x] **Gap 3 (Saat dilimi):** DB'de UTC korundu; [app.js](src/web/app.js) (`formatDateTimeTR` / `formatDateTR`, `app.js?v=9`) ve [app.py](src/api/app.py) (`_format_istanbul_datetime_tr` / `_format_date_tr`, PO belgesi dahil) tüm tarihleri `Europe/Istanbul` saatinde **`DD.MM.YYYY HH:MM`** biçiminde gösteriyor (`27.12.2026 17:00`, `28.12.2026 01:30`).
    - [x] **Gap 4 (Değişen alternatif teklif):** [app.py](src/api/app.py) içinde `_cancel_stale_workflow` yardımcı fonksiyonu ile alternatif tedarikçinin teklifi kayıp, süresi dolmuş, TL dışı, MOQ altı, bütçe dışı veya fiyat/teslim/indirim değişmiş olduğunda eski talep `cancelled` olarak kapatılıp `409` dönüyor; kullanıcı hemen yeni karşılaştırma başlatabiliyor. *(Yalnızca ekrandaki `expected_grand_total` uyuşmadığında ve DB güncel olduğunda talep açık kalır.)*
    - [x] **Gap 5 (`.gitignore`):** `data/*.db-shm` ve `data/*.db-wal` eklendi.
- [x] **Parça 3C** *(ONAYLANDI & COMMIT EDİLDİ — `feat(phase3c): phone layout, accessibility and recovery`)*:
  - **Otomatik kurtarma (3B kalan iş):** [repository.py](src/db/repository.py) (`list_awaiting_workflows_with_existing_po`, `complete_workflow_session_and_audit`) ve [app.py](src/api/app.py) (`AppRuntime.recover_completed_workflow` / `recover_all_completed_workflows`): PO'su zaten oluşmuş ama `starting`/`awaiting_approval` kalmış oturumlar hem sunucu açılışında hem `GET /api/tenants/{tenant_id}/dashboard` yüklenirken tek `BEGIN IMMEDIATE` transaction'ıyla idempotent şekilde `completed` yapılır (çift `supplier_changed` veya çift `workflow_approved`/`workflow_recovered_completed` yazılmaz).
  - **Self-deadlock düzeltmesi:** Tam test paketinde yakalanan `test_2b_gap3` kilitlenmesi nedeniyle `AppRuntime._decision_locks` `threading.Lock` yerine `threading.RLock` yapıldı.
  - **Telefon (`375px`), erişilebilirlik ve tema:** [index.html](src/web/index.html), [styles.css](src/web/styles.css) (`?v=7`), [app.js](src/web/app.js) (`?v=11`):
    - `<= 768px` ekranlarda katlanabilir mobil menü (`Menü ☰`, varsayılan kapalı) — onay yetkilisi girişte doğrudan bekleyen onay kartını görür (`top=136.85px`).
    - Tüm sayfalarda yatay sayfa taşması yok; `375px` ekranlarda **Karar Geçmişi** (`/history`) yana kaydırmadan tüm gerekçeyi gösteren kart düzenine geçer (`data-label`).
    - Tüm mobil dokunma hedefleri en az `44px`; onay penceresi `100dvh` kullanır ve alt buton çubuğu (`.modal-footer`) klavye açıkken (`375x480`) ulaşılabilir kalır.
    - `:focus-visible` klavye odağı, `.contract-card` `Enter`/`Space`, `Escape` kapama, açık tema kontrastı ve `input[type="email"]`/`password` ortak stili.
    - **Güvenlik & Sade Giriş:** Her başarılı girişte, çıkışta ve `401` oturum düşümünde `clearSensitiveFormFields()` ile login, zorunlu şifre ve geçici şifre alanları temizlenir; tüm giriş alanlarında doğru `autocomplete` nitelikleri (`username`, `current-password`, `new-password`, `off`) vardır. `DEMO_MODE=false` iken giriş ekranı tek sütunlu (`.login-card.single-col`) ve sade Türkçedir (`RBAC`, `jüri sunumu`, demo mail placeholder yalnızca `DEMO_MODE=true` iken gösterilir). `.sidebar .brand-tag` daraltıldı (mobilde `#loginSubtitle` görünür).
  - **Güncellenen testler (davranış değişikliği / atomik metod kancası):**
    - `tests/test_phase3b_crash_recovery.py::test_crash_after_override_po_written_recovers_real_decision` (açılışta otomatik `completed`, tekrar karar `409`, `before_session_saved` kancası `complete_workflow_session_and_audit`).
    - `tests/test_phase3b_crash_recovery.py::test_two_process_race_approve_vs_reject_approve_wins` (`complete_workflow_session_and_audit` kancası + tam `1` tamamlama olayı kontrolü).
    - `tests/test_phase3b_supplier_override_and_history.py::test_3b_gap2_crash_after_override_order_recovers_real_supplier_total_approver_and_reason` (`complete_workflow_session_and_audit` kancası).
  - **Yeni test dosyası:** [test_phase3c_auto_recovery.py](tests/test_phase3c_auto_recovery.py) (5/5 pass).
  - **Gerçek tarayıcı doğrulaması (`http://127.0.0.1:8095`, `DEMO_MODE=false`):** `375x812`, `375x480` ve `1440x900` ekranlarda 4 rol + zorunlu şifre ekranı, açık/koyu tema, odak halkası, çıkış sonrası boşalan şifre/e-posta alanları, sade tek sütunlu giriş ve `375px` history kartları doğrulandı (`0` konsol/HTTP hatası); geçici sunucu kapatıldı.
  - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **143 passed in 258.80s (0:04:18)**.
- [x] **Parça 4A** *(ONAYLANDI & COMMIT EDİLDİ — `feat(phase4a): AdventureWorks importer and data source document`)*:
  - **Onay Koşulları:** `USD_TO_TRY_RATE = 51.5492` (`TCMB 25.12.2026` satış kuru) kullanıcı tarafından onaylandı. [seed.py](src/db/seed.py) `refresh_demo_quote_dates` içine `tenant_anadolu` eklendi (gerçek şirketlere dokunmaz). [import_adventureworks.py](src/db/import_adventureworks.py) sipariş/talep varken normal importu durdurur; `--reset-demo` yedek alıp yalnızca `tenant_anadolu` verilerini sıfırlar (kullanıcılar korunur).
  - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **148 passed in 226.19s (0:03:46)** (`0` hata).
- [x] **Parça 4B** *(ONAYLANDI & COMMIT EDİLDİ — `feat(phase4b): Turkish contracts and jury demo scenario`)*:
  - **12 kurgusal Türkçe sözleşme (`data/contracts/anadolu/`):** Temel 11 maddelik test seti (`data/contracts/*.md` — `test_step3_rag.py`) hiç bozulmasın diye alt klasörde tutuldu; `src/rag/ingest.py` (`extra_contracts_dirs`) ve `src/api/app.py` (`AppRuntime.get_contract_dirs()`) `tenant_anadolu` yüklüyken otomatik indeksliyor (toplam `42` parça = `11` temel + `31` Anadolu).
    - Kademeli eşik (`100+` uygulanır / `250+`–`300+` uygulanmaz): `AB-PRD-001` (`%8` / `%15`), `AB-PRD-002` (`%6` / `%12`), `AB-PRD-006` (`%4` / `%11`), `AB-SUP-1514` (`250+` `%10` yok), `AB-SUP-1578` (`250+` `%9` yok).
    - Süresi dolmuş 3 kampanya: `CNT-ANADOLU-1602-2024` (`%25`), `CNT-ANADOLU-1654-2024` (`%18`), `CNT-ANADOLU-1692-2025` (`%30`).
    - Ürüne özel kapsam: `CNT-ANADOLU-1696-2026` (`AB-PRD-005` `%7` — aynı tedarikçinin `AB-PRD-011` ürününe sızmıyor).
    - İndirimsiz ödeme koşulu sözleşmeleri: `CNT-ANADOLU-1604-2026` (`45 gün`), `CNT-ANADOLU-1646-2026` (`60 gün`).
  - **İndirim sonrası ucuz-yavaş / pahalı-hızlı:** 6 kritik demo ürününün tamamında (`AB-PRD-001..006`) korundu (`>= 3` şartı sağlandı).
  - **Dürüst bütçe aşımı engeli:** [import_adventureworks.py](src/db/import_adventureworks.py) içinde `AB-PRD-036` (`Kadro Boyası — Siyah` / `PA-187B`) için `unit_budget_limit = round(min_try * 0.85, 2)` (`2.097,51 TL`) demo varsayımı olarak ayarlandı; [README_DATA_SOURCE.md](data/adventureworks/README_DATA_SOURCE.md) yeniden üretildi.
  - **Demo hesapları & dinamik şirket seçici:** [seed.py](src/db/seed.py) `ensure_demo_users` içine 4 `anadolu.*@example.com` hesabı yalnızca `tenant_anadolu` varken ve `DEMO_MODE=true` iken eklendi; `/api/auth/accounts` `tenant_anadolu`'yu ilk sırada ve `tenant_name` ile döndürüyor, giriş kartlarında şirket adı ve Türkçe rol adı gösteriliyor.
  - **Onay öncesi 5 düzeltme:**
    1. `/contracts` örnek aramaları aktif şirkete göre dinamik (`AB-PRD-001` vb., `MCU-32` yalnızca Alpha/Beta).
    2. `/orders` ve PO PDF çıktısında ürün/tedarikçi adı + küçük kod + `219.779,04 TL` biçimi (`repository.list_supplier_names`, `_format_money_tr`).
    3. Demo giriş ekranında Anadolu Bisiklet ilk sırada, şirket adı ve Türkçe rol adı.
    4. `/contracts` ve `/orders` başlık/etiketleri normal rollerde sade Türkçe; teknik terimler (`RAG`, `BM25`, `RRF`, `Logistics Agent`, `HITL`) yalnızca `admin`'de.
    5. `styles.css`: `.app-shell.mobile-menu-open .sidebar { position: static; }` ile `375x812` ekranda **4 rolün tamamında** açık `Menü ☰` altında `Çıkış Yap` örtüşmesi çözüldü.
  - **Jüri sunum senaryosu:** [DEMO_SENARYOSU.md](DEMO_SENARYOSU.md) oluşturuldu ve gerçek ekran çıktılarıyla eşlendi (`%25` çıplak aramada `0`, `2024 Tuzağı` ve `Medikal %35` aramalarında sıfır eski/cross-tenant sızıntısı dürüstçe açıklandı).
  - **Yeni test dosyası:** [test_phase4b_contracts_and_demo.py](tests/test_phase4b_contracts_and_demo.py) (**5/5 pass**).
  - **Gerçek tarayıcı doğrulaması (`http://127.0.0.1:8097`, `DEMO_MODE=true`, `ui_verify_phase4b_v2.db`, `1440x900` & `375x812`):** `0` konsol/HTTP hatası; `anadolu_bogazici_disli_2026.md` (`948` bayt) indirme, `PO-18CBD15A` PDF önizleme (`Anadolu Aktarma Sistemleri A.Ş.`, `219.779,04 TL`), sade/admin ayrımı ve 4 rolün tamamında `375x812` `Çıkış Yap` tıklaması doğrulandı.
  - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **153 passed in 228.20s (0:03:48)** (`0` hata).
- [ ] **Phase 5 — Dürüst AI değerlendirmesi**
  - [x] **Parça 5A** *(ONAYLANDI & COMMIT EDİLDİ — `feat(phase5a): provider setting and honest offline evaluation`)*:
    - **Sabit soru seti (ilk çalıştırmadan önce ayrı commit edildi — `a97f15f`):** `data/eval/fixed_eval_questions.json` (`24` erişim, `16` çıkarım, `10` cevap yok = `50` soru) + `data/eval/extra_contracts/` (`3` eval-only dosya, `10` farklı ifade edilmiş madde). Sonuçlar görüldükten sonra hiçbir soru, eşik veya kavram grubu değiştirilmedi. **CUAD indirilmedi.**
    - **Resmi model güncellemesi:** `gemini-2.5-flash` 1 Aralık 2026'da kapatılıp otomatik `gemini-3.5-flash-lite` modeline yönlendirildiğinden [settings.py](src/config/settings.py) ve [.env.example](.env.example) **`gemini-3.5-flash-lite`** olarak güncellendi (`models/gemini-embedding-001` aktif & kararlı). [contract_agent.py](src/agents/contract_agent.py) `include_raw=True` ile gerçekte yanıt veren model adını (`response_metadata['model_name']`) denetim günlüğüne yazıyor.
    - **Sağlayıcı ayarı, çalışma anı fallback, zaman aşımı ve canlı guardrail:**
      - [store.py](src/rag/store.py): `collection_name_for_provider` + `FallbackContractStore` — `embed_query` anlık koptuğunda o istek için yerel indekse düşer, Gemini düzelince otomatik geri döner; programlama hatalarını (`TypeError` vb.) gizlemez.
      - [llm_factory.py](src/config/llm_factory.py) & [embeddings.py](src/rag/embeddings.py): `timeout=12.0, max_retries=1` / `request_options={"timeout": 12.0}`, `_sanitize_error_message` (anahtarsız log), `is_recoverable_provider_error`.
      - [app.py](src/api/app.py), [index.html](src/web/index.html), [app.js](src/web/app.js) (`?v=14`): Fallback durumu `#fallbackStatusBanner` ile arayüzde sade Türkçe gösteriliyor.
      - [contract_agent.py](src/agents/contract_agent.py): Canlı mod doğrulayıcıları (`_extract_tr_word_numbers`, `_live_text_supports_discount`, `_live_text_supports_payment_days`) yazı ile yazılan Türkçe sayıları da destekliyor; metinle uyuşmayan oran/eşik/vade uygulanmıyor ve uyarı ekleniyor.
      - [DEMO_SENARYOSU.md](DEMO_SENARYOSU.md): Sunum için `EMBEDDING_PROVIDER=local` eklendi.
      - [EVAL_RAPORU.md](EVAL_RAPORU.md): Çıkarım mevcut (`6/6`) ve yeni eval-only (`2/10`) ayrı gösterildi; `RET-22` ve `RET-23` tartışmalı notu eklendi (soru ve puanlara dokunulmadı).
      - [conftest.py](tests/conftest.py): Tüm pytest testleri `EMBEDDING_PROVIDER=local` ile sabitlendi.
    - **Dürüst çevrimdışı ölçüm (kural tabanlı / çevrimdışı — `local-deterministic-256` | Gemini: `ölçülmedi`):**
      - Erişim (`24`): Rank1=`13`, Top5=`18`, Wrong=`1`, Missed=`5`, **Süresi dolmuş=`0`**, **Çapraz şirket=`0`**.
      - Çıkarım (`16`): Mevcut **`6/6`**, yeni farklı ifadeli **`2/10`** (toplam `8` doğru, `2` yanlış, `6` kaçırılan).
      - Cevap Yok (`10`): Correct=`7`, Wrong=`3`, **Süresi dolmuş=`0`**, **Çapraz şirket=`0`**.
    - **Testler:** [test_phase5a_provider_and_eval.py](tests/test_phase5a_provider_and_eval.py) (`7/7`) + [test_phase5a_review_fixes.py](tests/test_phase5a_review_fixes.py) (`3/3`).
      - `.\.venv\Scripts\pytest.exe -q` → **163 passed in 230.34s (0:03:50)** (`0` hata).
    - **Ek Düzeltmeler (`5740e2a`):** `_live_text_supports_discount` kademe/aralık eşleşmesi (`,(?!\d)` ayrımı + Türkçe yazıyla sayılar + belirsiz eşleşme reddi); `GeminiEmbeddingProvider` doğrudan `google.genai.Client(..., http_options=HttpOptions(timeout=ms, retry_options=attempts=1))`; `FallbackContractStore` `60 sn` cooldown devresi.
  - [x] **Parça 5B** *(ONAYLANDI & COMMIT EDİLDİ — `feat(phase5b): live Gemini evaluation and README`)*:
    - **Canlı Gemini bağlantısı:** `.env` anahtarı doğrulandı (değer hiç yazdırılmadı; `.gitignore` aktif). 2 test çağrısı geçti: **`gemini-3.5-flash-lite`** (`8.53s`) ve **`models/gemini-embedding-001`** (`0.86s`, `3072` boyut).
    - **Sabit `50` soru tek seferlik canlı çalıştırma ([gemini_live_benchmark.py](src/eval/gemini_live_benchmark.py) → `data/eval/gemini_live_raw_results.json`):**
      - Toplam çağrı: **`60`** (`2` bağlantı testi dahil; limit `65`) | Tahmini ücretli maliyet: **`$0.01621`** (limit `$0.05`; ücretsiz kotadaysa `$0`) | Yanıtlayan model: **`gemini-3.5-flash-lite`** (`23/23`) | **Kota/ağ hatası: `0`**.
      - Erişim (`24`; `19/24` soruda havuz `<=5`, yalnızca `RET-04/07/20/22/23` `>5`; rastgele Rank 1: `7,09/24`): Rank1=`17/24` (`%70.8`) vs çevrimdışı `13/24` (`%54.2`), Güvenlik sızıntısı **`0`/`0`** *(çevrimdışından kötü olan: `RET-20`, `2 → 4`)*.
      - Çıkarım (`16`): Ham Gemini `15/16` (mevcut `5/6`, yeni `10/10`, `1` yanlış), Doğrulanmış `15/16` (`0` yanlış, `1` kaçırılan — `EXT-06`), **Doğrulayıcının reddettiği doğru cevap: `0`**.
      - Cevap Yok (`10`): **`0/10`** *(çevrimdışı **`7/10`** — `min_vector_similarity = 0.20` kalibresiz)*, Güvenlik sızıntısı **`0`/`0`**.
    - **Varsayılan sağlayıcı düzeltmesi:** [settings.py](src/config/settings.py), [.env.example](.env.example) ve [test_phase5a_provider_and_eval.py](tests/test_phase5a_provider_and_eval.py): **`EMBEDDING_PROVIDER=local`** varsayılan yapıldı; eşik kalibrasyonu gelecek çalışma olarak belgelendi.
    - **Rapor & README:** [EVAL_RAPORU.md](EVAL_RAPORU.md) ve [README.md](README.md) havuz uyarısı, küçük tek-koşuluk sınırlılık ve Rank 1 ana ölçütüyle güncellendi.
    - **Anahtar taraması (depo + git geçmişi):** Gerçek (sahte test dizesi hariç) API anahtarı kalıbı: **Depoda `NO`, Git geçmişinde `NO`**.
    - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **167 passed in 270.76s (0:04:30)** (`0` hata).
- [ ] **Phase 6 — Şeffaf Teklif Karşılaştırma & Gerçek Teklif Talepleri**
  - [x] **Parça 6A** *(TAMAMLANDI — commit edilmedi, onay bekleniyor)*:
    - [models.py](src/schemas/models.py) ve [state.py](src/schemas/state.py): Geriye dönük uyumlu opsiyonel karşılaştırma alanları (`currency`, `subtotal`, `discount_amount`, `net_total`, `tax_rate`, `tax_amount`, `valid_until`, `contract_citations`, `discount_note`, `stock_arrives_in_time`, `cheaper_than_selected`, `is_cheapest`, `is_fastest`, `is_most_reliable`, `elimination_reasons`, `selection_rule`, `max_lead_time_days`, `unit_budget_limit`, `max_total_budget`, `comparison_snapshot`).
    - [procurement_agent.py](src/agents/procurement_agent.py) ve [workflow.py](src/graph/workflow.py): Gerçek teslim sınırı hatası düzeltildi (`"Teslim süresi 18 gün, sınır 10 gün"`); tüm teklifler (elenenler ve tümünün elendiği `AB-PRD-036` dahil) korunuyor; USD teklif `"En ucuz"` işaretlenmiyor; indirim/indirimsizlik notu (`eşik sağlanmadı`, `yalnızca vade`, `süresi doldu — oran uygulanmaz`) eklendi; `evaluate_live_comparison` tek kaynaktan çalışıyor.
    - [app.py](src/api/app.py): Dashboard açılışında canlı yeniden hesaplama (`verification_status="verified"` / `"Kontrol edildi"` veya `"outdated"`), normal onayda daha iyi teklif çıktıysa `409` + eski talebi kapatma (override çalışmaya devam ediyor), `audit_events.details.comparison_snapshot` (`workflow_approved`, `supplier_changed`, `workflow_rejected`, `workflow_stale_cancelled`, `workflow_failed`).
    - [index.html](src/web/index.html) (`styles.css?v=10`, `app.js?v=16`), [styles.css](src/web/styles.css), [app.js](src/web/app.js): Onay kartında `"Tüm teklifleri karşılaştır"`, `"Hesabı göster"`, metin rozetleri (`En ucuz`, `En hızlı`, `En güvenilir`), elenen ucuz teklif uyarısı, `AB-PRD-036` durdurulan talep tablosu, `/history` içinde tam genişlikli `history-comp-row`, `375x812` yığılmış kart düzeni ve açık/koyu tema uyumu.
    - **Tarayıcı doğrulaması (`ui_verify_phase6a.db`, `1440x900` & `375x812`):** `AB-PRD-036`, `AB-PRD-002` (`PO-15DF57E6`), `PRD-001` (`MCU-32`) tutarları SQLite ile birebir eşleşti; bulunan 3 UI kusuru (çıkış sonrası kalan bildirim, `1440px` `/history` `Tarih` kırpılması, `375px` açık tema `8.2px` taşma) düzeltilip yeniden doğrulandı (`0` konsol hatası, `360px <= 375px`).
    - **Test düzeltmesi:** [test_phase4a_adventureworks.py](tests/test_phase4a_adventureworks.py) ve [test_phase4b_contracts_and_demo.py](tests/test_phase4b_contracts_and_demo.py) canlı `data/procurement.db` kopyalamak yerine `seed_database` ile temiz geçici DB kullanacak şekilde izole edildi (assert'ler değiştirilmedi).
    - **Yeni test:** [test_phase6a_transparent_comparison.py](tests/test_phase6a_transparent_comparison.py) (**9/9 pass**).
    - **Bağımsız inceleme düzeltmeleri (Sorun 1–3 + sade kaynak metni):**
      - [recommendation_verifier.py](src/security/recommendation_verifier.py): `run_procurement_agent` çağırmadan çalışan bağımsız doğrulayıcı (`verify_recommendation_independently`). Fiyat sıralaması, uygunluk, indirim, KDV/bütçe hesabı ayrı yapılır; dashboard ve normal onay bu sonucu kullanır (`override` çalışmaya devam eder).
      - [procurement_agent.py](src/agents/procurement_agent.py): `evaluate_live_comparison` içinde `run_contract_agent`'a artık yalnızca uygun olanlar değil, **teklif veren tüm tedarikçiler** (`all_quotes`) verilir (`AB-PRD-006` / `AB-SUP-1658` `60 gün` → `%4`, `327.732,48 TL`).
      - [app.py](src/api/app.py), [app.js](src/web/app.js), [index.html](src/web/index.html) (`?v=17`): Sözleşme araması hata verirse dashboard `200` kalır, yalnızca ilgili kart `"Şu anda kontrol edilemedi"` (`check_failed`) gösterir ve normal/override onay siparişsiz ve iptalsiz `503` döner. Normal rollerde `.md` ve `CNT-` yerine `"Tedarikçi sözleşmesi, Madde X.Y"` gösterilir; `admin` tam kaynağı görür.
      - **Yeni test:** [test_phase6a_review_fixes.py](tests/test_phase6a_review_fixes.py) (**4/4 pass**; TDD kırmızı fazda 4/4 fail görüldü).
      - **Tarayıcı doğrulaması (`ui_verify_phase6a_fixes.db`, port `8099`):** `AB-PRD-006` (`Çelik Pedal İmalat`, `%4`, `327.732,48 TL`, `"Teslim süresi 60 gün, sınır 10 gün"`), `AB-PRD-002` `approver` sade kaynak ve `admin` tam kaynak doğrulandı (`0` konsol hatası).
    - **Test Sonucu:** `.\.venv\Scripts\pytest.exe -q` → **180 passed in 283.60s (0:04:43)** (`0` hata).
  - [ ] **Parça 6B** *(PLANLANDI — henüz kod yazılmadı; ürün/tedarikçi/fiyat/bütçe ekleme-düzenleme yalnızca `admin`, eski→yeni değer kaydı zorunlu)*.

## Nasıl Devam Edilir?
1. Yeni sohbet açıldığında önce bu dosyayı (`PROGRESS.md`) oku.
2. `git branch --show-current` ile `hardening` dalında olunduğunu doğrula.
3. Yukarıdaki sıradaki işaretlenmemiş maddeden TDD (fail test -> fix -> pass test) ile devam et.
