# DEMO_SENARYOSU.md — 3 Dakikalık Jüri Sunumu (Anadolu Bisiklet A.Ş.)

Bu rehber, kurgusal **`Anadolu Bisiklet A.Ş.`** (`tenant_anadolu`) şirketi üzerinde **Microsoft AdventureWorks (MIT)** kaynaklı veriler ve `data/contracts/anadolu/` altındaki **12 kurgusal Türkçe sözleşme** ile 3 dakikalık canlı sunum adımlarını anlatır.

> **Önemli:** Tüm kullanıcı adları ve sözleşmeler kurgusaldır; döviz kuru tek ayardan (`51,5492 TL`, TCMB `25.12.2026` satış kuru) alınmıştır. Ayrıntılı veri kaynağı belgesi: [README_DATA_SOURCE.md](data/adventureworks/README_DATA_SOURCE.md).

---

## Sunum Öncesi Hazırlık Komutları

> **Ana veritabanı güvenliği:** Aşağıdaki komutları **ana `data/procurement.db`** yerine bir kopyada prova etmek isterseniz `--db yol\demo.db` parametresini ekleyin ve `DATABASE_PATH` ortam değişkenini o kopyaya yönlendirin.

1. **Veriyi başlangıç durumuna getir / prova arası sıfırla** *(yedek alır; yalnızca `tenant_anadolu` katalog/sipariş/talep/geçmiş sıfırlanır, kullanıcılar korunur)*:
   ```powershell
   .\.venv\Scripts\python.exe -m src.db.import_adventureworks --reset-demo
   ```
   *(İlk kez yüklüyorsanız `--reset-demo` olmadan çalıştırmanız yeterlidir.)*

2. **Teklif geçerlilik tarihlerini (`valid_until`) yenile** *(stok ve siparişlere dokunmaz; gerçek şirketlere dokunmaz)*:
   ```powershell
   .\.venv\Scripts\python.exe -m src.db.seed --refresh-quotes
   ```

3. **Sunucuyu `DEMO_MODE=true` ve `EMBEDDING_PROVIDER=local` ile başlat** *(ana sunumun internete bağlı kalmaması için)*:
   ```powershell
   $env:DEMO_MODE = "true"
   $env:EMBEDDING_PROVIDER = "local"
   .\.venv\Scripts\uvicorn.exe src.api.app:app --host 127.0.0.1 --port 8000
   ```
   Tarayıcıda `http://127.0.0.1:8000` adresini açın.

---

## Demo Kullanıcı Hesapları (Yalnızca `DEMO_MODE=true` İken Açıktır)

| Rol | E-posta | Şifre | Sunumdaki Görevi |
|---|---|---|---|
| **Operatör** | `anadolu.operator@example.com` | `1234` | Satın alma talebi başlatır, dürüst bütçe engelini gösterir |
| **Onay Yetkilisi** | `anadolu.approver@example.com` | `1234` | Ucuz-yavaş / pahalı-hızlı seçimini yapar, gerekçeli tedarikçi değiştirip onaylar |
| **İzleyici** | `anadolu.viewer@example.com` | `1234` | Yalnızca okuma (onay/red butonu ve geçmiş gizli) |
| **Yönetici** | `anadolu.admin@example.com` | `1234` | Teknik Detaylar, Sistem Testleri, Kullanıcılar |

---

## 3 Dakikalık Adım Adım Akış

### 0:00 – 0:45 | Adım 1: Operatör ile Talep Başlatma + Dürüst Bütçe Engeli
1. Giriş ekranında **`Emre Anadolu Operatör`** (`anadolu.operator@example.com`) kartına tıklayın *(tek tıkla demo girişi)*.
2. **Stok Durumu** tablosunda **`Ayna Dişlisi` (`AB-PRD-001`)** satırını bulun *(mevcut stok `70`, kritik seviye `100`, hedef `200`, ihtiyaç `130 adet`)* ve **`Teklif İste`** butonuna tıklayın.
   - **Beklenen sonuç:** Talep `Onay bekliyor` durumuna geçer; operatör ekranında **Onayla / Reddet butonu görünmez** (Görevler Ayrılığı).
   - Alt kısımdaki **Başlattığım Talepler** listesinde yeni talep görünür.
