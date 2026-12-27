# ==============================================================================
# ADVENTUREWORKS DEMO VERİ İÇE AKTARICISI (import_adventureworks.py)
# Amacı:
# - Microsoft AdventureWorks (MIT lisansı) ham TSV (.csv) dosyalarından
#   kurgusal "Anadolu Bisiklet A.Ş." (tenant_anadolu) şirketini oluşturmak.
# - Diğer şirketlere (tenant_alpha, tenant_beta vb.) ASLA dokunmamak ve
#   tekrar çalıştırıldığında aynı sonucu (idempotent) üretmek.
# - Üretilen / değiştirilen her demo varsayımını tek yerde ve açıkça belgelemek.
#
# Kısa Python Rehberi:
# - dict (sözlük): Anahtar -> değer eşleştirmesi tutar (ör. İngilizce -> Türkçe ad).
# - list (liste): Sıralı eleman dizisi tutar.
# - def fonksiyon_adi(...): Tekrar kullanılabilir işlem bloğu tanımlar.
# - defaultdict: Olmayan anahtara ilk erişimde otomatik varsayılan değer üretir.
# - Path: İşletim sisteminden bağımsız dosya/klasör yolu sınıfıdır.
# ==============================================================================

import argparse
import json
import shutil
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from src.config.settings import get_settings
from src.db.repository import SQLiteRepository

TENANT_ID = "tenant_anadolu"
TENANT_NAME = "Anadolu Bisiklet A.Ş."

# Tek merkezi döviz kuru ayarı — resmi TCMB Gösterge Niteliğinde Kur:
# Tarih: 25.12.2026 | Bülten: 2026/244 | Kaynak: https://www.tcmb.gov.tr/kurlar/today.xml
# USD Döviz Alış: 51.4565 TL | USD Döviz Satış: 51.5492 TL
USD_TO_TRY_RATE: float = 51.5492
USD_TO_TRY_DATE: str = "25.12.2026"
USD_TO_TRY_BULLETIN: str = "2026/244"
USD_TO_TRY_SOURCE: str = "TCMB Gösterge Niteliğinde USD Döviz Satış Kuru"

QUOTE_VALIDITY_DAYS: int = 45
DEFAULT_RELIABILITY_FALLBACK: float = 4.0

# Donanım/hırdavat (pul, somun, cıvata, jant tel başlığı vb.) dışındaki 40 bisiklet parçası
# AdventureWorks ProductNumber -> Türkçe ürün adı
PRODUCT_NAME_TR: dict[str, str] = {
    "CR-7833": "Ayna Dişlisi",
    "CA-7457": "Üst Seri Aynakol Kolu",
    "TI-M823": "Üst Seri Dağ Bisikleti Lastiği",
    "RM-R800": "Üst Seri Yol Jant Çemberi",
    "SE-M940": "Üst Seri Dağ Bisikleti Selesi",
    "PD-M340": "Orta Seri Dağ Bisikleti Pedalı",
    "FC-3982": "Ön Vites Aktarıcı Kafesi",
    "FL-2301": "Ön Vites Aktarıcı Bağlantı Kolu",
    "RC-0291": "Arka Vites Aktarıcı Kafesi",
    "SE-R995": "Üst Seri Yol Bisikleti Selesi",
    "SE-T924": "Üst Seri Tur Bisikleti Selesi",
    "SE-M236": "Standart Dağ Bisikleti Selesi",
    "SE-R581": "Standart Yol Bisikleti Selesi",
    "SE-T312": "Standart Tur Bisikleti Selesi",
    "SE-M798": "Orta Seri Dağ Bisikleti Selesi",
    "SE-R908": "Orta Seri Yol Bisikleti Selesi",
    "SE-T762": "Orta Seri Tur Bisikleti Selesi",
    "TI-R982": "Üst Seri Yol Bisikleti Lastiği",
    "TI-M267": "Standart Dağ Bisikleti Lastiği",
    "TI-R092": "Standart Yol Bisikleti Lastiği",
    "TI-M602": "Orta Seri Dağ Bisikleti Lastiği",
    "TI-R628": "Orta Seri Yol Bisikleti Lastiği",
    "TI-T723": "Tur Bisikleti Lastiği",
    "RM-M464": "Standart Dağ Jant Çemberi",
    "RM-M692": "Orta Seri Dağ Jant Çemberi",
    "RM-R436": "Standart Yol Jant Çemberi",
    "RM-R600": "Orta Seri Yol Jant Çemberi",
    "RM-T801": "Tur Bisikleti Jant Çemberi",
    "CA-5965": "Standart Aynakol Kolu",
    "CA-6738": "Orta Seri Aynakol Kolu",
    "GT-0820": "Standart Gidon Bandı",
    "GT-1209": "Orta Seri Gidon Bandı",
    "PD-M282": "Standart Dağ Bisikleti Pedalı",
    "PD-R347": "Standart Yol Bisikleti Pedalı",
    "PD-R563": "Orta Seri Yol Bisikleti Pedalı",
    "PA-187B": "Kadro Boyası — Siyah",
    "PA-632U": "Kadro Boyası — Mavi",
    "PA-361R": "Kadro Boyası — Kırmızı",
    "PA-529S": "Kadro Boyası — Gümüş",
    "PA-823Y": "Kadro Boyası — Sarı",
}

