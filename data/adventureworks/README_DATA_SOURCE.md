# Anadolu Bisiklet A.Ş. — Veri Kaynağı ve Demo Varsayımları

Bu belge, kurgusal **`Anadolu Bisiklet A.Ş.`** (`tenant_anadolu`) şirketinin verilerinin
hangi bölümünün gerçek açık kaynaktan (**Microsoft AdventureWorks — MIT Lisansı**) geldiğini
ve hangi alanların demo amacıyla üretildiğini veya değiştirildiğini açıkça belirtir.

## 1. Kaynak ve Lisans
- **Depo:** `https://github.com/microsoft/sql-server-samples`
- **Sabit Commit (SHA):** `1346b94fab23bfa7edfdb32afae52282ddc3bfaa` (`2026-08-31T23:03:24Z`)
- **Lisans:** MIT License (tam metin: [LICENSE](./LICENSE))
- **Biçim (doğrulandı):** UTF-8 (BOM yok), tab-ayrımlı (`\t`), başlık satırsız `.csv`

| Dosya | Bayt | Satır | SHA-256 |
|---|---:|---:|---|
| `Product.csv` | 88,536 | 504 | `df0379a7cba8b11b97ea5d104cf1313ef9f683137b6426f2fac6bb8c74c2a2ea` |
| `Vendor.csv` | 7,161 | 104 | `075c70b53fc860bf4a562b56df027b961ac4051f0fd0b75faaa106b5dae110e3` |
| `ProductVendor.csv` | 40,182 | 460 | `d66c695e30deeb206f3b329a922fea905b42078ef9cbf546c421b49789bcc6fe` |
| `ProductInventory.csv` | 81,385 | 1,069 | `0eb400b3a9f0abea533ca91746950ac18ec01788ace01fd1b5cfa729904c2e86` |
| `PurchaseOrderHeader.csv` | 516,974 | 4,012 | `fd3b6d356238c5adc938e427fd5c523ee9e405fba1343852dfba85a0a888113c` |
| `PurchaseOrderDetail.csv` | 868,775 | 8,845 | `4e2e27e7a165bf1aa7e7675a7eebcb25c22a1c7bd0e2e3d7ce0f8ff53060c2d9` |
| `LICENSE` | 1,142 | 25 | `201f3705979e932c92cd3c6ddbddf4dc3c71dcc5a82089a1e4018227cfe1cf09` |

**Toplam boyut:** 1,604,155 bayt (1.53 MB)

## 2. Döviz Kuru (Tek Ayar)
- **Ayar:** `src/db/import_adventureworks.py` içindeki `USD_TO_TRY_RATE = 51.5492` (`--usd-to-try` ile değiştirilebilir)
- **Kaynak:** TCMB Gösterge Niteliğinde USD Döviz Satış Kuru (resmi TCMB `today.xml`)
- **Kur Tarihi:** `25.12.2026` (Bülten `2026/244`)
- **Not:** Canlı kur API'si kullanılmaz; USD alış kuru `51.4565 TL`, döviz satış kuru `51.5492 TL` olarak alınmıştır.

## 3. Tedarikçi Güvenilirlik Formülü (`3.00–5.00`)
Ham AdventureWorks `PurchaseOrderDetail` satırlarındaki `RejectedQty / ReceivedQty` red oranları
`0.00% – 5.48%` aralığına sıkıştığı için tedarikçi sıralaması korunarak `[5.00, 3.00]` aralığına doğrusal ölçeklendi:

```text
reliability_score = round(clamp(5.0 - 2.0 * (rejected_qty / received_qty) / 0.055, 3.0, 5.0), 2)
```

- Hiç teslim alma (`ReceivedQty = 0`) kaydı olmayan tedarikçi için varsayılan: **`4.0`**