3. Aynı tabloda **`Kadro Boyası — Siyah` (`AB-PRD-036`)** satırını bulun *(mevcut stok `47`, bütçe sınırı `2.097,51 TL`)* ve **`Teklif İste`** butonuna tıklayın.
   - **Beklenen sonuç:** Kırmızı/uyarı mesajıyla süreç dürüstçe durur:
     > *"Tüm tedarikçi teklifleri belirlenen bütçe sınırını aşıyor."*
   - Not: 2025 yılına ait `%30` kampanya sözleşmesinin süresi dolduğu için uygulanmamıştır.

### 0:45 – 1:45 | Adım 2: Onay Yetkilisi ile Karşılaştırma ve Tedarikçi Değiştirme
1. **`Çıkış Yap`** butonuna tıklayın *(giriş alanları otomatik temizlenir)* ve **`Kemal Anadolu Müdür`** (`anadolu.approver@example.com`) ile giriş yapın.
2. En üstteki **Onayınızı bekleyen siparişler** kartını kaydırmadan görün:
   - **Ne alınıyor:** `130 adet Ayna Dişlisi`
   - **Neden:** `7 günde stok biter` (`10 adet/gün` tüketim)
   - **Önerilen (Ucuz / Yavaş):** **Boğaziçi Dişli Sanayi Ltd.** — **`179.114,40 TL`** *(KDV dahil)*, **`9 gün`**, **`%8` sözleşme indirimi (`12.979,30 TL` tasarruf)**
     - *Kanıtlanan sözleşme kuralları:* `100+` kademesi (`%8`) uygulandı, `250+` (`%15`) uygulanmadı, süresi dolmuş 2024 `%25` kampanyası elendi!
3. Tedarikçi seçiciden **`Anadolu Aktarma Sistemleri A.Ş.`** seçeneğini seçin *(pahalı ama hızlı — `5 gün`, `250+` `%10` indirimi sağlanmadığı için `%0` indirim)*.
   - **Beklenen sonuç:** Kart ve onay penceresi anlık güncellenir:
     - **Toplam tutar:** **`219.779,04 TL`** (`+40.664,64 TL` fark)
     - **Teslim süresi:** **`5 gün`** *(stok bitmeden yetişir)*
     - **İndirim:** **`0,00 TL`**
4. **Önce gerekçeyi boş bırakıp** onaylamayı deneyin — sistem gerekçe zorunluluğu uyarısı verir.
5. Gerekçe alanına `"Stok 7 günde bitecek, üretim durmasın diye 5 günde teslim seçildi."` yazın.
6. **`Onayla`** → açılan onay penceresinde tedarikçi ve tutarı (`Anadolu Aktarma Sistemleri A.Ş. — 219.779,04 TL`) kontrol edip **`Evet, Onayla`** butonuna tıklayın.
   - **Beklenen sonuç:** Kartın hemen üstünde başarı mesajı görünür: sipariş oluşturuldu, tedarikçiye henüz iletilmedi.

### 1:45 – 2:20 | Adım 3: Sözleşme Tuzaklarını ve İndirimi Kanıtlama
1. Sol menüden **`Sözleşmeler`** sayfasına gidin (`12 Sözleşme` rozeti görünür).
2. Hazır örneklerden **`Ürün: AB-PRD-001`** butonuna basın (`Ayna Dişlisi` aktif maddeleri gelir; `MCU-32` yerine şirkete uygun sorgular gösterilir).
3. **`Boğaziçi Dişli Sanayi Ltd.`** `CNT-ANADOLU-1602-2024` (süresi dolmuş) ve `CNT-ANADOLU-1602-2026` (aktif) kartlarını gösterin.
4. Arama kutusuna yalnızca **`%25`** yazıp **Sadece Aktif Sözleşmeler** açıkken arayın → `0` sonuç döner; **`2024 Tuzağı: "%25 kampanya"`** butonuna basarsanız da süresi dolmuş **2024 sözleşmesi (`CNT-ANADOLU-1602-2024`) elenir** *(yalnızca aktif 2026 iskonto maddeleri listelenir)*.
5. **`Diğer Şirket: "Medikal %35"`** butonuna basın → Beta Medikal'e ait hiçbir madde **görünmez** *(yerel arama ortak "indirim" kavramı nedeniyle kendi şirketinizden aktif madde döndürebilir)*.
6. Aktif bir sözleşme kartını açıp **`İndir (.md)`** butonuna basın.