# İlk 6 ürün demo için "ucuz ama geç / pahalı ama hızlı" seçimi sunar.
# Teslim süreleri iş akışının 1. tur sınırı (<=10 gün) içinde tutulur; böylece
# onay kurallarına dokunmadan iki seçenek de karşılaştırma kartında görünür.
DEMO_TRADEOFF_CONFIG: dict[str, dict] = {
    "CR-7833": {"daily_burn": 10, "current_stock": 70, "fast_lead": 5, "mid_lead": 7, "slow_lead": 9, "fast_price_bump": 1.00},
    "CA-7457": {"daily_burn": 12, "current_stock": 90, "fast_lead": 5, "mid_lead": 8, "slow_lead": 10, "fast_price_bump": 1.00},
    "TI-M823": {"daily_burn": 12, "current_stock": 84, "fast_lead": 5, "mid_lead": 7, "slow_lead": 9, "fast_price_bump": 1.09},
    "RM-R800": {"daily_burn": 12, "current_stock": 84, "fast_lead": 5, "mid_lead": 7, "slow_lead": 9, "fast_price_bump": 1.06},
    "SE-M940": {"daily_burn": 12, "current_stock": 84, "fast_lead": 5, "mid_lead": 7, "slow_lead": 9, "fast_price_bump": 1.08},
    "PD-M340": {"daily_burn": 12, "current_stock": 84, "fast_lead": 5, "mid_lead": 7, "slow_lead": 9, "fast_price_bump": 1.08},
}

# Ham AdventureWorks teslim süresi (16-17 gün) ve stoğu (47 adet) korunan 7. kritik ürün
RAW_CRITICAL_SKU = "PA-187B"

# Orijinal AdventureWorks tedarikçi ID -> Kurgusal Türkçe tedarikçi adı eşlemesi
VENDOR_NAME_TR: dict[str, str] = {
    "1498": "Ege Lastik ve Kauçuk A.Ş.",
    "1506": "Yeşilvadi Pedal Sanayi Ltd.",
    "1514": "Anadolu Aktarma Sistemleri A.Ş.",
    "1516": "Bursa Gidon Aksesuar Ltd.",
    "1526": "Uluslararası Jant Tedarik A.Ş.",
    "1530": "Konfor Yol Ekipmanları Ltd.",
    "1538": "Vadi Bisiklet Lastik A.Ş.",
    "1542": "Tepe Sele ve Döşeme Ltd.",
    "1544": "Devre Vites Sistemleri A.Ş.",
    "1548": "Tüketici Bisiklet Parça Ltd.",
    "1556": "Batı Kavşak Krank A.Ş.",
    "1570": "Birinci Sınıf Bisiklet Ltd.",
    "1572": "Ulusal Bisiklet Aksesuar A.Ş.",
    "1578": "Vizyon Mekanik Parça A.Ş.",
    "1584": "İzmir Endüstriyel Boya A.Ş.",
    "1586": "Marmara Spor Donanım Ltd.",
    "1588": "İmza Yol Lastik A.Ş.",
    "1592": "Kuzey Tel ve Jant Ltd.",
    "1602": "Boğaziçi Dişli Sanayi Ltd.",
    "1604": "Uydu Bisiklet Bileşen A.Ş.",
    "1610": "Hibrit Sele Merkezi Ltd.",
    "1624": "Rekabet Jant İmalat A.Ş.",
    "1632": "Spor Fan Lastik Ltd.",
    "1646": "Elektronik Bisiklet Tedarik A.Ş.",
    "1652": "Zafer Lastik ve Jant A.Ş.",
    "1654": "Atlas Jant Sanayi Ltd.",
    "1658": "Çelik Pedal İmalat A.Ş.",
    "1662": "Kuzey Tur Bisiklet Ltd.",
    "1664": "Özgün Jant Atölyesi Ltd.",
    "1672": "Uzman Sele Üretim A.Ş.",
    "1678": "Trakya Krank ve Dişli A.Ş.",
    "1680": "Akdeniz Pedal Sistemleri A.Ş.",
    "1682": "Öncü Spor Ekipmanları A.Ş.",
    "1684": "Profesyonel Yol Lastik A.Ş.",
    "1692": "Marmara Boya ve Kaplama Ltd.",
    "1694": "Rota Vites Grubu Ltd.",
    "1696": "Başkent Sele Sanayi A.Ş.",
}


