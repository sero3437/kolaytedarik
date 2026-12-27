# ==============================================================================
# ÖRNEK VERİ YÜKLEYİCİ (seed.py)
# Amacı: Geliştirme ve testler için 2 farklı şirket (tenant_alpha ve tenant_beta)
# verisini SQLite veritabanına yüklemektir.
#
# Önemli Özellik — İdempotent (Tekrar Çalıştırılabilir) Tasarım:
# Bu dosyayı 10 kez bile çalıştırsanız veriler çiftlenmez; önce demo şirketlerin
# eski kayıtlarını temizler, sonra temiz başlangıç verilerini yazar.
# ==============================================================================

from datetime import datetime, timedelta, timezone

from src.config.settings import get_settings
from src.db.repository import SQLiteRepository


def seed_database(repo: SQLiteRepository) -> None:
    """Veritabanı tablolarını kurar ve 2 farklı kiracı (tenant) için örnek veri yükler."""
    repo.init_schema()
    today = datetime.now(timezone.utc)
    valid_until = (today + timedelta(days=45)).strftime("%Y-%m-%d")

    conn = repo._connect()
    try:
        with conn:
            # Demo şirket kayıtlarını tenants tablosuna idempotent ekle (siparişlere dokunma)
            now_iso = today.isoformat()
            conn.executemany(
                "INSERT OR IGNORE INTO tenants (tenant_id, name, created_at) VALUES (?, ?, ?)",
                [
                    ("tenant_alpha", "Alpha Endüstriyel Elektronik A.Ş.", now_iso),
                    ("tenant_beta", "Beta Medikal Cihazlar Ltd.", now_iso),
                ],
            )

            # Tekrar çalıştırıldığında çakışma olmaması için örnek şirket verilerini temizle
            for table in ("stock_movements", "supplier_quotes", "suppliers", "products", "purchase_orders"):
                conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id IN ('tenant_alpha', 'tenant_beta')"
                )

            # ------------------------------------------------------------------
            # ŞİRKET 1: tenant_alpha (Endüstriyel Elektronik Üreticisi)
            # ------------------------------------------------------------------
            conn.executemany(
                """
                INSERT INTO products (
                    tenant_id, product_id, name, sku, current_stock,
                    reorder_point, target_stock, unit, unit_budget_limit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    # KRİTİK STOK: 18 <= 50 (Tetikleyici bu ürünü yakalamalı!)
                    ("tenant_alpha", "PRD-001", "Endüstriyel Mikrodenetleyici MCU-32", "SKU-MCU-32", 18, 50, 200, "adet", 150.0),
                    # SAĞLIKLI STOK: 140 > 40 (Tetikleyici bu ürünü GÖRMEZDEN gelmeli!)
                    ("tenant_alpha", "PRD-002", "Lityum Hücre Modülü 48V", "SKU-BAT-48V", 140, 40, 200, "adet", 850.0),
                ],
            )

            # tenant_alpha PRD-001 için son 10 günlük tüketim geçmişi (toplam 70 adet çıkış -> günde 7.0 adet)
            alpha_movements = []
            daily_outs = [-6, -8, -7, -7, -6, -9, -7, -6, -8, -6]  # Toplam = -70 adet (10 günde)
            for idx, qty_change in enumerate(daily_outs, start=1):
                day_str = (today - timedelta(days=11 - idx)).strftime("%Y-%m-%d")
                alpha_movements.append(
                    ("tenant_alpha", "PRD-001", day_str, qty_change, "uretim_hatti_tuketimi")
                )
            conn.executemany(
                """
                INSERT INTO stock_movements (tenant_id, product_id, movement_date, quantity_change, reason)
                VALUES (?, ?, ?, ?, ?)
                """,
                alpha_movements,
            )

            # tenant_alpha tedarikçileri
            conn.executemany(
                """
                INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score)
                VALUES (?, ?, ?, ?)
                """,
                [
                    ("tenant_alpha", "SUP-A1", "Anadolu Çip Tedarik A.Ş.", 4.8),
                    ("tenant_alpha", "SUP-A2", "Hızlı Elektronik Ltd.", 4.5),
                    ("tenant_alpha", "SUP-A3", "UcuzParça İthalat", 3.1),
                ],
            )

            # tenant_alpha PRD-001 teklifleri (fiyat, teslimat süresi ve MOQ farkları bilinçli seçildi)
            conn.executemany(
                """
                INSERT INTO supplier_quotes (
                    tenant_id, supplier_id, product_id, unit_price,
                    currency, lead_time_days, moq, valid_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("tenant_alpha", "SUP-A1", "PRD-001", 120.0, "TRY", 5, 50, valid_until),
                    ("tenant_alpha", "SUP-A2", "PRD-001", 135.0, "TRY", 2, 20, valid_until),
                    # Ucuz görünüyor ama MOQ=500 ve teslim süresi 18 gün (filtreleme testi için ideal!)
                    ("tenant_alpha", "SUP-A3", "PRD-001", 98.0, "TRY", 18, 500, valid_until),
                ],
            )

            # ------------------------------------------------------------------
            # ŞİRKET 2: tenant_beta (Medikal Cihaz Şirketi — İzolasyon Testi!)
            # Dikkat: Bilerek aynı ürün kodunu ('PRD-001') verdik ki iki şirket
            # aynı kodla çalışsa bile verilerinin asla karışmadığını test edebilelim.
            # ------------------------------------------------------------------
            conn.execute(
                """
                INSERT INTO products (
                    tenant_id, product_id, name, sku, current_stock,
                    reorder_point, target_stock, unit, unit_budget_limit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("tenant_beta", "PRD-001", "Medikal Sensör Kartı", "SKU-MED-01", 5, 20, 80, "adet", 1200.0),
            )
            conn.execute(
                """
                INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score)
                VALUES (?, ?, ?, ?)
                """,
                ("tenant_beta", "SUP-B1", "Gizli Medikal Tedarik", 4.9),
            )
            conn.execute(
                """
                INSERT INTO supplier_quotes (
                    tenant_id, supplier_id, product_id, unit_price,
                    currency, lead_time_days, moq, valid_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("tenant_beta", "SUP-B1", "PRD-001", 999.0, "TRY", 3, 10, valid_until),
            )
    finally:
        repo._close_if_needed(conn)