## 4. Üretilen / Varsayılan Alanlar
| Alan | Kural | Durum |
|---|---|---|
| `product_id` | `AB-PRD-001` .. `AB-PRD-040` | Üretildi (`sku` alanında AdventureWorks `ProductNumber` korundu) |
| `name` | İngilizce bisiklet parçaları için Türkçe karşılıklar (40 donanım dışı ürün; pul/somun/cıvata/nipple hariç) | Çeviri / eşleme |
| `valid_until` | `bugün + 45 gün` | Göreli tarih (üretildi; `--refresh-quotes` ile yenilenebilir) |
| `daily_burn_rate` (`stock_movements`) | Son 14 gün; sağlıklı ürünlerde teslim süresine göre (`inv / (min_lead * 2.5)`), demo ürünlerinde `10-12 adet/gün`, `PA-187B` için `5 adet/gün` | Demo varsayımı |
| `reorder_point` | Sağlıklı: `daily_burn * min_lead`; demo kritik: `daily_burn * (slow_lead + 1)` | Demo varsayımı |
| `target_stock` | Her üründe `target_stock - current_stock >= moq` şartını sağlar (`MOQ = 100 / 20`) | Demo varsayımı |
| `unit_budget_limit` | Sağlıklı ve 6 demo trade-off ürününde en yüksek aday TRY birim fiyatının `%112–%115`'i (hızlı seçenek bütçe içi kalır); `PA-187B` (`AB-PRD-036`) için en düşük teklifin `%85`'i (dürüst bütçe aşımı engeli) | Demo varsayımı |
| `supplier_name` | Kurgusal Türkçe firma adları (aşağıdaki eşleme tablosu) | Kurgusal |

## 5. Demo İçin Değiştirilen Ucuz-Yavaş / Pahalı-Hızlı Teklifler
Aşağıdaki 6 kritik üründe hem ucuz-yavaş hem pahalı-hızlı seçenek 1. tur teslimat sınırında (`<= 10 gün`)
karşılaştırılsın diye teslim süresi (ve fiyatı eşit olanlarda hızlı tedarikçi fiyatı) açıkça demo varsayımı olarak düzenlendi.
Ayrıca 7. kritik ürün olan **`Kadro Boyası — Siyah` (`PA-187B` / `AB-PRD-036`)** için ham teslim süresi (16–17 gün) ve stok (47 adet) korunmuş, ancak `unit_budget_limit` değeri en düşük teklifin `%85`'ine çekilerek tüm tekliflerin bütçe dışı kaldığı dürüst engelleme senaryosu oluşturulmuştur (bkz. `DEMO_SENARYOSU.md`).
Bu şirkete ait 12 kurgusal Türkçe sözleşme, mevcut testlerin kullandığı 11 temel maddeye dokunmadan `data/contracts/anadolu/` alt klasöründe tutulur.

| Ürün | SKU | Tedarikçi | Orijinal USD | Demo USD | Demo TRY | Orijinal Gün | Demo Gün |
|---|---|---|---:|---:|---:|---:|---:|
| Ayna Dişlisi | `CR-7833` | Boğaziçi Dişli Sanayi Ltd. | 24.21 | 24.21 | 1248.01 | 17 | 9 |
| Ayna Dişlisi | `CR-7833` | Uydu Bisiklet Bileşen A.Ş. | 25.11 | 25.11 | 1294.40 | 17 | 7 |
| Ayna Dişlisi | `CR-7833` | Anadolu Aktarma Sistemleri A.Ş. | 27.33 | 27.33 | 1408.84 | 19 | 5 |
| Üst Seri Aynakol Kolu | `CA-7457` | Trakya Krank ve Dişli A.Ş. | 43.87 | 43.87 | 2261.46 | 17 | 10 |
| Üst Seri Aynakol Kolu | `CA-7457` | Batı Kavşak Krank A.Ş. | 44.21 | 44.21 | 2278.99 | 19 | 8 |
| Üst Seri Aynakol Kolu | `CA-7457` | Vizyon Mekanik Parça A.Ş. | 46.27 | 46.27 | 2385.18 | 19 | 5 |
| Üst Seri Dağ Bisikleti Lastiği | `TI-M823` | Ege Lastik ve Kauçuk A.Ş. | 40.49 | 40.49 | 2087.23 | 19 | 9 |
| Üst Seri Dağ Bisikleti Lastiği | `TI-M823` | Spor Fan Lastik Ltd. | 40.99 | 44.13 | 2274.87 | 19 | 5 |
| Üst Seri Yol Jant Çemberi | `RM-R800` | Elektronik Bisiklet Tedarik A.Ş. | 33.31 | 33.31 | 1717.10 | 15 | 9 |
| Üst Seri Yol Jant Çemberi | `RM-R800` | Atlas Jant Sanayi Ltd. | 35.32 | 35.32 | 1820.72 | 17 | 5 |
| Üst Seri Dağ Bisikleti Selesi | `SE-M940` | Başkent Sele Sanayi A.Ş. | 38.99 | 38.99 | 2009.90 | 17 | 9 |
| Üst Seri Dağ Bisikleti Selesi | `SE-M940` | Hibrit Sele Merkezi Ltd. | 38.99 | 42.11 | 2170.74 | 18 | 5 |
| Orta Seri Dağ Bisikleti Pedalı | `PD-M340` | Çelik Pedal İmalat A.Ş. | 45.99 | 45.99 | 2370.75 | 15 | 9 |
| Orta Seri Dağ Bisikleti Pedalı | `PD-M340` | Yeşilvadi Pedal Sanayi Ltd. | 45.99 | 49.67 | 2560.45 | 18 | 5 |