def _read_tsv(path: Path) -> list[list[str]]:
    """UTF-8, başlıksız ve tab-ayrımlı (.csv) AdventureWorks dosyasını satır listesi olarak okur."""
    raw = path.read_bytes().decode("utf-8-sig")
    return [line.split("\t") for line in raw.splitlines() if line.strip()]


def compute_reliability_score(total_received: float, total_rejected: float) -> float:
    """
    Gerçek PurchaseOrderDetail red oranını [0%, 5.5%] aralığından [5.00, 3.00]
    puan aralığına doğrusal ölçekler. Sıralama korunur; farklar net görünür.
    Hiç teslim alma kaydı yoksa varsayılan 4.00 döner.
    """
    if total_received <= 0:
        return DEFAULT_RELIABILITY_FALLBACK
    rej_rate = total_rejected / total_received
    scaled = 5.0 - 2.0 * (rej_rate / 0.055)
    return round(max(3.0, min(5.0, scaled)), 2)


def import_adventureworks_data(
    repo: SQLiteRepository,
    data_dir: str = "data/adventureworks",
    usd_to_try_rate: Optional[float] = None,
    reset_demo: bool = False,
) -> dict:
    """
    AdventureWorks ham verilerini okuyarak yalnızca 'tenant_anadolu' şirketini
    veritabanına idempotent olarak yükler. Mevcut şirketlere dokunmaz.
    Sipariş veya iş akışı varsa normal import durdurulur; prova sıfırlaması için
    açıkça reset_demo=True (--reset-demo) verilmelidir.
    """
    rate = float(usd_to_try_rate if usd_to_try_rate is not None else USD_TO_TRY_RATE)
    if rate <= 0:
        raise ValueError("Döviz kuru sıfırdan büyük olmalıdır.")

    repo.init_schema()
    backup_path: Optional[str] = None
    # Güvenlik: Sipariş/talep kaydı varken stokların sessizce ezilmesini engelle
    check_conn = repo._connect()
    try:
        po_cnt = int(
            check_conn.execute(
                "SELECT COUNT(*) FROM purchase_orders WHERE tenant_id = ?", (TENANT_ID,)
            ).fetchone()[0]
        )
        ws_cnt = int(
            check_conn.execute(
                "SELECT COUNT(*) FROM workflow_sessions WHERE tenant_id = ?", (TENANT_ID,)
            ).fetchone()[0]
        )
    finally:
        repo._close_if_needed(check_conn)

    if (po_cnt > 0 or ws_cnt > 0) and not reset_demo:
        raise ValueError(
            "Anadolu Bisiklet A.Ş. (tenant_anadolu) için mevcut sipariş veya talep kayıtları "
            "bulunduğu için içe aktarım durduruldu; hiçbir veri değiştirilmedi. Prova arasında "
            "başlangıç durumuna dönmek için '--reset-demo' seçeneğini kullanın."
        )

    if reset_demo and repo.db_path != ":memory:" and Path(repo.db_path).exists():
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_file = Path(f"{repo.db_path}.backup_anadolu_reset_{ts}")
        shutil.copy2(repo.db_path, backup_file)
        backup_path = str(backup_file)

    base = Path(data_dir)
    prod_rows = _read_tsv(base / "Product.csv")
    vend_rows = _read_tsv(base / "Vendor.csv")
    pv_rows = _read_tsv(base / "ProductVendor.csv")
    inv_rows = _read_tsv(base / "ProductInventory.csv")
    poh_rows = _read_tsv(base / "PurchaseOrderHeader.csv")
    pod_rows = _read_tsv(base / "PurchaseOrderDetail.csv")

    prod_by_sku = {r[2]: r for r in prod_rows}
    vend_by_id = {r[0]: r for r in vend_rows}
    poh_vendor = {r[0]: r[4] for r in poh_rows}

    inv_totals: dict[str, int] = defaultdict(int)
    for r in inv_rows:
        inv_totals[r[0]] += int(r[4])

    vendor_stats: dict[str, dict[str, float]] = defaultdict(lambda: {"received": 0.0, "rejected": 0.0})
    for r in pod_rows:
        vid = poh_vendor.get(r[0])
        if vid is not None:
            vendor_stats[vid]["received"] += float(r[7])
            vendor_stats[vid]["rejected"] += float(r[8])

    pv_by_prod: dict[str, list[list[str]]] = defaultdict(list)
    for r in pv_rows:
        pv_by_prod[r[0]].append(r)

    repo.init_schema()
    today = datetime.now(timezone.utc)
    now_iso = today.isoformat()
    valid_until = (today + timedelta(days=QUOTE_VALIDITY_DAYS)).strftime("%Y-%m-%d")

    products_to_insert: list[tuple] = []
    movements_to_insert: list[tuple] = []
    quotes_to_insert: list[tuple] = []
    used_vendor_ids: set[str] = set()
    adjustments_log: list[dict] = []

    ordered_skus = list(PRODUCT_NAME_TR.keys())
    for idx, sku in enumerate(ordered_skus, start=1):
        pr = prod_by_sku[sku]
        aw_pid = pr[0]
        pvs = sorted(pv_by_prod[aw_pid], key=lambda x: (float(x[3]), int(x[2]), int(x[1])))
        if len(pvs) not in (2, 3):
            raise ValueError(f"{sku} için beklenen 2-3 tedarikçi yerine {len(pvs)} bulundu.")

        product_id = f"AB-PRD-{idx:03d}"
        name_tr = PRODUCT_NAME_TR[sku]
        raw_inv = max(1, inv_totals[aw_pid])
        max_moq = max(int(pv[6]) for pv in pvs)

        # Teklifleri oluştur (demo trade-off ürünleri için açıkça kaydedilmiş düzeltme)
        product_quotes: list[dict] = []
        if sku in DEMO_TRADEOFF_CONFIG:
            cfg = DEMO_TRADEOFF_CONFIG[sku]
            cheapest_usd = float(pvs[0][3])
            for q_pos, pv in enumerate(pvs):
                vid = pv[1]
                orig_usd = float(pv[3])
                orig_lead = int(pv[2])
                moq = int(pv[6])
                if q_pos == 0:
                    adj_usd = orig_usd
                    adj_lead = int(cfg["slow_lead"])
                elif q_pos == len(pvs) - 1:
                    adj_usd = max(orig_usd, round(cheapest_usd * float(cfg["fast_price_bump"]), 2))
                    adj_lead = int(cfg["fast_lead"])
                else:
                    adj_usd = orig_usd
                    adj_lead = int(cfg["mid_lead"])
                try_price = round(adj_usd * rate, 2)
                product_quotes.append(
                    {
                        "vid": vid,
                        "orig_usd": orig_usd,
                        "adj_usd": adj_usd,
                        "try_price": try_price,
                        "orig_lead": orig_lead,
                        "adj_lead": adj_lead,
                        "moq": moq,
                    }
                )
                adjustments_log.append(
                    {
                        "product_id": product_id,
                        "sku": sku,
                        "name_tr": name_tr,
                        "supplier_id": f"AB-SUP-{vid}",
                        "supplier_name": VENDOR_NAME_TR[vid],
                        "orig_usd": orig_usd,
                        "adj_usd": adj_usd,
                        "try_price": try_price,
                        "orig_lead": orig_lead,
                        "adj_lead": adj_lead,
                    }
                )
            daily_burn = int(cfg["daily_burn"])
            current_stock = int(cfg["current_stock"])
            reorder_point = daily_burn * (int(cfg["slow_lead"]) + 1)
            target_stock = max(current_stock + max_moq + 20, 200)
            max_try = max(q["try_price"] for q in product_quotes)
            # Hızlı seçenek KDV dahil bütçe sınırının kesinlikle içinde kalır
            unit_budget_limit = round(max_try * 1.12, 2)
        elif sku == RAW_CRITICAL_SKU:
            for pv in pvs:
                vid = pv[1]
                orig_usd = float(pv[3])
                product_quotes.append(
                    {
                        "vid": vid,
                        "orig_usd": orig_usd,
                        "adj_usd": orig_usd,
                        "try_price": round(orig_usd * rate, 2),
                        "orig_lead": int(pv[2]),
                        "adj_lead": int(pv[2]),
                        "moq": int(pv[6]),
                    }
                )
            daily_burn = 5
            current_stock = raw_inv
            min_lead = min(q["adj_lead"] for q in product_quotes)
            reorder_point = daily_burn * min_lead
            target_stock = max(current_stock + max_moq + 100, 180)
            min_try = min(q["try_price"] for q in product_quotes)
            # Demo varsayımı: tüm tekliflerin bütçe dışı kaldığı dürüst engelleme örneği
            unit_budget_limit = round(min_try * 0.85, 2)
        else:
            for pv in pvs:
                vid = pv[1]
                orig_usd = float(pv[3])
                product_quotes.append(
                    {
                        "vid": vid,
                        "orig_usd": orig_usd,
                        "adj_usd": orig_usd,
                        "try_price": round(orig_usd * rate, 2),
                        "orig_lead": int(pv[2]),
                        "adj_lead": int(pv[2]),
                        "moq": int(pv[6]),
                    }
                )
            min_lead = min(q["adj_lead"] for q in product_quotes)
            current_stock = raw_inv
            daily_burn = max(1, min(15, round(current_stock / (min_lead * 2.5))))
            reorder_point = daily_burn * min_lead
            if current_stock <= reorder_point:
                daily_burn = max(1, (current_stock - 1) // max(1, min_lead))
                reorder_point = min(max(1, current_stock - 5), daily_burn * min_lead)
            target_stock = max(current_stock + max_moq, int(daily_burn * min_lead * 2.5))
            max_try = max(q["try_price"] for q in product_quotes)
            unit_budget_limit = round(max_try * 1.15, 2)

        products_to_insert.append(
            (
                TENANT_ID,
                product_id,
                name_tr,
                sku,
                current_stock,
                reorder_point,
                target_stock,
                "adet",
                unit_budget_limit,
            )
        )
        for day_offset in range(14, 0, -1):
            day_str = (today - timedelta(days=day_offset)).strftime("%Y-%m-%d")
            movements_to_insert.append(
                (TENANT_ID, product_id, day_str, -daily_burn, "uretim_tuketimi")
            )
        for q in product_quotes:
            used_vendor_ids.add(q["vid"])
            quotes_to_insert.append(
                (
                    TENANT_ID,
                    f"AB-SUP-{q['vid']}",
                    product_id,
                    q["try_price"],
                    "TRY",
                    q["adj_lead"],
                    q["moq"],
                    valid_until,
                )
            )

    suppliers_to_insert = []
    vendor_mapping_doc = []
    for vid in sorted(used_vendor_ids, key=int):
        st = vendor_stats[vid]
        rec_qty = st["received"]
        rej_qty = st["rejected"]
        rel = compute_reliability_score(rec_qty, rej_qty)
        sup_name = VENDOR_NAME_TR[vid]
        orig_name = vend_by_id[vid][2]
        suppliers_to_insert.append((TENANT_ID, f"AB-SUP-{vid}", sup_name, rel))
        vendor_mapping_doc.append(
            {
                "supplier_id": f"AB-SUP-{vid}",
                "vendor_id": vid,
                "original_name": orig_name,
                "turkish_name": sup_name,
                "received_qty": int(rec_qty),
                "rejected_qty": int(rej_qty),
                "rejection_rate_pct": round((rej_qty / rec_qty) * 100, 2) if rec_qty > 0 else None,
                "reliability_score": rel,
            }
        )

    conn = repo._connect()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO tenants (tenant_id, name, created_at) VALUES (?, ?, ?)",
                (TENANT_ID, TENANT_NAME, now_iso),
            )
            # reset_demo=True iken sipariş/talep/geçmiş de temizlenir; kullanıcılar (users) korunur
            if reset_demo:
                for tbl in ("audit_events", "workflow_sessions", "purchase_orders"):
                    conn.execute(f"DELETE FROM {tbl} WHERE tenant_id = ?", (TENANT_ID,))
            # Yalnızca tenant_anadolu katalog verilerini yenile; diğer şirketlere dokunma
            for tbl in ("stock_movements", "supplier_quotes", "suppliers", "products"):
                conn.execute(f"DELETE FROM {tbl} WHERE tenant_id = ?", (TENANT_ID,))
            conn.executemany(
                """
                INSERT INTO products (
                    tenant_id, product_id, name, sku, current_stock,
                    reorder_point, target_stock, unit, unit_budget_limit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                products_to_insert,
            )
            conn.executemany(
                """
                INSERT INTO stock_movements (tenant_id, product_id, movement_date, quantity_change, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                movements_to_insert,
            )
            conn.executemany(
                """
                INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score)
                VALUES (?, ?, ?, ?)
                """,
                suppliers_to_insert,
            )
            conn.executemany(
                """
                INSERT INTO supplier_quotes (
                    tenant_id, supplier_id, product_id, unit_price,
                    currency, lead_time_days, moq, valid_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                quotes_to_insert,
            )
    finally:
        repo._close_if_needed(conn)

    # Prova sıfırlamasında yalnızca tenant_anadolu LangGraph checkpoint kayıtlarını temizle
    if reset_demo and repo.db_path != ":memory:":
        cp_path = Path(repo.db_path).with_name(f"{Path(repo.db_path).stem}_checkpoints.db")
        if cp_path.exists():
            cp_conn = sqlite3.connect(str(cp_path))
            try:
                with cp_conn:
                    tables = {
                        r[0] for r in cp_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        ).fetchall()
                    }
                    for tbl in ("checkpoints", "writes", "checkpoint_writes"):
                        if tbl in tables:
                            cp_conn.execute(
                                f"DELETE FROM {tbl} WHERE thread_id LIKE ?",
                                (f"{TENANT_ID}:%",),
                            )
            finally:
                cp_conn.close()

    return {
        "tenant_id": TENANT_ID,
        "tenant_name": TENANT_NAME,
        "usd_to_try_rate": rate,
        "usd_to_try_date": USD_TO_TRY_DATE,
        "valid_until": valid_until,
        "backup_path": backup_path,
        "products": len(products_to_insert),
        "suppliers": len(suppliers_to_insert),
        "quotes": len(quotes_to_insert),
        "movements": len(movements_to_insert),
        "adjustments": adjustments_log,
        "vendor_mapping": vendor_mapping_doc,
    }


def write_data_source_doc(summary: dict, data_dir: str = "data/adventureworks") -> Path:
    """Kaynak lisans, SHA-256, kur, formüller, değişen değerler ve tedarikçi eşlemesini Markdown olarak yazar."""
    base = Path(data_dir)
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    lines = [
        "# Anadolu Bisiklet A.Ş. — Veri Kaynağı ve Demo Varsayımları",
        "",
        "Bu belge, kurgusal **`Anadolu Bisiklet A.Ş.`** (`tenant_anadolu`) şirketinin verilerinin",
        "hangi bölümünün gerçek açık kaynaktan (**Microsoft AdventureWorks — MIT Lisansı**) geldiğini",
        "ve hangi alanların demo amacıyla üretildiğini veya değiştirildiğini açıkça belirtir.",
        "",
        "## 1. Kaynak ve Lisans",
        f"- **Depo:** `{manifest['repository']}`",
        f"- **Sabit Commit (SHA):** `{manifest['pinned_commit']}` (`{manifest['commit_date']}`)",
        "- **Lisans:** MIT License (tam metin: [LICENSE](./LICENSE))",
        "- **Biçim (doğrulandı):** UTF-8 (BOM yok), tab-ayrımlı (`\\t`), başlık satırsız `.csv`",
        "",
        "| Dosya | Bayt | Satır | SHA-256 |",
        "|---|---:|---:|---|",
    ]
    for f in manifest["files"]:
        lines.append(f"| `{f['name']}` | {f['bytes']:,} | {f['lines']:,} | `{f['sha256']}` |")
    lines += [
        "",
        f"**Toplam boyut:** {manifest['total_bytes']:,} bayt ({manifest['total_bytes']/1024/1024:.2f} MB)",
        "",
        "## 2. Döviz Kuru (Tek Ayar)",
        f"- **Ayar:** `src/db/import_adventureworks.py` içindeki `USD_TO_TRY_RATE = {USD_TO_TRY_RATE}` (`--usd-to-try` ile değiştirilebilir)",
        f"- **Kaynak:** {USD_TO_TRY_SOURCE} (resmi TCMB `today.xml`)",
        f"- **Kur Tarihi:** `{USD_TO_TRY_DATE}` (Bülten `{USD_TO_TRY_BULLETIN}`)",
        "- **Not:** Canlı kur API'si kullanılmaz; USD alış kuru `51.4565 TL`, döviz satış kuru `51.5492 TL` olarak alınmıştır.",
        "",
        "## 3. Tedarikçi Güvenilirlik Formülü (`3.00–5.00`)",
        "Ham AdventureWorks `PurchaseOrderDetail` satırlarındaki `RejectedQty / ReceivedQty` red oranları",
        "`0.00% – 5.48%` aralığına sıkıştığı için tedarikçi sıralaması korunarak `[5.00, 3.00]` aralığına doğrusal ölçeklendi:",
        "",
        "```text",
        "reliability_score = round(clamp(5.0 - 2.0 * (rejected_qty / received_qty) / 0.055, 3.0, 5.0), 2)",
        "```",
        "",
        f"- Hiç teslim alma (`ReceivedQty = 0`) kaydı olmayan tedarikçi için varsayılan: **`{DEFAULT_RELIABILITY_FALLBACK}`**",
        "",
        "## 4. Üretilen / Varsayılan Alanlar",
        "| Alan | Kural | Durum |",
        "|---|---|---|",
        "| `product_id` | `AB-PRD-001` .. `AB-PRD-040` | Üretildi (`sku` alanında AdventureWorks `ProductNumber` korundu) |",
        "| `name` | İngilizce bisiklet parçaları için Türkçe karşılıklar (40 donanım dışı ürün; pul/somun/cıvata/nipple hariç) | Çeviri / eşleme |",
        "| `valid_until` | `bugün + 45 gün` | Göreli tarih (üretildi; `--refresh-quotes` ile yenilenebilir) |",
        "| `daily_burn_rate` (`stock_movements`) | Son 14 gün; sağlıklı ürünlerde teslim süresine göre (`inv / (min_lead * 2.5)`), demo ürünlerinde `10-12 adet/gün`, `PA-187B` için `5 adet/gün` | Demo varsayımı |",
        "| `reorder_point` | Sağlıklı: `daily_burn * min_lead`; demo kritik: `daily_burn * (slow_lead + 1)` | Demo varsayımı |",
        "| `target_stock` | Her üründe `target_stock - current_stock >= moq` şartını sağlar (`MOQ = 100 / 20`) | Demo varsayımı |",
        "| `unit_budget_limit` | Sağlıklı ve 6 demo trade-off ürününde en yüksek aday TRY birim fiyatının `%112–%115`'i (hızlı seçenek bütçe içi kalır); `PA-187B` (`AB-PRD-036`) için en düşük teklifin `%85`'i (dürüst bütçe aşımı engeli) | Demo varsayımı |",
        "| `supplier_name` | Kurgusal Türkçe firma adları (aşağıdaki eşleme tablosu) | Kurgusal |",
        "",
        "## 5. Demo İçin Değiştirilen Ucuz-Yavaş / Pahalı-Hızlı Teklifler",
        "Aşağıdaki 6 kritik üründe hem ucuz-yavaş hem pahalı-hızlı seçenek 1. tur teslimat sınırında (`<= 10 gün`)",
        "karşılaştırılsın diye teslim süresi (ve fiyatı eşit olanlarda hızlı tedarikçi fiyatı) açıkça demo varsayımı olarak düzenlendi.",
        "Ayrıca 7. kritik ürün olan **`Kadro Boyası — Siyah` (`PA-187B` / `AB-PRD-036`)** için ham teslim süresi (16–17 gün) ve stok (47 adet) korunmuş, ancak `unit_budget_limit` değeri en düşük teklifin `%85`'ine çekilerek tüm tekliflerin bütçe dışı kaldığı dürüst engelleme senaryosu oluşturulmuştur (bkz. `DEMO_SENARYOSU.md`).",
        "Bu şirkete ait 12 kurgusal Türkçe sözleşme, mevcut testlerin kullandığı 11 temel maddeye dokunmadan `data/contracts/anadolu/` alt klasöründe tutulur.",
        "",
        "| Ürün | SKU | Tedarikçi | Orijinal USD | Demo USD | Demo TRY | Orijinal Gün | Demo Gün |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for a in summary["adjustments"]:
        lines.append(
            f"| {a['name_tr']} | `{a['sku']}` | {a['supplier_name']} | "
            f"{a['orig_usd']:.2f} | {a['adj_usd']:.2f} | {a['try_price']:.2f} | "
            f"{a['orig_lead']} | {a['adj_lead']} |"
        )
    lines += [
        "",
        "## 6. Orijinal → Kurgusal Tedarikçi Eşleme Tablosu",
        "| Kod | AdventureWorks ID | Orijinal Firma Adı | Kurgusal Türkçe Ad | Teslim Alınan | Reddedilen | Red (%) | Puan |",
        "|---|---:|---|---|---:|---:|---:|---:|",
    ]
    for v in summary["vendor_mapping"]:
        rej_str = f"{v['rejection_rate_pct']:.2f}%" if v["rejection_rate_pct"] is not None else "PO yok"
        lines.append(
            f"| `{v['supplier_id']}` | {v['vendor_id']} | {v['original_name']} | "
            f"{v['turkish_name']} | {v['received_qty']:,} | {v['rejected_qty']:,} | {rej_str} | {v['reliability_score']:.2f} |"
        )
    lines += [
        "",
        "## 7. Yeniden Çalıştırma ve Teklif Yenileme",
        "- İçe aktarım (tekrarlanabilir, diğer şirketlere dokunmaz):",
        "  ```powershell",
        r"  .\.venv\Scripts\python.exe -m src.db.import_adventureworks",
        "  ```",
        "- Farklı veritabanı kopyasına aktarım:",
        "  ```powershell",
        r"  .\.venv\Scripts\python.exe -m src.db.import_adventureworks --db yol\kopya.db",
        "  ```",
        "- Prova arası sıfırlama (yedek alır; yalnızca `tenant_anadolu` katalog/sipariş/talep/geçmiş sıfırlanır, kullanıcılar korunur):",
        "  ```powershell",
        r"  .\.venv\Scripts\python.exe -m src.db.import_adventureworks --reset-demo",
        "  ```",
        "- Demo öncesi teklif geçerlilik tarihlerini (`valid_until`) yenileme (stok ve siparişlere dokunmadan):",
        "  ```powershell",
        r"  .\.venv\Scripts\python.exe -m src.db.seed --refresh-quotes",
        "  ```",
    ]
    out_path = base / "README_DATA_SOURCE.md"
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="AdventureWorks verilerini tenant_anadolu olarak yükle.")
    parser.add_argument("--db", default=None, help="Hedef SQLite veritabanı yolu (varsayılan: ayarlardaki DB).")
    parser.add_argument("--data-dir", default="data/adventureworks", help="AdventureWorks TSV klasörü.")
    parser.add_argument("--usd-to-try", type=float, default=None, help="Sabit USD/TRY kuru.")
    parser.add_argument("--write-doc", action="store_true", help="README_DATA_SOURCE.md belgesini üret.")
    parser.add_argument(
        "--reset-demo",
        action="store_true",
        help="Yedek alıp yalnızca tenant_anadolu katalog/sipariş/talep/geçmiş verilerini sıfırlar (kullanıcılar korunur).",
    )
    args = parser.parse_args()

    settings = get_settings()
    repo = SQLiteRepository(db_path=args.db or settings.database_path)
    summary = import_adventureworks_data(
        repo=repo,
        data_dir=args.data_dir,
        usd_to_try_rate=args.usd_to_try,
        reset_demo=args.reset_demo,
    )
    if summary.get("backup_path"):
        print(f"Yedek alındı: {summary['backup_path']}")
    if args.write_doc:
        doc_path = write_data_source_doc(summary, data_dir=args.data_dir)
        print(f"Belge oluşturuldu: {doc_path}")
    print(
        f"Tamamlandı: {summary['tenant_name']} ({summary['tenant_id']}) | "
        f"ürün={summary['products']} tedarikçi={summary['suppliers']} teklif={summary['quotes']} "
        f"kur={summary['usd_to_try_rate']} TRY ({summary['usd_to_try_date']})"
    )


if __name__ == "__main__":
    main()
