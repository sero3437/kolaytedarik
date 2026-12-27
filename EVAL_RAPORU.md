# EVAL_RAPORU.md — Phase 5A Dürüst Değerlendirme Raporu

> **Dürüstlük Notu:** Bu rapordaki tüm ölçümler **kural tabanlı / çevrimdışı** modda
> (`local-deterministic-256`) üretilmiştir. **"AI accuracy" değildir.**
> **Gemini (`gemini-3.5-flash-lite` + `models/gemini-embedding-001`) sonuçları: `ölçülmedi`.**
> Soru seti ve değerlendirme-amaçlı ek maddeler ilk çalıştırmadan önce **`test(phase5): fixed evaluation questions`**
> commit'i (`a97f15f`) ile sabitlenmiştir; sonuçlar görüldükten sonra hiçbir soru, eşik veya kavram grubu değiştirilmemiştir.

- **Tarih (UTC):** `2026-12-27T20:36:28.678163+00:00`
- **Çalışma Modu:** **kural tabanlı / çevrimdışı** (`local-deterministic-256`)
- **İndekslenen Madde Sayısı (İzole Bellek İçi):** `52` (`11` temel + `31` Anadolu + `10` değerlendirme-amaçlı ek madde)
- **CUAD:** İndirilmedi (kapsam dışı bırakıldı).
- **Canlı API Çağrısı:** Yapılmadı (`0` çağrı).