def ensure_demo_users(repo: SQLiteRepository) -> int:
    """
    Yalnızca DEMO_MODE=true iken rezerve @example.com demo hesaplarını SQLite'a ekler.
    Demo hesaplar 10 karakter parola politikasından muaftır (Kural E).
    """
    repo.init_schema()
    if repo.get_tenant("tenant_alpha") is None:
        repo.create_tenant("tenant_alpha", "Alpha Endüstriyel Elektronik A.Ş.")
    if repo.get_tenant("tenant_beta") is None:
        repo.create_tenant("tenant_beta", "Beta Medikal Cihazlar Ltd.")

    demo_specs = [
        ("usr_demo_alpha_admin", "alpha.admin@example.com", "Selin Admin", "tenant_alpha", "admin"),
        ("usr_demo_alpha_approver", "alpha.approver@example.com", "Ahmet Müdür", "tenant_alpha", "approver"),
        ("usr_demo_alpha_operator", "alpha.operator@example.com", "Ece Operatör", "tenant_alpha", "operator"),
        ("usr_demo_alpha_viewer", "alpha.viewer@example.com", "Ali İzleyici", "tenant_alpha", "viewer"),
        ("usr_demo_beta_admin", "beta.admin@example.com", "Burak Beta Admin", "tenant_beta", "admin"),
        ("usr_demo_beta_approver", "beta.approver@example.com", "Deniz Beta Müdür", "tenant_beta", "approver"),
        ("usr_demo_beta_operator", "beta.operator@example.com", "Mert Beta Operatör", "tenant_beta", "operator"),
    ]
    # Anadolu Bisiklet A.Ş. demo hesapları yalnızca bu şirket içe aktarıldığında eklenir;
    # böylece mevcut testler ve değerlendirme sınavı (Alpha/Beta) hiç etkilenmez.
    if repo.get_tenant("tenant_anadolu") is not None:
        demo_specs.extend(
            [
                ("usr_demo_anadolu_admin", "anadolu.admin@example.com", "Zeynep Anadolu Admin", "tenant_anadolu", "admin"),
                ("usr_demo_anadolu_approver", "anadolu.approver@example.com", "Kemal Anadolu Müdür", "tenant_anadolu", "approver"),
                ("usr_demo_anadolu_operator", "anadolu.operator@example.com", "Emre Anadolu Operatör", "tenant_anadolu", "operator"),
                ("usr_demo_anadolu_viewer", "anadolu.viewer@example.com", "Elif Anadolu İzleyici", "tenant_anadolu", "viewer"),
            ]
        )
    created = 0
    for uid, email, display_name, tid, role in demo_specs:
        if repo.get_user_by_email(email) is None:
            repo.create_user(
                tenant_id=tid,
                email=email,
                display_name=display_name,
                role=role,
                password_plain="1234",
                must_change_password=False,
                is_demo=True,
                user_id=uid,
            )
            created += 1
    return created


