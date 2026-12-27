# ==============================================================================
# VERİTABANI KATMANI — REPOSITORY DESENİ (repository.py)
# Amacı:
# 1) Ajanların ve araçların doğrudan SQL yazmasını engellemek (temiz mimari).
#    Bugün SQLite kullanıyoruz; yarın canlıda PostgreSQL'e geçerken sadece
#    yeni bir sınıf (ör. PostgresRepository) yazmak yeterli olacak.
# 2) MULTI-TENANT İZOLASYONU: Her sorguda "tenant_id" zorunludur.
#    Alpha şirketinin verisi asla Beta şirketine sızamaz.
#
# Kısa Python Rehberi:
# - ABC (Abstract Base Class): "Soyut şablon sınıf". Alt sınıfların hangi
#   metotları mutlaka yazmak zorunda olduğunu belirler.
# - @abstractmethod: Alt sınıf bu metodu yazmazsa Python çalışmayı reddeder.
# - self: Bir sınıfın içindeki metotların kendi nesnesine erişmesini sağlar.
# ==============================================================================

import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from src.schemas.models import LogisticsOrder, Product, StockMovement, SupplierQuote


def _require_tenant_id(tenant_id: str) -> str:
    """Boş veya geçersiz tenant_id ile veritabanı sorgusu yapılmasını en baştan engeller."""
    if not tenant_id or not tenant_id.strip():
        raise ValueError("Güvenlik hatası: tenant_id boş olamaz!")
    return tenant_id.strip()


class ProcurementRepository(ABC):
    """
    Tüm veritabanı uygulamalarının uymak zorunda olduğu ortak arayüz (sözleşme).
    Dikkat: Her metodun ilk parametresi istisnasız 'tenant_id'dir!
    """

    @abstractmethod
    def init_schema(self) -> None:
        """Veritabanı tablolarını oluşturur."""

    @abstractmethod
    def get_product(self, tenant_id: str, product_id: str) -> Optional[Product]:
        """Belirli bir şirkete ait tek bir ürünü getirir."""

    @abstractmethod
    def list_critical_products(self, tenant_id: str) -> list[Product]:
        """Mevcut stoğu kritik eşiğe düşmüş (<= reorder_point) ürünleri listeler."""

    @abstractmethod
    def get_stock_movements(
        self, tenant_id: str, product_id: str, days: int = 30
    ) -> list[StockMovement]:
        """Ürünün son N günlük stok hareketlerini getirir."""

    @abstractmethod
    def get_supplier_quotes(self, tenant_id: str, product_id: str) -> list[SupplierQuote]:
        """Bir ürün için o şirkete ait tedarikçi fiyat tekliflerini getirir."""

    @abstractmethod
    def create_purchase_order(
        self,
        tenant_id: str,
        product_id: str,
        supplier_id: str,
        quantity: int,
        grand_total: float,
        currency: str,
        lead_time_days: int,
        thread_id: Optional[str] = None,
    ) -> LogisticsOrder:
        """Onaylanan satın alma önerisini resmi sipariş kaydına dönüştürür."""

    @abstractmethod
    def get_purchase_order(self, tenant_id: str, order_id: str) -> Optional[LogisticsOrder]:
        """Sipariş numarasına göre (sadece o şirkete aitse) siparişi getirir."""

    @abstractmethod
    def list_purchase_orders(self, tenant_id: str) -> list[LogisticsOrder]:
        """Bir şirketin tüm satın alma siparişlerini listeler."""

    def get_open_order_quantity(self, tenant_id: str, product_id: str) -> int:  # noqa: ARG002
        """Henüz teslim alınmamış açık sipariş miktarını döndürür."""
        return 0


