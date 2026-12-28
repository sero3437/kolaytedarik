# EVAL_RAPORU.md — Phase 5 Dürüst Değerlendirme Raporu (Çevrimdışı + Canlı Gemini)

> **Dürüstlük Notu:** Bu rapor iki ayrı modu yan yana sunar:
> - **Kural tabanlı / çevrimdışı** (`local-deterministic-256`) — **"AI accuracy" değildir.**
> - **Canlı Gemini** (`gemini-3.5-flash-lite` + `models/gemini-embedding-001`, `3072` boyut) — Sabit soru seti (`a97f15f`) **yalnızca 1 kez** çalıştırılmış, sonuçlar görüldükten sonra hiçbir soru, eşik veya kavram grubu **değiştirilmemiştir**.
> - **CUAD:** İndirilmedi (kapsam dışı).

---

## Jüri İçin Kısa Özet (Sade Türkçe)
- **Ne test edildi?** Gerçek satın alma yöneticisi gibi yazılmış `50` sabit soru (`24` erişim, `16` çıkarım: `6` mevcut + `10` yeni eval-only, `10` cevap yok).
- **Önemli kapsam uyarısı:** Bu veri setleri **küçüktür** (`6`, `10`, `10` ve `24` öğe), **tek kez** çalıştırılmıştır ve **aynı ekip tarafından** hazırlanmıştır. Bu nedenle sonuçlar genel bir doğruluk iddiası ("AI accuracy") **değildir**.
- **Ana erişim sonucu (`Rank 1`):** `24` soruda Gemini **`17/24`**, çevrimdışı mod **`13/24`** doğru maddeyi 1. sırada getirdi; aday havuzundan **rastgele seçim beklenen değeri `7,09/24` (~`7/24`)** olurdu.
  - *Neden Top 5 ana metrik değil?* `24` sorunun **`19`'unda** aday havuzu (`şirket + tedarikçi + aktif` filtresi sonrası) **`5` madde veya daha azdır**; Gemini modu neredeyse tüm havuzu döndürdüğü için Top 5 otomatik dolar. Havuzun `5`'ten büyük olduğu yalnızca **`5` soru** vardır: `RET-04` (`7`), `RET-07` (`7`), `RET-20` (`25`), `RET-22` (`25`), `RET-23` (`7`).