def seed_database_if_empty(repo: SQLiteRepository) -> bool:
    """
    Şemayı oluşturur; yalnızca veritabanında hiç ürün yoksa örnek demo verisini yükler.
    Mevcut siparişler ve stok değişiklikleri uygulama yeniden başladığında korunur.
    """
    repo.init_schema()
    conn = repo._connect()
    try:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
        count = int(row["cnt"]) if row is not None else 0
    finally:
        repo._close_if_needed(conn)

    if count == 0:
        seed_database(repo)
        return True
    return False


def refresh_demo_quote_dates(repo: SQLiteRepository, days_valid: int = 45) -> int:
    """
    Mevcut siparişlere ve ürün stoklarına HİÇ dokunmadan yalnızca demo şirketlere
    (tenant_alpha, tenant_beta, tenant_anadolu) ait supplier_quotes.valid_until tarihlerini yeniler.
    """
    if days_valid < 1:
        raise ValueError("days_valid en az 1 olmalıdır.")
    new_valid_until = (datetime.now(timezone.utc) + timedelta(days=days_valid)).strftime("%Y-%m-%d")
    conn = repo._connect()
    try:
        with conn:
            cursor = conn.execute(
                """
                UPDATE supplier_quotes
                SET valid_until = ?
                WHERE tenant_id IN ('tenant_alpha', 'tenant_beta', 'tenant_anadolu')
                """,
                (new_valid_until,),
            )
            return int(cursor.rowcount)
    finally:
        repo._close_if_needed(conn)


# Bu blok sadece dosya doğrudan terminalden ("python -m src.db.seed") çalıştırıldığında çalışır.
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="ProcureAI demo veritabanı aracı")
    parser.add_argument(
        "--refresh-quotes",
        action="store_true",
        help="Sipariş ve stoklara dokunmadan yalnızca demo teklif tarihlerini yeniler.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=45,
        help="Tekliflerin bugünden itibaren kaç gün geçerli olacağı (varsayılan: 45).",
    )
    args = parser.parse_args()

    settings = get_settings()
    repository = SQLiteRepository(db_path=settings.database_path)
    if args.refresh_quotes:
        updated = refresh_demo_quote_dates(repository, days_valid=args.days)
        print(f"Demo teklif geçerlilik tarihleri yenilendi: {updated} satır (+{args.days} gün).")
    else:
        seed_database(repository)
        alpha_critical = repository.list_critical_products("tenant_alpha")
        beta_critical = repository.list_critical_products("tenant_beta")
        print(f"Veritabanı hazırlandı: {settings.database_path}")
        print(f"- tenant_alpha kritik ürün sayısı: {len(alpha_critical)} -> {[p.product_id for p in alpha_critical]}")
        print(f"- tenant_beta kritik ürün sayısı : {len(beta_critical)} -> {[p.product_id for p in beta_critical]}")