## 6. Orijinal → Kurgusal Tedarikçi Eşleme Tablosu
| Kod | AdventureWorks ID | Orijinal Firma Adı | Kurgusal Türkçe Ad | Teslim Alınan | Reddedilen | Red (%) | Puan |
|---|---:|---|---|---:|---:|---:|---:|
| `AB-SUP-1498` | 1498 | Trikes, Inc. | Ege Lastik ve Kauçuk A.Ş. | 54,400 | 603 | 1.11% | 4.60 |
| `AB-SUP-1506` | 1506 | Greenwood Athletic Company | Yeşilvadi Pedal Sanayi Ltd. | 55,555 | 2,830 | 5.09% | 3.15 |
| `AB-SUP-1514` | 1514 | Training Systems | Anadolu Aktarma Sistemleri A.Ş. | 2,712 | 12 | 0.44% | 4.84 |
| `AB-SUP-1516` | 1516 | Gardner Touring Cycles | Bursa Gidon Aksesuar Ltd. | 6,060 | 195 | 3.22% | 3.83 |
| `AB-SUP-1526` | 1526 | International Bicycles | Uluslararası Jant Tedarik A.Ş. | 55,501 | 1,867 | 3.36% | 3.78 |
| `AB-SUP-1530` | 1530 | Comfort Road Bicycles | Konfor Yol Ekipmanları Ltd. | 55,473 | 1,812 | 3.27% | 3.81 |
| `AB-SUP-1538` | 1538 | Vista Road Bikes | Vadi Bisiklet Lastik A.Ş. | 54,564 | 1,922 | 3.52% | 3.72 |
| `AB-SUP-1542` | 1542 | Hill's Bicycle Service | Tepe Sele ve Döşeme Ltd. | 55,555 | 1,813 | 3.26% | 3.81 |
| `AB-SUP-1544` | 1544 | Circuit Cycles | Devre Vites Sistemleri A.Ş. | 68,646 | 1,702 | 2.48% | 4.10 |
| `AB-SUP-1556` | 1556 | West Junction Cycles | Batı Kavşak Krank A.Ş. | 27,172 | 1,042 | 3.83% | 3.61 |
| `AB-SUP-1570` | 1570 | First Rate Bicycles | Birinci Sınıf Bisiklet Ltd. | 66,941 | 1,785 | 2.67% | 4.03 |
| `AB-SUP-1572` | 1572 | National Bike Association | Ulusal Bisiklet Aksesuar A.Ş. | 5,940 | 198 | 3.33% | 3.79 |
| `AB-SUP-1578` | 1578 | Vision Cycles, Inc. | Vizyon Mekanik Parça A.Ş. | 65,482 | 3,049 | 4.66% | 3.31 |
| `AB-SUP-1584` | 1584 | Trey Research | İzmir Endüstriyel Boya A.Ş. | 9,552 | 321 | 3.36% | 3.78 |
| `AB-SUP-1586` | 1586 | Mitchell Sports | Marmara Spor Donanım Ltd. | 54,537 | 2,885 | 5.29% | 3.08 |
| `AB-SUP-1588` | 1588 | Signature Cycles | İmza Yol Lastik A.Ş. | 54,455 | 2,940 | 5.40% | 3.04 |
| `AB-SUP-1602` | 1602 | Beaumont Bikes | Boğaziçi Dişli Sanayi Ltd. | 2,631 | 6 | 0.23% | 4.92 |
| `AB-SUP-1604` | 1604 | Bike Satellite Inc. | Uydu Bisiklet Bileşen A.Ş. | 2,838 | 0 | 0.00% | 5.00 |
| `AB-SUP-1610` | 1610 | Hybrid Bicycle Center | Hibrit Sele Merkezi Ltd. | 27,640 | 410 | 1.48% | 4.46 |
| `AB-SUP-1624` | 1624 | Competition Bike Training Systems | Rekabet Jant İmalat A.Ş. | 55,528 | 1,840 | 3.31% | 3.80 |
| `AB-SUP-1632` | 1632 | Sport Fan Co. | Spor Fan Lastik Ltd. | 63,914 | 1,812 | 2.84% | 3.97 |
| `AB-SUP-1646` | 1646 | Electronic Bike Repair & Supplies | Elektronik Bisiklet Tedarik A.Ş. | 66,500 | 712 | 1.07% | 4.61 |
| `AB-SUP-1652` | 1652 | Victory Bikes | Zafer Lastik ve Jant A.Ş. | 78,737 | 1,839 | 2.34% | 4.15 |
| `AB-SUP-1654` | 1654 | American Bikes | Atlas Jant Sanayi Ltd. | 27,722 | 1,042 | 3.76% | 3.63 |
| `AB-SUP-1658` | 1658 | Crowley Sport | Çelik Pedal İmalat A.Ş. | 55,637 | 2,967 | 5.33% | 3.06 |
| `AB-SUP-1664` | 1664 | Anderson's Custom Bikes | Özgün Jant Atölyesi Ltd. | 27,558 | 1,510 | 5.48% | 3.01 |
| `AB-SUP-1672` | 1672 | Expert Bike Co | Uzman Sele Üretim A.Ş. | 33,435 | 175 | 0.52% | 4.81 |
| `AB-SUP-1678` | 1678 | Proseware, Inc. | Trakya Krank ve Dişli A.Ş. | 65,564 | 2,994 | 4.57% | 3.34 |
| `AB-SUP-1680` | 1680 | Jackson Authority | Akdeniz Pedal Sistemleri A.Ş. | 65,482 | 1,812 | 2.77% | 3.99 |
| `AB-SUP-1682` | 1682 | Premier Sport, Inc. | Öncü Spor Ekipmanları A.Ş. | 27,090 | 1,428 | 5.27% | 3.08 |
| `AB-SUP-1684` | 1684 | Professional Athletic Consultants | Profesyonel Yol Lastik A.Ş. | 77,582 | 794 | 1.02% | 4.63 |
| `AB-SUP-1692` | 1692 | Carlson Specialties | Marmara Boya ve Kaplama Ltd. | 9,258 | 333 | 3.60% | 3.69 |
| `AB-SUP-1694` | 1694 | Compete, Inc. | Rota Vites Grubu Ltd. | 68,205 | 1,730 | 2.54% | 4.08 |
| `AB-SUP-1696` | 1696 | Chicago City Saddles | Başkent Sele Sanayi A.Ş. | 97,823 | 1,757 | 1.80% | 4.35 |

## 7. Yeniden Çalıştırma ve Teklif Yenileme
- İçe aktarım (tekrarlanabilir, diğer şirketlere dokunmaz):
  ```powershell
  .\.venv\Scripts\python.exe -m src.db.import_adventureworks
  ```
- Farklı veritabanı kopyasına aktarım:
  ```powershell
  .\.venv\Scripts\python.exe -m src.db.import_adventureworks --db yol\kopya.db
  ```
- Prova arası sıfırlama (yedek alır; yalnızca `tenant_anadolu` katalog/sipariş/talep/geçmiş sıfırlanır, kullanıcılar korunur):
  ```powershell
  .\.venv\Scripts\python.exe -m src.db.import_adventureworks --reset-demo
  ```
- Demo öncesi teklif geçerlilik tarihlerini (`valid_until`) yenileme (stok ve siparişlere dokunmadan):
  ```powershell
  .\.venv\Scripts\python.exe -m src.db.seed --refresh-quotes
  ```