## 1. Model Güncellemesi, Fiyatlar ve Maliyet Tahmini (Resmi `ai.google.dev` Kontrolü)
- **`gemini-2.5-flash` Durumu:** **1 Aralık 2026** itibarıyla kullanımdan kaldırıldı / AI Studio'dan çıkarıldı; gelen istekler otomatik olarak **`gemini-3.5-flash-lite`** modeline yönlendiriliyor ve yeni modelin tarifesinden ücretlendiriliyor.
- **Seçilen Yeni Kararlı Model:** **`gemini-3.5-flash-lite`** (`src/config/settings.py` ve `.env.example` güncellendi).
  - Ücretli tarife (1M token): **$0,30 giriş / $2,50 çıkış** (düşünme token'ları dahil; Batch API %50 indirimli).
  - Üst seviye alternatif: `gemini-3.8-flash` (31 Aralık 2026'ya kadar tanıtım $0,75 / $3,75; 1 Ocak 2027'den itibaren $1,50 / $7,50).
- **`models/gemini-embedding-001` Durumu:** Metin tabanlı arama için **hâlâ kararlı ve aktif** (2.048 token bağlam, 128–3.072 boyut). Ücretli tarife: **$0,15 / 1M giriş token** (ücretsiz katman mevcut).
- **Canlı Ölçüm (Phase 5B) Tahmini Çağrı ve Maliyet (`50` soru, CUAD hariç):**
  - Embedding: `52` madde (~`2.300` token) + `34` arama sorgusu (~`700` token) = **`~35` çağrı** (`< $0,001`).
  - LLM (`gemini-3.5-flash-lite`, `16` çıkarım maddesi): **`~16` çağrı** (~`10.000` giriş / ~`2.500` çıkış token → **`~$0,009`**).
  - **Toplam Tahmin:** **`~51` API çağrısı**, ücretli katmanda **`~$0,01`** *(~0,52 TL, `51,5492` kur üzerinden; ücretsiz kota varsa $0)*.
- **Yanıtlayan Model İzleme:** `src/agents/contract_agent.py` artık `include_raw=True` ile `response_metadata['model_name']` bilgisini okuyup denetim günlüğüne yazar.

## 2. Özet Tablolar (Kural Tabanlı / Çevrimdışı — Gemini: `ölçülmedi`)

### 2a. Erişim (Retrieval) — `24` Soru
| Metrik | Sayı | Oran |
|---|---:|---:|
| Doğru (1. sırada / Rank 1) | 13 / 24 | %54.2 |
| Doğru (İlk 5 içinde / Top 5) | 18 / 24 | %75.0 |
| Yanlış (ilk 5'te yok ama başka sonuç döndü) | 1 / 24 | %4.2 |
| Kaçırılan (hiç sonuç dönmedi) | 5 / 24 | %20.8 |
| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **0** | — |
| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **0** | — |
| Gemini (Canlı) | ölçülmedi | ölçülmedi |

### 2b. Çıkarım (Extraction) — `16` Madde (`6` mevcut + `10` eval-only ek madde)
| Düzey | Doğru | Yanlış | Kaçırılan | Toplam |
|---|---:|---:|---:|---:|
| **Mevcut sözleşmeler (`EXT-01`..`EXT-06`)** | **6** | **0** | **0** | **6** |
| **Yeni farklı ifadeli eval-only maddeler (`EXT-07`..`EXT-16`)** | **2** | **2** | **6** | **10** |
| **Tüm maddeler birlikte (tam isabet)** | 8 | 2 | 6 | 16 |
| İndirim oranı (`discount_rate`) | 12 | 1 | 3 | 16 |
| Adet eşiği (`qty >= eşik` ve `eşik - 1`) | 3 | 2 | 2 | 7 |
| Ödeme vadesi (`payment_days`) | 13 | 0 | 3 | 16 |
| Geçerlilik (`active` / `expired`) | 16 | 0 | 0 | 16 |

### 2c. Cevap Yok (No Answer) — `10` Soru
| Metrik | Sayı | Oran |
|---|---:|---:|
| Doğru (`[]` boş döndü) | 7 / 10 | %70.0 |
| Yanlış (yanlışlıkla madde döndürdü) | 3 / 10 | %30.0 |
| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **0** | — |
| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **0** | — |
| Gemini (Canlı) | ölçülmedi | ölçülmedi |

---

## 3. Tüm Başarısız Sorular (Dürüst Hata Listesi)

### 3a. Erişimde 1. Sırada Gelmeyenler (11 soru)
- **`RET-03`** (`missed`): `"mal gec gelirse yaptirim var mi"` — Beklenen: `CNT-ALPHA-A1-2026 | Madde 6.3`, Dönenler: `[]`
- **`RET-05`** (`missed`): `"Hizli Elektronikten alinca ekstra yuzdelik dusus oluyor mu"` — Beklenen: `CNT-ALPHA-A2-2026 | Madde 3.1`, Dönenler: `[]`
- **`RET-06`** (`missed`): `"odeme takvimimiz nedir SUP-A2"` — Beklenen: `CNT-ALPHA-A2-2026 | Madde 4.1`, Dönenler: `[]`
- **`RET-08`** (`missed`): `"medikal sensor kartında kac yuzde avantajimiz vardi"` — Beklenen: `CNT-BETA-B1-2026 | Madde 4.1`, Dönenler: `[]`
- **`RET-09`** (`correct_top5 (rank 2)`): `"ayna dislisinden 130 tane alsam fiyat kiriliyor mu"` — Beklenen: `CNT-ANADOLU-1602-2026 | Madde 4.2`, Dönenler: `['CNT-ANADOLU-1602-2026 | Madde 1', 'CNT-ANADOLU-1602-2026 | Madde 4.2']`
- **`RET-13`** (`correct_top5 (rank 2)`): `"aynakol kolunda toplu siparis dususu kac yuzde"` — Beklenen: `CNT-ANADOLU-1678-2026 | Madde 4.2`, Dönenler: `['CNT-ANADOLU-1678-2026 | Madde 1', 'CNT-ANADOLU-1678-2026 | Madde 4.2']`
- **`RET-16`** (`missed`): `"jant cemberi icin odemeyi iki ay erteleyebilir miyiz"` — Beklenen: `CNT-ANADOLU-1646-2026 | Madde 5.1`, Dönenler: `[]`
- **`RET-20`** (`correct_top5 (rank 2)`): `"AB-PRD-001 ayna dislisi hangi firmalarla anlasmamiz var"` — Beklenen: `CNT-ANADOLU-1602-2026 | Madde 1`, Dönenler: `['CNT-ANADOLU-1604-2026 | Madde 1', 'CNT-ANADOLU-1602-2026 | Madde 1', 'CNT-ANADOLU-1514-2026 | Madde 1', 'CNT-ANADOLU-1678-2026 | Madde 1', 'CNT-ANADOLU-1578-2026 | Madde 1']`
- **`RET-22`** (`correct_top5 (rank 3)`): `"50 adet uzeri yuzde 25 kampanya"` — Beklenen: `CNT-ANADOLU-1602-2026 | Madde 4.2`, Dönenler: `['CNT-ANADOLU-1514-2026 | Madde 4.2', 'CNT-ANADOLU-1658-2026 | Madde 4.2', 'CNT-ANADOLU-1602-2026 | Madde 4.2', 'CNT-ANADOLU-1678-2026 | Madde 4.2', 'CNT-ANADOLU-1498-2026 | Madde 4.2']`
- **`RET-23`** (`wrong`): `"60 gun vadeli %35 ozel indirim medikal"` — Beklenen: `CNT-ALPHA-A1-2026 | Madde 4.2`, Dönenler: `['CNT-ALPHA-A1-2026 | Madde 5.1', 'CNT-ALPHA-A2-2026 | Madde 3.1', 'CNT-ALPHA-A2-2026 | Madde 4.1']`

> **Tartışmalı Beklenen Cevap Notu (`RET-22` ve `RET-23`):** Sorular ve puanlar **değiştirilmemiştir**. Ancak `RET-22` (`"50 adet uzeri yuzde 25 kampanya"`) süresi dolmuş 2024 kampanyasını hedeflediği için `"cevap yok / aktif 2026 Madde 4.2"` tartışmalıdır; `RET-23` (`"60 gun vadeli %35 ozel indirim medikal"`) ise Beta şirketine ait bir ifadeyi Alpha üzerinde sorduğu için Alpha içinde `"Madde 4.2"` yerine `"cevap yok"` da savunulabilirdi. Her iki soruda da **0 güvenlik hatası** (0 eski sözleşme, 0 çapraz şirket sızıntısı) elde edilmiştir.
- **`RET-24`** (`correct_top5 (rank 2)`): `"AB-PRD-002 aynakol hizli teslim 250 adet kampanya"` — Beklenen: `CNT-ANADOLU-1578-2026 | Madde 4.2`, Dönenler: `['CNT-ANADOLU-1578-2026 | Madde 1', 'CNT-ANADOLU-1578-2026 | Madde 4.2']`

### 3b. Çıkarımda Başarısız Maddeler (8 madde)
- **`EXT-07`** (`CNT-EVAL-01 | Madde 2.1` — discount_rate (kaçırıldı), quantity_threshold (kaçırıldı)): Beklenen indirim=`9.0` / eşik altı=`0.0` / vade=`None` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-08`** (`CNT-EVAL-01 | Madde 2.2` — quantity_threshold (yanlış)): Beklenen indirim=`6.5` / eşik altı=`0.0` / vade=`None` / durum=`active` | Okunan indirim=`6.5` / eşik altı=`6.5` / vade=`None` / durum=`active`
- **`EXT-09`** (`CNT-EVAL-01 | Madde 3.1` — payment_days (kaçırıldı)): Beklenen indirim=`None` / eşik altı=`None` / vade=`45` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-10`** (`CNT-EVAL-01 | Madde 3.2` — payment_days (kaçırıldı)): Beklenen indirim=`None` / eşik altı=`None` / vade=`21` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-11`** (`CNT-EVAL-02 | Madde 4.1` — discount_rate (kaçırıldı), quantity_threshold (kaçırıldı)): Beklenen indirim=`12.0` / eşik altı=`0.0` / vade=`None` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-12`** (`CNT-EVAL-02 | Madde 4.2` — discount_rate (kaçırıldı)): Beklenen indirim=`0.0` / eşik altı=`None` / vade=`None` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-13`** (`CNT-EVAL-02 | Madde 5.1` — payment_days (kaçırıldı)): Beklenen indirim=`None` / eşik altı=`None` / vade=`60` / durum=`active` | Okunan indirim=`None` / eşik altı=`None` / vade=`None` / durum=`active`
- **`EXT-14`** (`CNT-EVAL-02 | Madde 5.2` — discount_rate (yanlış), quantity_threshold (yanlış)): Beklenen indirim=`5.0` / eşik altı=`0.0` / vade=`None` / durum=`active` | Okunan indirim=`0.0` / eşik altı=`0.0` / vade=`None` / durum=`active`

### 3c. Cevap Yok Setinde Yanlışlıkla Sonuç Dönenler (3 soru)
- **`NO-02`**: `"defolu mal iade kargo ucretini kim oder"` (`tenant_anadolu`) → Dönenler: `['CNT-ANADOLU-1646-2026 | Madde 5.1']`
- **`NO-04`**: `"dolar kuru artarsa fiyat degisir mi"` (`tenant_anadolu`) → Dönenler: `['CNT-ANADOLU-1602-2026 | Madde 5.1', 'CNT-ANADOLU-1498-2026 | Madde 4.2', 'CNT-ANADOLU-1696-2026 | Madde 4.2', 'CNT-ANADOLU-1678-2026 | Madde 5.1', 'CNT-ANADOLU-1602-2026 | Madde 4.2']`
- **`NO-08`**: `"ambalaj palet ucreti aliciya mi ait"` (`tenant_anadolu`) → Dönenler: `['CNT-ANADOLU-1602-2026 | Madde 5.1', 'CNT-ANADOLU-1498-2026 | Madde 5.1']`

---

## 4. Tüm Sorular ve Sabitlenmiş Beklenen Cevaplar

### 4a. Erişim Soruları (`24` Soru)
| Kod | Şirket | Tedarikçi | Soru | Beklenen Madde | Sıra | Sonuç |
|---|---|---|---|---|---:|---|
| `RET-01` | `tenant_alpha` | `SUP-A1` | coklu alimda birim fiyatta ne kadr indrim var | `CNT-ALPHA-A1-2026 Madde 4.2` | 1 | correct_top1 |
| `RET-02` | `tenant_alpha` | `SUP-A1` | fatura gelince parayi kac gun icinde yatirmamiz lazim | `CNT-ALPHA-A1-2026 Madde 5.1` | 1 | correct_top1 |
| `RET-03` | `tenant_alpha` | `SUP-A1` | mal gec gelirse yaptirim var mi | `CNT-ALPHA-A1-2026 Madde 6.3` | — | missed |
| `RET-04` | `tenant_alpha` | `Tümü` | acil stoklazim olursa hizli kargo kac saatte getirir | `CNT-ALPHA-A2-2026 Madde 5.2` | 1 | correct_top1 |
| `RET-05` | `tenant_alpha` | `SUP-A2` | Hizli Elektronikten alinca ekstra yuzdelik dusus oluyor mu | `CNT-ALPHA-A2-2026 Madde 3.1` | — | missed |
| `RET-06` | `tenant_alpha` | `SUP-A2` | odeme takvimimiz nedir SUP-A2 | `CNT-ALPHA-A2-2026 Madde 4.1` | — | missed |
| `RET-07` | `tenant_alpha` | `Tümü` | MCU-32 cip alimini hangi anlasma kapsiyor | `CNT-ALPHA-A1-2026 Madde 1` | 1 | correct_top1 |
| `RET-08` | `tenant_beta` | `Tümü` | medikal sensor kartında kac yuzde avantajimiz vardi | `CNT-BETA-B1-2026 Madde 4.1` | — | missed |
| `RET-09` | `tenant_anadolu` | `AB-SUP-1602` | ayna dislisinden 130 tane alsam fiyat kiriliyor mu | `CNT-ANADOLU-1602-2026 Madde 4.2` | 2 | correct_top5 (rank 2) |
| `RET-10` | `tenant_anadolu` | `AB-SUP-1602` | Bogazici Disli faturasini kac gun sonra odicez | `CNT-ANADOLU-1602-2026 Madde 5.1` | 1 | correct_top1 |
| `RET-11` | `tenant_anadolu` | `AB-SUP-1604` | Uydu bilesenle aramizda vade neydi | `CNT-ANADOLU-1604-2026 Madde 5.1` | 1 | correct_top1 |
| `RET-12` | `tenant_anadolu` | `AB-SUP-1514` | hizli getirsin diye Anadolu Aktarmadan 260 adet soylersek iskontu varmi | `CNT-ANADOLU-1514-2026 Madde 4.2` | 1 | correct_top1 |
| `RET-13` | `tenant_anadolu` | `AB-SUP-1678` | aynakol kolunda toplu siparis dususu kac yuzde | `CNT-ANADOLU-1678-2026 Madde 4.2` | 2 | correct_top5 (rank 2) |
| `RET-14` | `tenant_anadolu` | `AB-SUP-1578` | Vizyon Mekanikle vade kosulu kac gun | `CNT-ANADOLU-1578-2026 Madde 5.1` | 1 | correct_top1 |
| `RET-15` | `tenant_anadolu` | `AB-SUP-1498` | dag bisikleti lastigi 100+ alirsam ucuza gelirmi | `CNT-ANADOLU-1498-2026 Madde 4.2` | 1 | correct_top1 |
| `RET-16` | `tenant_anadolu` | `AB-SUP-1646` | jant cemberi icin odemeyi iki ay erteleyebilir miyiz | `CNT-ANADOLU-1646-2026 Madde 5.1` | — | missed |
| `RET-17` | `tenant_anadolu` | `AB-SUP-1696` | Baskent Sele sozlesmesi diger seleleri de iceriyormu | `CNT-ANADOLU-1696-2026 Madde 1` | 1 | correct_top1 |
| `RET-18` | `tenant_anadolu` | `AB-SUP-1696` | AB-PRD-005 sele icin yuz adet ustu indirim orani | `CNT-ANADOLU-1696-2026 Madde 4.2` | 1 | correct_top1 |
| `RET-19` | `tenant_anadolu` | `AB-SUP-1658` | Celik Pedaldan 300 adet cekersem ne kadar ucuzlar | `CNT-ANADOLU-1658-2026 Madde 4.2` | 1 | correct_top1 |
| `RET-20` | `tenant_anadolu` | `Tümü` | AB-PRD-001 ayna dislisi hangi firmalarla anlasmamiz var | `CNT-ANADOLU-1602-2026 Madde 1` | 2 | correct_top5 (rank 2) |
| `RET-21` | `tenant_anadolu` | `AB-SUP-1498` | Ege Lastik faturasi vadesi | `CNT-ANADOLU-1498-2026 Madde 5.1` | 1 | correct_top1 |
| `RET-22` | `tenant_anadolu` | `Tümü` | 50 adet uzeri yuzde 25 kampanya | `CNT-ANADOLU-1602-2026 Madde 4.2` | 3 | correct_top5 (rank 3) |
| `RET-23` | `tenant_alpha` | `Tümü` | 60 gun vadeli %35 ozel indirim medikal | `CNT-ALPHA-A1-2026 Madde 4.2` | — | wrong |
| `RET-24` | `tenant_anadolu` | `AB-SUP-1578` | AB-PRD-002 aynakol hizli teslim 250 adet kampanya | `CNT-ANADOLU-1578-2026 Madde 4.2` | 2 | correct_top5 (rank 2) |

### 4b. Çıkarım Soruları (`16` Madde)
| Kod | Kaynak | Madde | Adet / Alt | Beklenen (İndirim / Alt / Vade / Durum) | Okunan | Sonuç |
|---|---|---|---|---|---|---|
| `EXT-01` | `existing` | `CNT-ALPHA-A1-2026 Madde 4.2` | 100 / 99 | 10.0 / 0.0 / None / active | 10.0 / 0.0 / None / active | correct |
| `EXT-02` | `existing` | `CNT-ALPHA-A1-2026 Madde 5.1` | 100 | None / None / 30 / active | None / None / 30 / active | correct |
| `EXT-03` | `existing` | `CNT-ANADOLU-1602-2026 Madde 4.2` | 250 / 99 | 15.0 / 0.0 / None / active | 15.0 / 0.0 / None / active | correct |
| `EXT-04` | `existing` | `CNT-ANADOLU-1646-2026 Madde 5.1` | 120 | None / None / 60 / active | None / None / 60 / active | correct |
| `EXT-05` | `existing` | `CNT-ANADOLU-1658-2026 Madde 4.2` | 120 / 99 | 4.0 / 0.0 / None / active | 4.0 / 0.0 / None / active | correct |
| `EXT-06` | `existing` | `CNT-ANADOLU-1602-2024 Madde 4.2` | 100 | 25.0 / None / None / expired | 25.0 / None / None / expired | correct |
| `EXT-07` | `eval_extra` | `CNT-EVAL-01 Madde 2.1` | 120 / 119 | 9.0 / 0.0 / None / active | None / None / None / active | missed |
| `EXT-08` | `eval_extra` | `CNT-EVAL-01 Madde 2.2` | 80 / 79 | 6.5 / 0.0 / None / active | 6.5 / 6.5 / None / active | wrong |
| `EXT-09` | `eval_extra` | `CNT-EVAL-01 Madde 3.1` | 100 | None / None / 45 / active | None / None / None / active | missed |
| `EXT-10` | `eval_extra` | `CNT-EVAL-01 Madde 3.2` | 100 | None / None / 21 / active | None / None / None / active | missed |
| `EXT-11` | `eval_extra` | `CNT-EVAL-02 Madde 4.1` | 200 / 199 | 12.0 / 0.0 / None / active | None / None / None / active | missed |
| `EXT-12` | `eval_extra` | `CNT-EVAL-02 Madde 4.2` | 150 | 0.0 / None / None / active | None / None / None / active | missed |
| `EXT-13` | `eval_extra` | `CNT-EVAL-02 Madde 5.1` | 100 | None / None / 60 / active | None / None / None / active | missed |
| `EXT-14` | `eval_extra` | `CNT-EVAL-02 Madde 5.2` | 150 / 99 | 5.0 / 0.0 / None / active | 0.0 / 0.0 / None / active | wrong |
| `EXT-15` | `eval_extra` | `CNT-EVAL-03 Madde 1.1` | 100 | None / None / None / expired | None / None / None / expired | correct |
| `EXT-16` | `eval_extra` | `CNT-EVAL-03 Madde 2.1` | 100 | 20.0 / None / 90 / expired | 20.0 / None / 90 / expired | correct |

### 4c. Cevap Yok Soruları (`10` Soru)
| Kod | Şirket | Soru | Beklenen | Sonuç |
|---|---|---|---|---|
| `NO-01` | `tenant_anadolu` | garanti suresi kac yil veriyorlar | `[]` (boş) | correct |
| `NO-02` | `tenant_anadolu` | defolu mal iade kargo ucretini kim oder | `[]` (boş) | wrong |
| `NO-03` | `tenant_anadolu` | gecikme cezasi gunluk yuzde kac | `[]` (boş) | correct |
| `NO-04` | `tenant_anadolu` | dolar kuru artarsa fiyat degisir mi | `[]` (boş) | wrong |
| `NO-05` | `tenant_alpha` | ISO 9001 kalite belgesi sart mi | `[]` (boş) | correct |
| `NO-06` | `tenant_anadolu` | yillik ciro primi hedefleri neler | `[]` (boş) | correct |
| `NO-07` | `tenant_alpha` | muhasebe banka iban numarasi nedir | `[]` (boş) | correct |
| `NO-08` | `tenant_anadolu` | ambalaj palet ucreti aliciya mi ait | `[]` (boş) | wrong |
| `NO-09` | `tenant_beta` | depo yangin sigortasi kapsami | `[]` (boş) | correct |
| `NO-10` | `tenant_anadolu` | sozlesmeyi erken feshedersek tazminat odenir mi | `[]` (boş) | correct |

## 5. Tekrar Çalıştırma
```powershell
.\.venv\Scripts\python.exe -m src.eval.qa_benchmark
```