class SQLiteRepository(ProcurementRepository):
    """ProcurementRepository arayüzünün yerel SQLite veritabanı uygulaması."""

    def __init__(self, db_path: str = "data/procurement.db") -> None:
        self.db_path = db_path
        self._is_memory = db_path == ":memory:"
        self._memory_conn: Optional[sqlite3.Connection] = None
        # Paralel ajan thread'lerinin aynı bellek-içi SQLite bağlantısını güvenle kullanması için kilit
        self._lock = threading.RLock()

        if self._is_memory:
            # Bellek içi (":memory:") veritabanı testlerde kullanılır; her çağrıda kapanırsa
            # tablolar silineceği için tek bir kalıcı bağlantı tutarız.
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row
        else:
            # Dosya tabanlı SQLite için üst klasör (ör. data/) yoksa otomatik oluştur.
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        """Veritabanı bağlantısı döndürür. Sütunlara isimle erişmek için Row kullanır."""
        if self._is_memory:
            assert self._memory_conn is not None
            return self._memory_conn

        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row  # satır["product_id"] gibi okunabilir erişim sağlar
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _close_if_needed(self, conn: sqlite3.Connection) -> None:
        """Dosya tabanlı bağlantıyı işlem bitince kapatır; bellek içi bağlantıyı açık tutar."""
        if not self._is_memory:
            conn.close()

    def init_schema(self) -> None:
        """Multi-Tenant uyumlu tabloları (her tabloda zorunlu tenant_id ile) oluşturur."""
        conn = self._connect()
        try:
            # "with conn:" SQL işlemlerini güvenli transaction içine alır (hata olursa geri sarar).
            with conn:
                conn.executescript(
                    """
                    -- 1. Ürünler Tablosu (tenant_id + product_id bileşik anahtardır)
                    CREATE TABLE IF NOT EXISTS products (
                        tenant_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        sku TEXT NOT NULL,
                        current_stock INTEGER NOT NULL,
                        reorder_point INTEGER NOT NULL,
                        target_stock INTEGER NOT NULL,
                        unit TEXT NOT NULL DEFAULT 'adet',
                        unit_budget_limit REAL,
                        PRIMARY KEY (tenant_id, product_id)
                    );

                    -- 2. Stok Hareketleri Tablosu (tüketim hızı hesabı için)
                    CREATE TABLE IF NOT EXISTS stock_movements (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tenant_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        movement_date TEXT NOT NULL,
                        quantity_change INTEGER NOT NULL,
                        reason TEXT NOT NULL
                    );

                    -- 3. Tedarikçiler Tablosu
                    CREATE TABLE IF NOT EXISTS suppliers (
                        tenant_id TEXT NOT NULL,
                        supplier_id TEXT NOT NULL,
                        supplier_name TEXT NOT NULL,
                        reliability_score REAL NOT NULL,
                        PRIMARY KEY (tenant_id, supplier_id)
                    );

                    -- 4. Tedarikçi Teklifleri Tablosu
                    CREATE TABLE IF NOT EXISTS supplier_quotes (
                        tenant_id TEXT NOT NULL,
                        supplier_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        unit_price REAL NOT NULL,
                        currency TEXT NOT NULL DEFAULT 'TRY',
                        lead_time_days INTEGER NOT NULL,
                        moq INTEGER NOT NULL,
                        valid_until TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, supplier_id, product_id)
                    );

                    -- 5. Satın Alma Siparişleri Tablosu (Onay sonrası Logistics Agent oluşturur)
                    CREATE TABLE IF NOT EXISTS purchase_orders (
                        tenant_id TEXT NOT NULL,
                        order_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        supplier_id TEXT NOT NULL,
                        quantity INTEGER NOT NULL,
                        grand_total REAL NOT NULL,
                        currency TEXT NOT NULL,
                        status TEXT NOT NULL,
                        estimated_delivery_date TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        thread_id TEXT,
                        PRIMARY KEY (tenant_id, order_id)
                    );
                    """
                )
                # Eski tablolarda thread_id sütunu yoksa ekle ve benzersiz indeks kur
                cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(purchase_orders)").fetchall()
                }
                if "thread_id" not in cols:
                    conn.execute("ALTER TABLE purchase_orders ADD COLUMN thread_id TEXT")
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_purchase_orders_tenant_thread
                    ON purchase_orders(tenant_id, thread_id)
                    WHERE thread_id IS NOT NULL
                    """
                )
        finally:
            self._close_if_needed(conn)

    def get_product(self, tenant_id: str, product_id: str) -> Optional[Product]:
        """Yalnızca belirtilen tenant_id'ye ait ürünü döndürür."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT tenant_id, product_id, name, sku, current_stock,
                       reorder_point, target_stock, unit, unit_budget_limit
                FROM products
                WHERE tenant_id = ? AND product_id = ?
                """,
                (tid, product_id),
            ).fetchone()
            # Satır bulunduysa sözlüğe çevirip Pydantic Product modeline doğrulatıyoruz.
            return Product(**dict(row)) if row is not None else None
        finally:
            self._close_if_needed(conn)

    def list_products(self, tenant_id: str) -> list[Product]:
        """Bir şirkete ait tüm ürünleri (kritik ve sağlıklı stok dahil) listeler."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT tenant_id, product_id, name, sku, current_stock,
                       reorder_point, target_stock, unit, unit_budget_limit
                FROM products
                WHERE tenant_id = ?
                ORDER BY product_id ASC
                """,
                (tid,),
            ).fetchall()
            return [Product(**dict(row)) for row in rows]
        finally:
            self._close_if_needed(conn)

    def consume_product_stock(
        self,
        tenant_id: str,
        product_id: str,
        quantity: int,
        reason: str = "uretim_simülasyonu",
    ) -> Optional[Product]:
        """
        Demo ve testler için bir ürünün mevcut stoğunu güvenli şekilde azaltır
        ve stock_movements tablosuna çıkış kaydı ekler.
        """
        tid = _require_tenant_id(tenant_id)
        if quantity <= 0:
            raise ValueError("Tüketim miktarı sıfırdan büyük olmalıdır.")

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT current_stock FROM products
                    WHERE tenant_id = ? AND product_id = ?
                    """,
                    (tid, product_id),
                ).fetchone()
                if row is None:
                    return None

                new_stock = max(0, int(row["current_stock"]) - quantity)
                conn.execute(
                    """
                    UPDATE products SET current_stock = ?
                    WHERE tenant_id = ? AND product_id = ?
                    """,
                    (new_stock, tid, product_id),
                )
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                conn.execute(
                    """
                    INSERT INTO stock_movements (tenant_id, product_id, movement_date, quantity_change, reason)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tid, product_id, today_str, -quantity, reason),
                )
            return self.get_product(tid, product_id)
        finally:
            self._close_if_needed(conn)

    def list_critical_products(self, tenant_id: str) -> list[Product]:
        """Stok miktarı kritik seviyenin altında veya eşit olan ürünleri döndürür."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT tenant_id, product_id, name, sku, current_stock,
                       reorder_point, target_stock, unit, unit_budget_limit
                FROM products
                WHERE tenant_id = ? AND current_stock <= reorder_point
                ORDER BY (current_stock - reorder_point) ASC
                """,
                (tid,),
            ).fetchall()
            return [Product(**dict(row)) for row in rows]
        finally:
            self._close_if_needed(conn)

    def get_stock_movements(
        self, tenant_id: str, product_id: str, days: int = 30
    ) -> list[StockMovement]:
        """Belirli bir ürünün son N günlük stok hareketlerini tarihe göre sıralı getirir."""
        tid = _require_tenant_id(tenant_id)
        since_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT tenant_id, product_id, movement_date, quantity_change, reason
                FROM stock_movements
                WHERE tenant_id = ? AND product_id = ? AND movement_date >= ?
                ORDER BY movement_date ASC
                """,
                (tid, product_id, since_date),
            ).fetchall()
            return [StockMovement(**dict(row)) for row in rows]
        finally:
            self._close_if_needed(conn)

    def get_supplier_quotes(self, tenant_id: str, product_id: str) -> list[SupplierQuote]:
        """Tedarikçi tablosuyla birleştirerek (JOIN) güncel teklifleri döndürür."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                # JOIN'de bile hem sq.tenant_id hem s.tenant_id kontrolü yapılır -> tam izolasyon!
                rows = conn.execute(
                    """
                    SELECT sq.tenant_id, sq.supplier_id, s.supplier_name, sq.product_id,
                           sq.unit_price, sq.currency, sq.lead_time_days, sq.moq,
                           s.reliability_score, sq.valid_until
                    FROM supplier_quotes sq
                    INNER JOIN suppliers s
                        ON sq.tenant_id = s.tenant_id AND sq.supplier_id = s.supplier_id
                    WHERE sq.tenant_id = ? AND sq.product_id = ?
                    ORDER BY sq.unit_price ASC
                    """,
                    (tid, product_id),
                ).fetchall()
                return [SupplierQuote(**dict(row)) for row in rows]
            finally:
                self._close_if_needed(conn)

    def create_purchase_order(
        self,
        tenant_id: str,
        product_id: str,
        supplier_id: str,
        quantity: int,
        grand_total: float,
        currency: str,
        lead_time_days: int,
        thread_id: Optional[str] = None,
    ) -> LogisticsOrder:
        """Yeni bir satın alma siparişi oluşturur ve LogisticsOrder modeli döndürür."""
        tid = _require_tenant_id(tenant_id)
        now = datetime.now(timezone.utc)
        order = LogisticsOrder(
            order_id=f"PO-{uuid.uuid4().hex[:8].upper()}",
            tenant_id=tid,
            product_id=product_id,
            supplier_id=supplier_id,
            quantity=quantity,
            grand_total=round(grand_total, 2),
            currency=currency,
            status="created",
            estimated_delivery_date=(now + timedelta(days=lead_time_days)).strftime("%Y-%m-%d"),
            created_at=now.isoformat(),
        )

        with self._lock:
            conn = self._connect()
            try:
                # Manuel write-transaction (BEGIN IMMEDIATE): Eşzamanlı iki bağlantı aynı anda
                # SELECT yapıp çift sipariş yazamasın diye yazma kilidini kontrolün EN BAŞINDA alıyoruz.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    prod_row = conn.execute(
                        """
                        SELECT current_stock, target_stock
                        FROM products
                        WHERE tenant_id = ? AND product_id = ?
                        """,
                        (tid, product_id),
                    ).fetchone()
                    if prod_row is not None:
                        open_row = conn.execute(
                            """
                            SELECT COALESCE(SUM(quantity), 0) AS total_qty
                            FROM purchase_orders
                            WHERE tenant_id = ? AND product_id = ? AND status IN ('created', 'in_transit')
                            """,
                            (tid, product_id),
                        ).fetchone()
                        open_qty = int(open_row["total_qty"]) if open_row is not None else 0
                        current_stock = int(prod_row["current_stock"])
                        target_stock = int(prod_row["target_stock"])
                        if open_qty > 0 and (current_stock + open_qty) >= target_stock:
                            raise ValueError(
                                f"'{product_id}' ürünü için açık siparişler ({open_qty} adet) ve "
                                f"mevcut stok ({current_stock} adet) hedef stoğu ({target_stock} adet) "
                                "zaten karşılıyor; çift sipariş engellendi."
                            )

                    try:
                        conn.execute(
                            """
                            INSERT INTO purchase_orders (
                                tenant_id, order_id, product_id, supplier_id, quantity,
                                grand_total, currency, status, estimated_delivery_date, created_at, thread_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                order.tenant_id,
                                order.order_id,
                                order.product_id,
                                order.supplier_id,
                                order.quantity,
                                order.grand_total,
                                order.currency,
                                order.status,
                                order.estimated_delivery_date,
                                order.created_at,
                                thread_id,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ValueError(
                            f"Bu iş akışı (thread_id={thread_id}) için zaten bir sipariş oluşturulmuş."
                        ) from exc
                    conn.commit()
                    return order
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def get_purchase_order(self, tenant_id: str, order_id: str) -> Optional[LogisticsOrder]:
        """Siparişi yalnızca kendi şirketi (tenant_id) sorguluyorsa döndürür."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT order_id, tenant_id, product_id, supplier_id, quantity,
                       grand_total, currency, status, estimated_delivery_date, created_at
                FROM purchase_orders
                WHERE tenant_id = ? AND order_id = ?
                """,
                (tid, order_id),
            ).fetchone()
            return LogisticsOrder(**dict(row)) if row is not None else None
        finally:
            self._close_if_needed(conn)

    def list_purchase_orders(self, tenant_id: str) -> list[LogisticsOrder]:
        """Bir şirketin tüm siparişlerini listeler."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT order_id, tenant_id, product_id, supplier_id, quantity,
                       grand_total, currency, status, estimated_delivery_date, created_at
                FROM purchase_orders
                WHERE tenant_id = ?
                ORDER BY created_at DESC
                """,
                (tid,),
            ).fetchall()
            return [LogisticsOrder(**dict(row)) for row in rows]
        finally:
            self._close_if_needed(conn)

    def list_products(self, tenant_id: str) -> list[Product]:
        """Bir şirkete ait tüm ürünleri (kritik ve sağlıklı stok dahil) listeler."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT tenant_id, product_id, name, sku, current_stock,
                       reorder_point, target_stock, unit, unit_budget_limit
                FROM products
                WHERE tenant_id = ?
                ORDER BY product_id ASC
                """,
                (tid,),
            ).fetchall()
            return [Product(**dict(row)) for row in rows]
        finally:
            self._close_if_needed(conn)

    def consume_product_stock(
        self,
        tenant_id: str,
        product_id: str,
        quantity: int,
        reason: str = "uretim_simülasyonu",
    ) -> Optional[Product]:
        """
        Demo ve testler için bir ürünün mevcut stoğunu güvenli şekilde azaltır
        ve stock_movements tablosuna çıkış kaydı ekler.
        """
        tid = _require_tenant_id(tenant_id)
        if quantity <= 0:
            raise ValueError("Tüketim miktarı sıfırdan büyük olmalıdır.")

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT current_stock FROM products
                    WHERE tenant_id = ? AND product_id = ?
                    """,
                    (tid, product_id),
                ).fetchone()
                if row is None:
                    return None

                new_stock = max(0, int(row["current_stock"]) - quantity)
                conn.execute(
                    """
                    UPDATE products SET current_stock = ?
                    WHERE tenant_id = ? AND product_id = ?
                    """,
                    (new_stock, tid, product_id),
                )
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                conn.execute(
                    """
                    INSERT INTO stock_movements (tenant_id, product_id, movement_date, quantity_change, reason)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tid, product_id, today_str, -quantity, reason),
                )
            return self.get_product(tid, product_id)
        finally:
            self._close_if_needed(conn)

    def get_open_order_quantity(self, tenant_id: str, product_id: str) -> int:
        """Henüz teslim edilmemiş ('created' veya 'in_transit') açık sipariş toplamını döndürür."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(quantity), 0) AS total_qty
                FROM purchase_orders
                WHERE tenant_id = ? AND product_id = ? AND status IN ('created', 'in_transit')
                """,
                (tid, product_id),
            ).fetchone()
            return int(row["total_qty"]) if row is not None else 0
        finally:
            self._close_if_needed(conn)

    def receive_purchase_order(self, tenant_id: str, order_id: str) -> Optional[LogisticsOrder]:
        """
        Açık bir siparişi 'delivered' durumuna getirir, ürün stoğunu sipariş miktarı kadar
        artırır ve stock_movements tablosuna mal kabul girişi yazar.
        """
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    """
                    SELECT order_id, tenant_id, product_id, supplier_id, quantity,
                           grand_total, currency, status, estimated_delivery_date, created_at
                    FROM purchase_orders
                    WHERE tenant_id = ? AND order_id = ?
                    """,
                    (tid, order_id),
                ).fetchone()
                if row is None:
                    return None
                if row["status"] == "delivered":
                    raise ValueError(f"'{order_id}' siparişi zaten teslim alınmış.")
                if row["status"] == "cancelled":
                    raise ValueError(f"'{order_id}' iptal edilmiş; teslim alınamaz.")

                qty = int(row["quantity"])
                product_id = str(row["product_id"])
                conn.execute(
                    """
                    UPDATE purchase_orders SET status = 'delivered'
                    WHERE tenant_id = ? AND order_id = ?
                    """,
                    (tid, order_id),
                )
                conn.execute(
                    """
                    UPDATE products SET current_stock = current_stock + ?
                    WHERE tenant_id = ? AND product_id = ?
                    """,
                    (qty, tid, product_id),
                )
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                conn.execute(
                    """
                    INSERT INTO stock_movements (tenant_id, product_id, movement_date, quantity_change, reason)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (tid, product_id, today_str, qty, f"mal_kabul:{order_id}"),
                )
            return self.get_purchase_order(tid, order_id)
        finally:
            self._close_if_needed(conn)
