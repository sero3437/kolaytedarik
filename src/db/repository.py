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

import json
import sqlite3
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from src.schemas.models import LogisticsOrder, Product, StockMovement, SupplierQuote
from src.security.auth_utils import (
    VALID_ROLES,
    hash_password,
    hash_session_token,
    normalize_and_validate_email,
    validate_password_policy,
)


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
    def list_supplier_names(self, tenant_id: str) -> dict[str, str]:
        """Belirtilen şirketin tedarikçi kodu -> firma adı sözlüğünü döndürür."""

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
        initiated_by_user_id: Optional[str] = None,
        approved_by_user_id: Optional[str] = None,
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
                if "initiated_by_user_id" not in cols:
                    conn.execute("ALTER TABLE purchase_orders ADD COLUMN initiated_by_user_id TEXT")
                if "approved_by_user_id" not in cols:
                    conn.execute("ALTER TABLE purchase_orders ADD COLUMN approved_by_user_id TEXT")
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_purchase_orders_tenant_thread
                    ON purchase_orders(tenant_id, thread_id)
                    WHERE thread_id IS NOT NULL
                    """
                )
                # 6. Şirketler (Tenants) Tablosu — sabit TENANT_CATALOG yerine tek gerçek kaynak
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS tenants (
                        tenant_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    -- 7. Kullanıcılar Tablosu (e-posta sistem genelinde büyük/küçük harf duyarsız benzersiz)
                    CREATE TABLE IF NOT EXISTS users (
                        user_id TEXT PRIMARY KEY,
                        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                        display_name TEXT NOT NULL,
                        tenant_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        must_change_password INTEGER NOT NULL DEFAULT 0,
                        is_demo INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (tenant_id) REFERENCES tenants(tenant_id)
                    );

                    -- 8. Oturumlar Tablosu (yalnızca SHA-256 token özeti saklanır)
                    CREATE TABLE IF NOT EXISTS auth_sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        base_tenant_id TEXT NOT NULL,
                        active_tenant_id TEXT NOT NULL,
                        active_user_name TEXT NOT NULL,
                        active_role TEXT NOT NULL,
                        is_demo INTEGER NOT NULL DEFAULT 0,
                        expires_at REAL NOT NULL,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (user_id) REFERENCES users(user_id)
                    );

                    -- 9. Kalıcı İş Akışı Oturumları (restart sonrası bekleyen onaylar korunur)
                    CREATE TABLE IF NOT EXISTS workflow_sessions (
                        thread_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        current_step TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'offline',
                        initiated_by_user_id TEXT,
                        approved_by_user_id TEXT,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    -- 10. Denetim Kayıtları (Audit Events: kim, ne, ne zaman, neden)
                    CREATE TABLE IF NOT EXISTS audit_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tenant_id TEXT NOT NULL,
                        actor_user_id TEXT,
                        action TEXT NOT NULL,
                        resource_type TEXT NOT NULL,
                        resource_id TEXT,
                        reason TEXT,
                        details_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                # DB seviyesinde: Aynı şirket ve ürün için EN FAZLA 1 aktif talep!
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_sessions_one_active_per_product
                    ON workflow_sessions(tenant_id, product_id)
                    WHERE status IN ('starting', 'awaiting_approval')
                    """
                )
                # Mevcut verilerde geçen her tenant_id için tenants satırını otomatik tamamla (Kural 4)
                now_backfill = datetime.now(timezone.utc).isoformat()
                known_names = {
                    "tenant_alpha": "Alpha Endüstriyel Elektronik A.Ş.",
                    "tenant_beta": "Beta Medikal Cihazlar Ltd.",
                }
                existing_tids: set[str] = set()
                for tbl in ("products", "suppliers", "supplier_quotes", "purchase_orders", "stock_movements", "users"):
                    for trow in conn.execute(f"SELECT DISTINCT tenant_id FROM {tbl}").fetchall():
                        if trow["tenant_id"]:
                            existing_tids.add(str(trow["tenant_id"]))
                for etid in sorted(existing_tids):
                    conn.execute(
                        "INSERT OR IGNORE INTO tenants (tenant_id, name, created_at) VALUES (?, ?, ?)",
                        (etid, known_names.get(etid, etid), now_backfill),
                    )
        finally:
            self._close_if_needed(conn)

    # ------------------------------------------------------------------
    # ŞİRKET (TENANT), KULLANICI (USER) VE OTURUM (AUTH SESSION) METODLARI
    # ------------------------------------------------------------------
    def create_tenant(self, tenant_id: str, name: str) -> dict:
        """Yeni bir şirket (tenant) kaydı oluşturur; zaten varsa mevcut kaydı döndürür."""
        tid = _require_tenant_id(tenant_id)
        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise ValueError("Şirket adı boş olamaz.")
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO tenants (tenant_id, name, created_at)
                        VALUES (?, ?, ?)
                        """,
                        (tid, cleaned_name, now),
                    )
                row = conn.execute(
                    "SELECT tenant_id, name, created_at FROM tenants WHERE tenant_id = ?",
                    (tid,),
                ).fetchone()
                return dict(row)
            finally:
                self._close_if_needed(conn)

    def get_tenant(self, tenant_id: str) -> Optional[dict]:
        """Şirket kaydını döndürür; bulunamazsa None."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT tenant_id, name, created_at FROM tenants WHERE tenant_id = ?",
                    (tid,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                self._close_if_needed(conn)

    def list_tenants(self) -> list[dict]:
        """Kayıtlı tüm şirketleri alfabetik olarak listeler."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT tenant_id, name, created_at FROM tenants ORDER BY tenant_id ASC"
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                self._close_if_needed(conn)

    @staticmethod
    def _row_to_public_user(row: sqlite3.Row, include_hash: bool = False) -> dict:
        data = {
            "user_id": str(row["user_id"]),
            "email": str(row["email"]),
            "display_name": str(row["display_name"]),
            "tenant_id": str(row["tenant_id"]),
            "role": str(row["role"]),
            "is_active": bool(row["is_active"]),
            "must_change_password": bool(row["must_change_password"]),
            "is_demo": bool(row["is_demo"]),
            "created_at": str(row["created_at"]),
        }
        if include_hash:
            data["password_hash"] = str(row["password_hash"])
        return data

    def create_user(
        self,
        tenant_id: str,
        email: str,
        display_name: str,
        role: str,
        password_plain: str,
        must_change_password: bool = False,
        is_demo: bool = False,
        user_id: Optional[str] = None,
    ) -> dict:
        """Yeni kullanıcı oluşturur; düz şifre asla saklanmaz veya loglanmaz."""
        tid = _require_tenant_id(tenant_id)
        cleaned_email = normalize_and_validate_email(email)
        cleaned_name = (display_name or "").strip()
        if not cleaned_name:
            raise ValueError("Görünen ad boş olamaz.")
        if role not in VALID_ROLES:
            raise ValueError(f"Geçersiz rol: '{role}'.")
        validate_password_policy(password_plain, is_demo=is_demo)

        uid = user_id or f"usr_{uuid.uuid4().hex[:12]}"
        pw_hash = hash_password(password_plain)
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    tenant_row = conn.execute(
                        "SELECT tenant_id FROM tenants WHERE tenant_id = ?",
                        (tid,),
                    ).fetchone()
                    if tenant_row is None:
                        raise ValueError(f"Bilinmeyen şirket: '{tid}'.")
                    try:
                        conn.execute(
                            """
                            INSERT INTO users (
                                user_id, email, display_name, tenant_id, role,
                                password_hash, is_active, must_change_password, is_demo, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                            """,
                            (
                                uid,
                                cleaned_email,
                                cleaned_name,
                                tid,
                                role,
                                pw_hash,
                                1 if must_change_password else 0,
                                1 if is_demo else 0,
                                now,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ValueError("Bu e-posta adresi zaten kayıtlı.") from exc
                row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
                return self._row_to_public_user(row)
            finally:
                self._close_if_needed(conn)

    def get_user_by_email(self, email: str, include_hash: bool = False) -> Optional[dict]:
        """E-postaya göre (trim + lowercase) kullanıcı döndürür."""
        cleaned = (email or "").strip().lower()
        if not cleaned:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM users WHERE LOWER(email) = ?",
                    (cleaned,),
                ).fetchone()
                return self._row_to_public_user(row, include_hash=include_hash) if row else None
            finally:
                self._close_if_needed(conn)

    def get_user_by_id(self, user_id: str, include_hash: bool = False) -> Optional[dict]:
        """user_id'ye göre kullanıcı döndürür."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                return self._row_to_public_user(row, include_hash=include_hash) if row else None
            finally:
                self._close_if_needed(conn)

    def list_users(
        self,
        tenant_id: str,
        include_demo: bool = True,
        only_demo: bool = False,
    ) -> list[dict]:
        """Yalnızca belirtilen şirkete ait kullanıcıları (demo/gerçek ayrımıyla) listeler."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                if only_demo:
                    rows = conn.execute(
                        "SELECT * FROM users WHERE tenant_id = ? AND is_demo = 1 ORDER BY created_at ASC, email ASC",
                        (tid,),
                    ).fetchall()
                elif include_demo:
                    rows = conn.execute(
                        "SELECT * FROM users WHERE tenant_id = ? ORDER BY created_at ASC, email ASC",
                        (tid,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM users WHERE tenant_id = ? AND is_demo = 0 ORDER BY created_at ASC, email ASC",
                        (tid,),
                    ).fetchall()
                return [self._row_to_public_user(r) for r in rows]
            finally:
                self._close_if_needed(conn)

    def list_demo_users(self) -> list[dict]:
        """Tüm şirketlerdeki demo kullanıcıları listeler (DEMO_MODE=true için)."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM users WHERE is_demo = 1 AND is_active = 1 ORDER BY tenant_id ASC, role ASC"
                ).fetchall()
                return [self._row_to_public_user(r) for r in rows]
            finally:
                self._close_if_needed(conn)

    def count_active_admins(self, tenant_id: str) -> int:
        """Bir şirketin aktif admin sayısını döndürür (son admin koruması için)."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND role = 'admin' AND is_active = 1",
                    (tid,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            finally:
                self._close_if_needed(conn)

    def update_user(
        self,
        tenant_id: str,
        user_id: str,
        role: Optional[str] = None,
        is_active: Optional[bool] = None,
        display_name: Optional[str] = None,
    ) -> Optional[dict]:
        """Kullanıcının rolünü, aktiflik durumunu veya adını günceller (son admin korumalı)."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute(
                        "SELECT * FROM users WHERE user_id = ? AND tenant_id = ?",
                        (user_id, tid),
                    ).fetchone()
                    if row is None:
                        return None
                    new_role = role if role is not None else str(row["role"])
                    if new_role not in VALID_ROLES:
                        raise ValueError(f"Geçersiz rol: '{new_role}'.")
                    new_active = bool(is_active) if is_active is not None else bool(row["is_active"])
                    new_name = (display_name.strip() if display_name is not None else str(row["display_name"]))
                    if not new_name:
                        raise ValueError("Görünen ad boş olamaz.")

                    # Şirketin son aktif admin'i (gerçek ve demo admin AYRI sayılarak!) korunur
                    was_active_admin = str(row["role"]) == "admin" and bool(row["is_active"])
                    will_be_active_admin = new_role == "admin" and new_active
                    if was_active_admin and not will_be_active_admin:
                        cnt_row = conn.execute(
                            """
                            SELECT COUNT(*) AS cnt FROM users
                            WHERE tenant_id = ? AND role = 'admin' AND is_active = 1 AND is_demo = ?
                            """,
                            (tid, int(row["is_demo"])),
                        ).fetchone()
                        if int(cnt_row["cnt"]) <= 1:
                            kind = "demo yöneticisi" if bool(row["is_demo"]) else "gerçek yöneticisi"
                            raise PermissionError(
                                f"LAST_ADMIN: Şirketin son aktif {kind} pasife alınamaz veya rolü düşürülemez."
                            )

                    conn.execute(
                        "UPDATE users SET role = ?, is_active = ?, display_name = ? WHERE user_id = ? AND tenant_id = ?",
                        (new_role, 1 if new_active else 0, new_name, user_id, tid),
                    )
                    # Rol değişimi veya pasife alma durumunda kullanıcının tüm oturumlarını anında sonlandır
                    if new_role != str(row["role"]) or new_active != bool(row["is_active"]):
                        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
                    updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                    return self._row_to_public_user(updated)
            finally:
                self._close_if_needed(conn)

    def set_user_password(
        self,
        user_id: str,
        new_password_plain: str,
        must_change_password: bool = False,
        revoke_sessions: bool = True,
        is_demo: bool = False,
    ) -> Optional[dict]:
        """Kullanıcının şifresini günceller; isteğe bağlı tüm aktif oturumları anında kapatır."""
        validate_password_policy(new_password_plain, is_demo=is_demo)
        pw_hash = hash_password(new_password_plain)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                    if row is None:
                        return None
                    conn.execute(
                        "UPDATE users SET password_hash = ?, must_change_password = ? WHERE user_id = ?",
                        (pw_hash, 1 if must_change_password else 0, user_id),
                    )
                    if revoke_sessions:
                        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
                    updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
                    return self._row_to_public_user(updated)
            finally:
                self._close_if_needed(conn)

    def create_auth_session(
        self,
        raw_token: str,
        user_id: str,
        base_tenant_id: str,
        active_tenant_id: str,
        active_user_name: str,
        active_role: str,
        is_demo: bool,
        expires_at: float,
    ) -> None:
        """Oturumu yalnızca token'ın SHA-256 özetiyle SQLite'a kaydeder."""
        token_hash = hash_session_token(raw_token)
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO auth_sessions (
                            token_hash, user_id, base_tenant_id, active_tenant_id,
                            active_user_name, active_role, is_demo, expires_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            token_hash,
                            user_id,
                            base_tenant_id,
                            active_tenant_id,
                            active_user_name,
                            active_role,
                            1 if is_demo else 0,
                            expires_at,
                            now,
                        ),
                    )
            finally:
                self._close_if_needed(conn)

    def get_auth_session(self, raw_token: str) -> Optional[dict]:
        """Token hash'ine göre aktif oturum + güncel kullanıcı kaydını döndürür."""
        token_hash = hash_session_token(raw_token)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT s.token_hash, s.user_id, s.base_tenant_id, s.active_tenant_id,
                           s.active_user_name, s.active_role, s.is_demo AS session_is_demo,
                           s.expires_at, u.email, u.display_name, u.role AS base_role,
                           u.is_active, u.must_change_password, u.is_demo AS user_is_demo
                    FROM auth_sessions s
                    INNER JOIN users u ON u.user_id = s.user_id
                    WHERE s.token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if row is None:
                    return None
                return {
                    "token_hash": str(row["token_hash"]),
                    "user_id": str(row["user_id"]),
                    "email": str(row["email"]),
                    "base_username": str(row["user_id"]),
                    "base_tenant_id": str(row["base_tenant_id"]),
                    "base_user_name": str(row["display_name"]),
                    "base_role": str(row["base_role"]),
                    "active_tenant_id": str(row["active_tenant_id"]),
                    "active_user_name": str(row["active_user_name"]),
                    "active_role": str(row["active_role"]),
                    "is_active": bool(row["is_active"]),
                    "must_change_password": bool(row["must_change_password"]),
                    "is_demo": bool(row["session_is_demo"]) or bool(row["user_is_demo"]),
                    "expires_at": float(row["expires_at"]),
                }
            finally:
                self._close_if_needed(conn)

    def delete_auth_session(self, raw_token: str) -> None:
        """Verilen token'a ait oturumu SQLite'tan siler."""
        token_hash = hash_session_token(raw_token)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
            finally:
                self._close_if_needed(conn)

    def delete_user_sessions(self, user_id: str, keep_raw_token: Optional[str] = None) -> None:
        """Kullanıcının tüm oturumlarını (isteğe bağlı mevcut oturum hariç) sonlandırır."""
        keep_hash = hash_session_token(keep_raw_token) if keep_raw_token else None
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if keep_hash:
                        conn.execute(
                            "DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?",
                            (user_id, keep_hash),
                        )
                    else:
                        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
            finally:
                self._close_if_needed(conn)

    # ------------------------------------------------------------------
    # KALICI İŞ AKIŞI OTURUMLARI (WORKFLOW SESSIONS) & AUDIT EVENTS
    # ------------------------------------------------------------------
    def recover_stale_starting_workflows(self, max_age_seconds: int = 0) -> int:
        """
        Sunucu çökmesi/restart sonrası 'starting' durumunda asılı kalan kayıtları
        'failed' durumuna çekerek ürünün sonsuza dek kilitli kalmasını engeller.
        """
        cutoff_iso = (
            datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
        ).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if max_age_seconds <= 0:
                        cur = conn.execute(
                            """
                            UPDATE workflow_sessions
                            SET status = 'failed', current_step = 'failed', updated_at = ?
                            WHERE status = 'starting'
                            """,
                            (now_iso,),
                        )
                    else:
                        cur = conn.execute(
                            """
                            UPDATE workflow_sessions
                            SET status = 'failed', current_step = 'failed', updated_at = ?
                            WHERE status = 'starting' AND updated_at <= ?
                            """,
                            (now_iso, cutoff_iso),
                        )
                    return int(cur.rowcount)
            finally:
                self._close_if_needed(conn)

    def reserve_workflow_session(
        self,
        thread_id: str,
        tenant_id: str,
        product_id: str,
        initiated_by_user_id: Optional[str],
        mode: str = "offline",
        stale_starting_seconds: int = 60,
    ) -> dict:
        """
        DB partial unique index kullanarak (tenant_id, product_id) için tek aktif
        talep rezervasyonu yapar. Çökmüş eski 'starting' kayıtlarını önce kurtarır.
        """
        tid = _require_tenant_id(tenant_id)
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        cutoff_iso = (now_dt - timedelta(seconds=stale_starting_seconds)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE workflow_sessions
                        SET status = 'failed', current_step = 'failed', updated_at = ?
                        WHERE tenant_id = ? AND product_id = ? AND status = 'starting' AND updated_at <= ?
                        """,
                        (now_iso, tid, product_id, cutoff_iso),
                    )
                    try:
                        conn.execute(
                            """
                            INSERT INTO workflow_sessions (
                                thread_id, tenant_id, product_id, status, current_step, mode,
                                initiated_by_user_id, approved_by_user_id, payload_json, created_at, updated_at
                            ) VALUES (?, ?, ?, 'starting', 'starting', ?, ?, NULL, '{}', ?, ?)
                            """,
                            (thread_id, tid, product_id, mode, initiated_by_user_id, now_iso, now_iso),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ValueError(
                            f"'{product_id}' ürünü için zaten aktif veya onay bekleyen bir talep var."
                        ) from exc
                    conn.commit()
                    return {
                        "thread_id": thread_id,
                        "tenant_id": tid,
                        "product_id": product_id,
                        "status": "starting",
                        "current_step": "starting",
                        "mode": mode,
                        "initiated_by_user_id": initiated_by_user_id,
                        "approved_by_user_id": None,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    }
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def save_workflow_session(
        self,
        thread_id: str,
        tenant_id: str,
        product_id: str,
        status: str,
        current_step: str,
        mode: str,
        initiated_by_user_id: Optional[str],
        approved_by_user_id: Optional[str],
        payload: dict,
    ) -> None:
        """İş akışı oturumunun güncel özetini SQLite'a kalıcı olarak yazar/günceller."""
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO workflow_sessions (
                            thread_id, tenant_id, product_id, status, current_step, mode,
                            initiated_by_user_id, approved_by_user_id, payload_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(thread_id) DO UPDATE SET
                            status = excluded.status,
                            current_step = excluded.current_step,
                            mode = excluded.mode,
                            initiated_by_user_id = COALESCE(excluded.initiated_by_user_id, workflow_sessions.initiated_by_user_id),
                            approved_by_user_id = COALESCE(excluded.approved_by_user_id, workflow_sessions.approved_by_user_id),
                            payload_json = excluded.payload_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            thread_id,
                            tid,
                            product_id,
                            status,
                            current_step,
                            mode,
                            initiated_by_user_id,
                            approved_by_user_id,
                            payload_json,
                            now_iso,
                            now_iso,
                        ),
                    )
            finally:
                self._close_if_needed(conn)

    @staticmethod
    def _row_to_workflow_session(row: sqlite3.Row) -> dict:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        payload.update(
            {
                "thread_id": str(row["thread_id"]),
                "tenant_id": str(row["tenant_id"]),
                "product_id": str(row["product_id"]),
                "status": str(row["status"]),
                "current_step": str(row["current_step"]),
                "mode": str(row["mode"]),
                "initiated_by_user_id": row["initiated_by_user_id"],
                "initiated_by_username": row["initiated_by_user_id"],
                "approved_by_user_id": row["approved_by_user_id"],
                "updated_at": str(row["updated_at"]),
            }
        )
        return payload

    def set_pending_override_if_awaiting(
        self,
        tenant_id: str,
        thread_id: str,
        pending_override: dict,
    ) -> bool:
        """Oturum hâlâ 'awaiting_approval' ise pending_override bilgisini atomik olarak yazar."""
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT status, payload_json FROM workflow_sessions WHERE tenant_id = ? AND thread_id = ?",
                        (tid, thread_id),
                    ).fetchone()
                    if row is None or str(row["status"]) != "awaiting_approval":
                        conn.rollback()
                        return False
                    try:
                        payload = json.loads(row["payload_json"] or "{}")
                    except (TypeError, ValueError):
                        payload = {}
                    payload["pending_override"] = pending_override
                    payload["updated_at"] = now_iso
                    cur = conn.execute(
                        """
                        UPDATE workflow_sessions
                        SET payload_json = ?, updated_at = ?
                        WHERE tenant_id = ? AND thread_id = ? AND status = 'awaiting_approval'
                        """,
                        (json.dumps(payload, ensure_ascii=False), now_iso, tid, thread_id),
                    )
                    conn.commit()
                    return int(cur.rowcount) == 1
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def clear_pending_override_if_awaiting(self, tenant_id: str, thread_id: str) -> None:
        """Oturum yalnızca 'awaiting_approval' ise pending_override alanını güvenle siler."""
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT status, payload_json FROM workflow_sessions WHERE tenant_id = ? AND thread_id = ?",
                        (tid, thread_id),
                    ).fetchone()
                    if row is None or str(row["status"]) != "awaiting_approval":
                        conn.rollback()
                        return
                    try:
                        payload = json.loads(row["payload_json"] or "{}")
                    except (TypeError, ValueError):
                        payload = {}
                    if "pending_override" not in payload:
                        conn.rollback()
                        return
                    payload.pop("pending_override", None)
                    payload["updated_at"] = now_iso
                    conn.execute(
                        """
                        UPDATE workflow_sessions
                        SET payload_json = ?, updated_at = ?
                        WHERE tenant_id = ? AND thread_id = ? AND status = 'awaiting_approval'
                        """,
                        (json.dumps(payload, ensure_ascii=False), now_iso, tid, thread_id),
                    )
                    conn.commit()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def reject_workflow_session(
        self,
        tenant_id: str,
        thread_id: str,
        approved_by_user_id: Optional[str],
        approver_name: str,
        comment: str,
    ) -> dict:
        """
        Tek BEGIN IMMEDIATE transaction'ında sipariş olmadığını ve oturumun hâlâ
        'awaiting_approval' olduğunu doğrulayıp talebi 'rejected' durumuna alır.
        Aksi halde ValueError fırlatır; hiçbir değişiklik yapılmaz.
        """
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    po_row = conn.execute(
                        "SELECT order_id FROM purchase_orders WHERE tenant_id = ? AND thread_id = ?",
                        (tid, thread_id),
                    ).fetchone()
                    if po_row is not None:
                        raise ValueError(
                            "Bu talep için zaten bir sipariş oluşturulduğu için reddedilemez."
                        )

                    row = conn.execute(
                        "SELECT * FROM workflow_sessions WHERE tenant_id = ? AND thread_id = ?",
                        (tid, thread_id),
                    ).fetchone()
                    if row is None:
                        raise ValueError(f"'{thread_id}' talebi bulunamadı.")
                    if str(row["status"]) != "awaiting_approval":
                        raise ValueError(
                            f"'{thread_id}' talebi onay beklemiyor (mevcut durum: '{row['status']}')."
                        )

                    try:
                        payload = json.loads(row["payload_json"] or "{}")
                    except (TypeError, ValueError):
                        payload = {}
                    payload.pop("pending_override", None)
                    payload.update(
                        {
                            "thread_id": str(row["thread_id"]),
                            "tenant_id": str(row["tenant_id"]),
                            "product_id": str(row["product_id"]),
                            "status": "rejected",
                            "current_step": "rejected",
                            "mode": str(row["mode"]),
                            "initiated_by_user_id": row["initiated_by_user_id"],
                            "initiated_by_username": row["initiated_by_user_id"],
                            "approved_by_user_id": approved_by_user_id,
                            "logistics_order": None,
                            "approval": {
                                "status": "rejected",
                                "approver_name": approver_name,
                                "approver_user_id": approved_by_user_id,
                                "comment": comment,
                                "override_reason": None,
                                "approved_supplier_id": None,
                                "approved_grand_total": None,
                                "decided_at": now_iso,
                            },
                            "updated_at": now_iso,
                        }
                    )
                    cur = conn.execute(
                        """
                        UPDATE workflow_sessions
                        SET status = 'rejected',
                            current_step = 'rejected',
                            approved_by_user_id = ?,
                            payload_json = ?,
                            updated_at = ?
                        WHERE tenant_id = ? AND thread_id = ? AND status = 'awaiting_approval'
                        """,
                        (
                            approved_by_user_id,
                            json.dumps(payload, ensure_ascii=False),
                            now_iso,
                            tid,
                            thread_id,
                        ),
                    )
                    if int(cur.rowcount) != 1:
                        raise ValueError(
                            f"'{thread_id}' talebi onay beklemiyor; reddedilemedi."
                        )
                    conn.commit()
                    return payload
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def get_workflow_session(self, thread_id: str) -> Optional[dict]:
        """thread_id'ye göre kalıcı iş akışı oturumunu döndürür."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM workflow_sessions WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                return self._row_to_workflow_session(row) if row is not None else None
            finally:
                self._close_if_needed(conn)

    def list_workflow_sessions(self, tenant_id: str) -> list[dict]:
        """Şirketin tüm iş akışı oturumlarını en yeniden eskiye listeler."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM workflow_sessions
                    WHERE tenant_id = ?
                    ORDER BY updated_at DESC
                    """,
                    (tid,),
                ).fetchall()
                return [self._row_to_workflow_session(r) for r in rows]
            finally:
                self._close_if_needed(conn)

    def list_awaiting_workflows_with_existing_po(
        self,
        tenant_id: Optional[str] = None,
    ) -> list[tuple[dict, LogisticsOrder]]:
        """
        Siparişi (purchase_orders) zaten yazılmış ama oturumu hâlâ 'starting' veya
        'awaiting_approval' kalmış kayıtları (çökme artığı) döndürür.
        """
        with self._lock:
            conn = self._connect()
            try:
                base_sql = """
                    SELECT
                        ws.thread_id, ws.tenant_id, ws.product_id, ws.status AS ws_status,
                        ws.current_step, ws.mode, ws.initiated_by_user_id AS ws_initiated_by,
                        ws.approved_by_user_id AS ws_approved_by, ws.payload_json, ws.updated_at,
                        po.order_id, po.supplier_id, po.quantity, po.grand_total, po.currency,
                        po.status AS po_status, po.estimated_delivery_date, po.created_at AS po_created_at,
                        po.initiated_by_user_id AS po_initiated_by, po.approved_by_user_id AS po_approved_by
                    FROM workflow_sessions ws
                    INNER JOIN purchase_orders po
                        ON po.tenant_id = ws.tenant_id AND po.thread_id = ws.thread_id
                    WHERE ws.status IN ('starting', 'awaiting_approval')
                """
                if tenant_id is not None:
                    tid = _require_tenant_id(tenant_id)
                    rows = conn.execute(base_sql + " AND ws.tenant_id = ?", (tid,)).fetchall()
                else:
                    rows = conn.execute(base_sql).fetchall()

                out: list[tuple[dict, LogisticsOrder]] = []
                for r in rows:
                    ws_row = {
                        "thread_id": r["thread_id"],
                        "tenant_id": r["tenant_id"],
                        "product_id": r["product_id"],
                        "status": r["ws_status"],
                        "current_step": r["current_step"],
                        "mode": r["mode"],
                        "initiated_by_user_id": r["ws_initiated_by"],
                        "approved_by_user_id": r["ws_approved_by"],
                        "payload_json": r["payload_json"],
                        "updated_at": r["updated_at"],
                    }
                    ws_dict = self._row_to_workflow_session(ws_row)
                    po = LogisticsOrder(
                        order_id=str(r["order_id"]),
                        tenant_id=str(r["tenant_id"]),
                        product_id=str(r["product_id"]),
                        supplier_id=str(r["supplier_id"]),
                        quantity=int(r["quantity"]),
                        grand_total=float(r["grand_total"]),
                        currency=str(r["currency"]),
                        status=str(r["po_status"]),
                        estimated_delivery_date=str(r["estimated_delivery_date"]),
                        created_at=str(r["po_created_at"]),
                        initiated_by_user_id=r["po_initiated_by"],
                        approved_by_user_id=r["po_approved_by"],
                    )
                    out.append((ws_dict, po))
                return out
            finally:
                self._close_if_needed(conn)

    def complete_workflow_session_and_audit(
        self,
        tenant_id: str,
        thread_id: str,
        product_id: str,
        mode: str,
        initiated_by_user_id: Optional[str],
        approved_by_user_id: Optional[str],
        payload: dict,
        audit_events: list[dict],
    ) -> bool:
        """
        Tek BEGIN IMMEDIATE transaction'ında oturumun henüz 'completed' olmadığını
        doğrulayıp 'completed' yazar ve denetim olaylarını (supplier_changed,
        workflow_approved / workflow_recovered_completed) yalnızca BİR kez ekler.
        Zaten 'completed' ise False döner; hiçbir olay yazılmaz.
        """
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT status FROM workflow_sessions WHERE tenant_id = ? AND thread_id = ?",
                        (tid, thread_id),
                    ).fetchone()
                    if row is not None and str(row["status"]) == "completed":
                        conn.rollback()
                        return False

                    conn.execute(
                        """
                        INSERT INTO workflow_sessions (
                            thread_id, tenant_id, product_id, status, current_step, mode,
                            initiated_by_user_id, approved_by_user_id, payload_json, created_at, updated_at
                        ) VALUES (?, ?, ?, 'completed', 'order_created', ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(thread_id) DO UPDATE SET
                            status = 'completed',
                            current_step = 'order_created',
                            mode = excluded.mode,
                            initiated_by_user_id = COALESCE(excluded.initiated_by_user_id, workflow_sessions.initiated_by_user_id),
                            approved_by_user_id = COALESCE(excluded.approved_by_user_id, workflow_sessions.approved_by_user_id),
                            payload_json = excluded.payload_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            thread_id,
                            tid,
                            product_id,
                            mode,
                            initiated_by_user_id,
                            approved_by_user_id,
                            payload_json,
                            now_iso,
                            now_iso,
                        ),
                    )

                    existing_actions = {
                        str(r["action"])
                        for r in conn.execute(
                            "SELECT action FROM audit_events WHERE tenant_id = ? AND resource_id = ?",
                            (tid, thread_id),
                        ).fetchall()
                    }
                    has_completion_event = bool(
                        existing_actions & {"workflow_approved", "workflow_recovered_completed"}
                    )
                    for ev in audit_events:
                        act = str(ev["action"])
                        if act == "supplier_changed" and "supplier_changed" in existing_actions:
                            continue
                        if act in ("workflow_approved", "workflow_recovered_completed") and has_completion_event:
                            continue
                        conn.execute(
                            """
                            INSERT INTO audit_events (
                                tenant_id, actor_user_id, action, resource_type,
                                resource_id, reason, details_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                tid,
                                ev.get("actor_user_id"),
                                act,
                                ev.get("resource_type", "workflow"),
                                ev.get("resource_id", thread_id),
                                ev.get("reason", "") or "",
                                json.dumps(ev.get("details") or {}, ensure_ascii=False),
                                now_iso,
                            ),
                        )
                        existing_actions.add(act)
                        if act in ("workflow_approved", "workflow_recovered_completed"):
                            has_completion_event = True

                    conn.commit()
                    return True
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            finally:
                self._close_if_needed(conn)

    def clear_workflow_sessions(self) -> None:
        """Yalnızca demo reset sırasında kalıcı oturum özetlerini temizler."""
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM workflow_sessions")
            finally:
                self._close_if_needed(conn)

    def append_audit_event(
        self,
        tenant_id: str,
        actor_user_id: Optional[str],
        action: str,
        resource_type: str,
        resource_id: Optional[str] = None,
        reason: str = "",
        details: Optional[dict] = None,
    ) -> None:
        """Kim, ne, ne zaman, neden bilgisini audit_events tablosuna kalıcı ekler."""
        tid = _require_tenant_id(tenant_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO audit_events (
                            tenant_id, actor_user_id, action, resource_type,
                            resource_id, reason, details_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tid,
                            actor_user_id,
                            action,
                            resource_type,
                            resource_id,
                            reason or "",
                            json.dumps(details or {}, ensure_ascii=False),
                            now_iso,
                        ),
                    )
            finally:
                self._close_if_needed(conn)

    def list_audit_events(self, tenant_id: str, limit: int = 200) -> list[dict]:
        """Bir şirketin denetim kayıtlarını en yeniden eskiye döndürür."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, tenant_id, actor_user_id, action, resource_type,
                           resource_id, reason, details_json, created_at
                    FROM audit_events
                    WHERE tenant_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tid, limit),
                ).fetchall()
                out = []
                for r in rows:
                    item = dict(r)
                    try:
                        item["details"] = json.loads(item.pop("details_json") or "{}")
                    except (TypeError, ValueError):
                        item["details"] = {}
                    out.append(item)
                return out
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

    def list_supplier_names(self, tenant_id: str) -> dict[str, str]:
        """Belirtilen şirketin tedarikçi kodu -> firma adı sözlüğünü döndürür."""
        tid = _require_tenant_id(tenant_id)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT supplier_id, supplier_name FROM suppliers WHERE tenant_id = ?",
                    (tid,),
                ).fetchall()
                return {str(r["supplier_id"]): str(r["supplier_name"]) for r in rows}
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
        initiated_by_user_id: Optional[str] = None,
        approved_by_user_id: Optional[str] = None,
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
            initiated_by_user_id=initiated_by_user_id,
            approved_by_user_id=approved_by_user_id,
        )

        with self._lock:
            conn = self._connect()
            try:
                # Manuel write-transaction (BEGIN IMMEDIATE): Eşzamanlı iki bağlantı/süreç aynı anda
                # SELECT yapıp çift sipariş yazamasın veya reddedilmiş talebe sipariş açamasın.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if thread_id is not None:
                        ws_row = conn.execute(
                            """
                            SELECT status FROM workflow_sessions
                            WHERE tenant_id = ? AND thread_id = ?
                            """,
                            (tid, thread_id),
                        ).fetchone()
                        if ws_row is not None and str(ws_row["status"]) != "awaiting_approval":
                            raise ValueError(
                                f"'{thread_id}' talebi onay beklemiyor "
                                f"(mevcut durum: '{ws_row['status']}'); sipariş oluşturulmadı."
                            )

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
                                grand_total, currency, status, estimated_delivery_date,
                                created_at, thread_id, initiated_by_user_id, approved_by_user_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                order.initiated_by_user_id,
                                order.approved_by_user_id,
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
                       grand_total, currency, status, estimated_delivery_date, created_at,
                       initiated_by_user_id, approved_by_user_id
                FROM purchase_orders
                WHERE tenant_id = ? AND order_id = ?
                """,
                (tid, order_id),
            ).fetchone()
            return LogisticsOrder(**dict(row)) if row is not None else None
        finally:
            self._close_if_needed(conn)

    def get_purchase_order_by_thread(self, tenant_id: str, thread_id: str) -> Optional[LogisticsOrder]:
        """Belirli bir iş akışı (thread_id) için zaten oluşturulmuş sipariş varsa döndürür."""
        tid = _require_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT order_id, tenant_id, product_id, supplier_id, quantity,
                       grand_total, currency, status, estimated_delivery_date, created_at,
                       initiated_by_user_id, approved_by_user_id
                FROM purchase_orders
                WHERE tenant_id = ? AND thread_id = ?
                """,
                (tid, thread_id),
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
                       grand_total, currency, status, estimated_delivery_date, created_at,
                       initiated_by_user_id, approved_by_user_id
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