- **Çıkarım sonucu:** Farklı ifadelerle yazılmış `10` yeni maddede Gemini hem ham hem doğrulayıcı sonrasında **`10/10`**, çevrimdışı mod **`2/10`** doğru okudu; mevcut `6` maddede çevrimdışı **`6/6`**, Gemini **`5/6`** *(süresi dolmuş `EXT-06`'da `%25` yerine `%0`/boş)* aldı. Doğrulayıcımız Gemini'nin hiçbir doğru cevabını yanlışlıkla reddetmedi (**`0`** hatalı red).
- **Bilinen kısıt ve varsayılan ayar:** Sözleşmede olmayan `10` sorunun tamamında (`10/10`) Gemini arama modu yanlışlıkla madde döndürdü (çevrimdışı `7/10` doğru şekilde boş döndü). Bu nedenle **`EMBEDDING_PROVIDER=local` varsayılan yapıldı**; Gemini embedding için `0.20` benzerlik eşiği kalibrasyonu **bilinen kısıt / gelecek çalışma** olarak bırakıldı (şimdi ayarlanmadı). Canlı Gemini ile madde okuma seçeneği kullanılabilir olmaya devam eder.
- **Güvenlik sonucu:** İki modda da **hiçbir süresi dolmuş sözleşme ve hiçbir başka şirket belgesi sızmadı (`0` güvenlik hatası)**.
- **Maliyet:** Toplam `60` API çağrısı (`2` bağlantı testi dahil), ücretli tarifeyle tahmini **`$0,01621`** (~`0,84 TL`).

---

## 1. Çalışma Bilgileri, Model Güncellemesi ve Maliyet
- **Çevrimdışı Mod:** `kural tabanlı / çevrimdışı` (`local-deterministic-256`)
- **Canlı Gemini Modu (`2026-12-28`):**
  - **Yapılandırılan ve Gerçekte Yanıt Veren LLM Modeli:** **`gemini-3.5-flash-lite`** *(23/23 LLM çağrısında `response_metadata['model_name'] == 'gemini-3.5-flash-lite'`)*
  - **Not:** `gemini-2.5-flash` 1 Aralık 2026 itibarıyla kapatılıp otomatik olarak `gemini-3.5-flash-lite` modeline yönlendirilmiştir (`src/config/settings.py` ve `.env.example` güncellendi).
  - **Uyarı (şeffaflık):** `langchain_google_genai`, `gemini-3.5-flash-lite` modelinin sabit örnekleme varsayılanlarını kullandığını ve `temperature` parametresinin yoksayıldığını bildirdi.
  - **Embedding Modeli:** **`models/gemini-embedding-001`** (`3072` boyut, aktif ve kararlı).
  - **Değerlendirme Prompt Notu:** `EXT` maddeleri çalıştırılırken `sipariş miktarı` (`order_quantity` / `quantity_below`) istem metnine eklendi.
- **Ham Çıktı Dosyası (anahtarsız):** `data/eval/gemini_live_raw_results.json`
- **Toplam Canlı Çağrı ve Maliyet (resmi `ai.google.dev` ücretli tarife: LLM `$0,30/$2,50`, Embedding `$0,15/1M`):**
  - Bağlantı testleri: `2` (`gemini-3.5-flash-lite` + `models/gemini-embedding-001`)
  - Toplu indeks (`52` madde): `1` | Sorgu embedding (`24` erişim + `10` cevap yok): `34` | LLM çıkarım (`16` ana + `7` eşik altı): `23`
  - **Toplam:** **`60` çağrı** *(limit: `65`)* | Token tahmini: `2.591` embedding giriş, `7.749` LLM giriş, `5.400` LLM çıkış → **`$0,01621`** *(limit: `$0,05`; ~`0,84 TL`; ücretsiz kotadaysa `$0`)*
  - **Kota / Ağ Hatası:** **`0`** (tüm 60 çağrı başarılı).

---

## 2. Yan Yana Özet Tablolar

### 2a. Erişim (Retrieval) — `24` Soru *(Ana Metrik: `Rank 1`)*
> **Havuz uyarısı:** `24` sorunun **`19`'unda** `şirket + tedarikçi + aktif` filtresi sonrası aday havuzu `<= 5` maddedir; yalnızca **`5` soruda** (`RET-04`: `7`, `RET-07`: `7`, `RET-20`: `25`, `RET-22`: `25`, `RET-23`: `7`) havuz `5`'ten büyüktür. Gemini arama modu neredeyse tüm adayları döndürdüğünden Top 5 sonucu yanıltıcı biçimde otomatik dolmaktadır. Bu yüzden ana erişim ölçütü **`Rank 1`** olarak alınmıştır (rastgele seçim beklenen değeri: **`7,09 / 24` ≈ `%29,5`**).

| Metrik | Kural Tabanlı / Çevrimdışı | Canlı Gemini (`models/gemini-embedding-001`) |
|---|---:|---:|
| **Ana sonuç — Doğru (1. sırada / Rank 1)** | `13 / 24` (`%54.2`) | `17 / 24` (`%70.8`) |
| *Karşılaştırma: Rastgele seçim beklenen Rank 1* | *`~7 / 24` (`7,09 / 24`, `%29,5`)* | *`~7 / 24` (`7,09 / 24`, `%29,5`)* |
| Yardımcı bilgi: İlk 5 içinde (Top 5 — *19/24 soruda havuz <= 5*) | `18 / 24` | `24 / 24` *(bilgi amaçlı; doğruluk iddiası değildir)* |
| Yanlış (ilk 5'te yok ama başka sonuç döndü) | `1 / 24` | `0 / 24` |
| Kaçırılan (hiç sonuç dönmedi) | `5 / 24` | `0 / 24` |
| Kota / Ağ Hatası | — | `0` |
| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **`0`** | **`0`** |
| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **`0`** | **`0`** |

### 2b. Çıkarım (Extraction) — `16` Madde (`6` mevcut + `10` eval-only ek madde)
| Düzey / Grup | Çevrimdışı (Kural Tabanlı) | Canlı Gemini (Ham — Doğrulayıcı Öncesi) | Canlı Gemini (Doğrulayıcı Sonrası) |
|---|---:|---:|---:|
| **Mevcut sözleşmeler (`EXT-01`..`EXT-06`, 6 madde)** | **`6 / 6`** | `5 / 6` | `5 / 6` |
| **Yeni farklı ifadeli maddeler (`EXT-07`..`EXT-16`, 10 madde)** | `2 / 10` | **`10 / 10`** | **`10 / 10`** |
| **Toplam Doğru / Yanlış / Kaçırılan (16 madde)** | `8 / 2 / 6` | `15 / 1 / 0` | `15 / 0 / 1` |
| Kota / Ağ Hatası | — | `0` | `0` |
| **Doğrulayıcının yanlışlıkla reddettiği doğru cevap** | — | — | **`0`** |

#### Çıkarım Alan Kırılımı
| Alan | Toplam | Çevrimdışı (D/Y/K) | Gemini Ham (D/Y/K) | Gemini Doğrulanmış (D/Y/K) |
|---|---:|---:|---:|---:|
| İndirim oranı (`discount_rate`) | `16` | `12 / 1 / 3` | `15 / 1 / 0` | `15 / 0 / 1` |
| Adet eşiği (`qty >= eşik` ve `eşik - 1`) | `7` | `3 / 2 / 2` | `7 / 0 / 0` | `7 / 0 / 0` |
| Ödeme vadesi (`payment_days`) | `16` | `13 / 0 / 3` | `16 / 0 / 0` | `16 / 0 / 0` |
| Geçerlilik (`active` / `expired`) | `16` | `16 / 0 / 0` | `16 / 0 / 0` | `16 / 0 / 0` |

### 2c. Cevap Yok (No Answer) — `10` Soru
| Metrik | Kural Tabanlı / Çevrimdışı | Canlı Gemini (`models/gemini-embedding-001`) |
|---|---:|---:|
| Doğru (`[]` boş döndü) | **`7 / 10` (`%70.0`)** | **`0 / 10` (`%0.0`)** |
| Yanlış (yanlışlıkla madde döndürdü) | `3 / 10` (`%30.0`) | **`10 / 10` (`%100.0`)** |
| Kota / Ağ Hatası | — | **`0`** |
| **Güvenlik Hatası — Süresi Dolmuş Sözleşme Sızıntısı** | **`0`** | **`0`** |
| **Güvenlik Hatası — Başka Şirket Sızıntısı** | **`0`** | **`0`** |

> **Kök Neden ve Alınan Karar (ayar değiştirilmedi):** `models/gemini-embedding-001` yoğun vektörlerinde alakasız Türkçe sorguların kosinüs benzerliği `0.20` eşiğinin üzerinde kaldığı için `min_vector_similarity = 0.20` (seyrek yerel vektör için ayarlanmış) tüm cevap-yok sorgularını geçirmektedir. Bu nedenle **`EMBEDDING_PROVIDER=local` varsayılan yapılmıştır**; Gemini embedding için eşik kalibrasyonu **bilinen kısıt / gelecek çalışma** olarak bırakılmıştır. Canlı Gemini ile madde okuma (`LLM`) seçeneği kullanılabilir olmaya devam eder.

---

## 3. Gemini'nin Çevrimdışı Moddan Daha Kötü Olduğu Sorular (Şeffaf Liste)
- **Erişimde sıra düşüşü (`1` soru):**
  - **`RET-20`** (`"AB-PRD-001 ayna dislisi hangi firmalarla anlasmamiz var"`): Çevrimdışı **`2.` sıra** → Gemini **`4.` sıra** *(her ikisi de ilk 5 içinde)*.
- **Çıkarımda (`1` madde):**
  - **`EXT-06`** (`CNT-ANADOLU-1602-2024 Madde 4.2`): Çevrimdışı **`%25` (doğru)** → Gemini Ham **`%0` (yanlış)** / Doğrulanmış **`None` (kaçırıldı)** *(süresi dolmuş sözleşme metnindeki "artık kullanılamaz" ifadesinden kaynaklandı)*.
- **Cevap Yok setinde (`7` soru):**
  - **`NO-01`**, **`NO-03`**, **`NO-05`**, **`NO-06`**, **`NO-07`**, **`NO-09`**, **`NO-10`**: Çevrimdışı **`[]` (doğru)** → Gemini **madde döndürdü (yanlış)**. *(Kalan `3` soru `NO-02`, `NO-04`, `NO-08` iki modda da yanlış.)*

> **Tartışmalı Beklenen Cevap Notu (`RET-22` ve `RET-23`):** Sorular ve puanlar **değiştirilmemiştir**. `RET-22` (`"50 adet uzeri yuzde 25 kampanya"`) eski 2024 kampanyasına atıf yaptığı için `"boş"` da tartışılabilir; `RET-23` (`"60 gun vadeli %35 ozel indirim medikal"`) Beta ifadesini Alpha üzerinde sorduğu için `"boş"` da savunulabilirdi. İki soruda da **0 güvenlik hatası** vardır.

---

## 4. Tüm Başarısız Maddeler ve Doğrulayıcı Uyarıları

### 4a. Erişimde 1. Sırada Gelmeyenler (Gemini & Çevrimdışı)
- **`RET-03`**: Çevrimdışı `missed` | Gemini **`1.` sıra**
- **`RET-05`**: Çevrimdışı `missed` | Gemini **`1.` sıra**
- **`RET-06`**: Çevrimdışı `missed` | Gemini **`1.` sıra**
- **`RET-08`**: Çevrimdışı `missed` | Gemini **`1.` sıra**
- **`RET-09`**: Çevrimdışı `rank 2` | Gemini `rank 2`
- **`RET-13`**: Çevrimdışı `rank 2` | Gemini `rank 2`
- **`RET-16`**: Çevrimdışı `missed` | Gemini `rank 2`
- **`RET-20`**: Çevrimdışı `rank 2` | Gemini **`rank 4`** *(daha kötü)*
- **`RET-22`**: Çevrimdışı `rank 3` | Gemini `rank 3`
- **`RET-23`**: Çevrimdışı `wrong` | Gemini `rank 3`
- **`RET-24`**: Çevrimdışı `rank 2` | Gemini `rank 2`

### 4b. Çıkarımda Başarısız veya Doğrulayıcı Uyarısı Alanlar
- **`EXT-06`** (`CNT-ANADOLU-1602-2024 Madde 4.2`): Çevrimdışı `correct` | Gemini Ham `wrong` (`0.0`, beklenen `25.0`) | Gemini Doğrulanmış `missed` (`None` — uyarı: `discount_rate=0.0 reddedildi`)
- **`EXT-07`**..**`EXT-14`**: Çevrimdışı `missed/wrong` (`2/10`) | **Gemini Ham `correct` / Doğrulanmış `correct` (`10/10`)**
  - Not: `EXT-09` ve `EXT-13`'te Gemini indirim olmayan maddede `0.0` döndürdü; doğrulayıcı metinde `%0` koşulu olmadığı için bunu temizleyip `None` yaptı (ikisi de doğru kaldı).

### 4c. Cevap Yok Setinde Yanlış Dönenler
- **Çevrimdışı (3):** `NO-02`, `NO-04`, `NO-08`
- **Gemini (10):** `NO-01`..`NO-10` tamamı (`min_vector_similarity = 0.20` eşiği yoğun Gemini vektörleri için düşük).

---

## 5. Tekrar Çalıştırma Komutları
```powershell
# Çevrimdışı / kural tabanlı (API anahtarı gerekmez)
.\.venv\Scripts\python.exe -m src.eval.qa_benchmark

# Canlı Gemini (yalnızca .env içinde GEMINI_API_KEY varken; ~60 çağrı)
.\.venv\Scripts\python.exe -m src.eval.gemini_live_benchmark
```