### 2:20 – 3:00 | Adım 4: Siparişler, Karar Geçmişi ve Telefon Görünümü
1. Sol menüden **`Siparişler`** sayfasına gidin → oluşturulan siparişin **`Ayna Dişlisi` (`AB-PRD-001`)**, **`Anadolu Aktarma Sistemleri A.Ş.` (`AB-SUP-1514`)** ve **`219.779,04 TL`** olarak kaydedildiğini gösterin; **`PO PDF / Belge`** butonundan PDF önizlemeyi açın.
   - **Not (Görevler Ayrılığı):** Kemal Müdür siparişi onayladığı için teslim alabilir; **Emre Operatör** siparişi başlattığı için teslim alamaz.
2. Sol menüden **`Karar Geçmişi`** sayfasına gidin → Türkiye saatiyle (`DD.MM.YYYY HH:MM`) tüm olaylar görünür:
   - `Talep Oluşturuldu` (Emre Anadolu Operatör)
   - `Teklif Alınamadı` (`AB-PRD-036`, bütçe aşımı)
   - `Tedarikçi Değiştirildi` (*Boğaziçi Dişli Sanayi Ltd. → Anadolu Aktarma Sistemleri A.Ş.*, gerekçesiyle)
   - `Onaylandı` (Kemal Anadolu Müdür)
3. *(İsteğe bağlı telefon kontrolü)* Tarayıcı penceresini `375px` genişliğe daraltın: yatay taşma yoktur, menü **`Menü ☰`** içine katlanır ve geçmiş satırları kart düzeninde okunur.

---

## İsteğe Bağlı Ek Örnekler (Jüri Soru Sorarsa)

| Ürün | Öğretilen Kural | Ucuz / Yavaş | Pahalı / Hızlı |
|---|---|---|---|
| `AB-PRD-002` Üst Seri Aynakol Kolu (`120 adet`) | `%6` (`100+`) vs `%0` (`250+` geçmedi) | Trakya Krank (`10g`, `306.111,23 TL`, güven `3,34/5`) | Vizyon Mekanik (`5g`, `343.465,92 TL`) |
| `AB-PRD-003` Üst Seri Dağ Bisikleti Lastiği (`120 adet`) | `%5` aktif indirim | Ege Lastik (`9g`, `285.533,06 TL`) | Spor Fan Lastik (`5g`, `327.581,28 TL`) |
| `AB-PRD-004` Üst Seri Yol Jant Çemberi (`120 adet`) | `60g` vade (indirimsiz) vs 2024 `%18` süresi dolmuş | Elektronik Bisiklet (`9g`, `247.262,40 TL`) | Atlas Jant (`5g`, `262.183,68 TL`) |
| `AB-PRD-005` Üst Seri Dağ Bisikleti Selesi (`120 adet`) | Ürüne özel `%7` (diğer selelere sızmaz!) | Başkent Sele (`9g`, `269.165,81 TL`) | Hibrit Sele (`5g`, `312.586,56 TL`) |
| `AB-PRD-006` Orta Seri Dağ Bisikleti Pedalı (`120 adet`) | `100+` (`%4`) uygulanır, `300+` (`%11`) uygulanmaz | Çelik Pedal (`9g`, `327.732,48 TL`) | Yeşilvadi Pedal (`5g`, `368.704,80 TL`) |
