# ==============================================================================
# WEB API SUNUCUSU — FASTAPI BACKEND (app.py)
# Amacı:
# 1) Şu ana kadar kurduğumuz 5 uzman ajanı, RAG motorunu, HITL onay kapısını,
#    RBAC güvenlik katmanını ve WorkflowTracer kara kutusunu HTTP uç noktalarına
#    (endpoint) bağlayarak tarayıcıdan erişilebilir hale getirmek.
# 2) Multi-Tenant + RBAC güvenliğini HTTP seviyesinde zorlamak: yetkisiz bir rol
#    (ör. viewer veya operator) ya da başka şirket (Cross-Tenant) işlem yaparsa
#    HTTP 403 Forbidden (Yetkisiz Erişim) yanıtı döndürmek.
#
# Kısa Python Rehberi:
# - FastAPI: Python fonksiyonlarını modern HTTP web API'sine dönüştüren sınıf.
# - HTTPException(status_code=403, detail=...): İstemciye anlamlı HTTP hata kodu döndürür.
# - BaseModel: Tarayıcıdan gelen JSON istek gövdesini otomatik doğrulayan Pydantic sınıfı.
# - StaticFiles / FileResponse: HTML, CSS ve JS dosyalarını tarayıcıya servis eden araçlar.
# - Path(__file__).resolve().parent.parent: Bu dosyanın bulunduğu klasörden src/web'e ulaşır.
# ==============================================================================

import hashlib
import hmac
import html
import mimetypes
import secrets
import threading
import time

# Windows ortamında .js dosyalarının 'text/plain' olarak sunulup X-Content-Type-Options: nosniff
# nedeniyle tarayıcıda engellenmesini önlemek için MIME tiplerini açıkça kaydediyoruz.
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, Field

from src.agents.contract_agent import run_contract_agent
from src.agents.procurement_agent import _match_supplier_contract_benefits
from src.config.llm_factory import _is_missing_key, get_llm
from src.config.settings import get_settings
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database, seed_database_if_empty
from src.eval import run_evaluation_suite
from src.schemas.models import ApprovalDecision, InventoryAnalysis
from src.graph import (
    build_procurement_graph,
    resume_procurement_approval,
    start_procurement_workflow,
)
from src.observability import WorkflowTracer
from src.rag import LocalDeterministicEmbeddingProvider, ingest_contracts, load_all_contract_chunks
from src.schemas import ProcurementState
from src.security import ROLE_PERMISSIONS, RoleType, TenantContext, authorize_tenant_action

# Proje içindeki src/web klasörünün kesin dosya yolu
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# Arayüzdeki şirket seçici için sabit şirket bilgileri
TENANT_CATALOG = {
    "tenant_alpha": {"tenant_id": "tenant_alpha", "name": "Alpha Endüstriyel Elektronik A.Ş."},
    "tenant_beta": {"tenant_id": "tenant_beta", "name": "Beta Medikal Cihazlar Ltd."},
}

def _hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """Parolayı rastgele tuz (salt) ile PBKDF2-HMAC-SHA256 kullanarak hashler."""
    actual_salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt, 100_000)
    return f"{actual_salt.hex()}:{digest.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    """Girilen parolayı sabit zamanlı karşılaştırma (hmac.compare_digest) ile doğrular."""
    try:
        salt_hex, digest_hex = stored_hash.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return hmac.compare_digest(actual, expected)


# Demo giriş ekranı için önceden tanımlı şirket kullanıcı hesapları (tuzlu hash ile)
DEMO_ACCOUNTS = {
    "alpha_admin": {
        "username": "alpha_admin",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_alpha",
        "user_name": "Selin Admin",
        "role": "admin",
    },
    "alpha_approver": {
        "username": "alpha_approver",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_alpha",
        "user_name": "Ahmet Müdür",
        "role": "approver",
    },
    "alpha_operator": {
        "username": "alpha_operator",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_alpha",
        "user_name": "Ece Operatör",
        "role": "operator",
    },
    "alpha_viewer": {
        "username": "alpha_viewer",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_alpha",
        "user_name": "Ali İzleyici",
        "role": "viewer",
    },
    "beta_admin": {
        "username": "beta_admin",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_beta",
        "user_name": "Burak Beta Admin",
        "role": "admin",
    },
    "beta_approver": {
        "username": "beta_approver",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_beta",
        "user_name": "Deniz Beta Müdür",
        "role": "approver",
    },
    "beta_operator": {
        "username": "beta_operator",
        "password_hash": _hash_password("1234"),
        "tenant_id": "tenant_beta",
        "user_name": "Mert Beta Operatör",
        "role": "operator",
    },
}


# ------------------------------------------------------------------------------
# HTTP İSTEK ŞEMALARI (Pydantic v2 Request Modelleri)
# Kimlik, rol ve şirket bilgisi asla istemciden alınmaz; oturumdan okunur.
# ------------------------------------------------------------------------------
class StartWorkflowRequest(BaseModel):
    """Tarayıcıdan 'Ajanları Başlat' butonuna basıldığında gelen JSON verisi."""

    product_id: str = Field(..., min_length=1, max_length=64)
    use_live_llm: bool = Field(default=False)


class ApprovalDecisionRequest(BaseModel):
    """Tarayıcıdan 'Onayla' veya 'Reddet' butonuna basıldığında gelen JSON verisi."""

    decision: Literal["approved", "rejected"]
    comment: Optional[str] = Field(default=None, max_length=500)


class ConsumeStockRequest(BaseModel):
    """Kontrol Merkezi'nde stok düşürme simülasyonu için gelen JSON verisi."""

    quantity: int = Field(..., gt=0, le=100_000, description="Düşülecek stok adedi")


class LoginRequest(BaseModel):
    """Kullanıcı girişi veya (yalnızca demo modunda) tek tıkla demo hesabı seçimi için istek modeli."""

    username: str = Field(..., min_length=1, max_length=64)
    password: Optional[str] = Field(default=None, max_length=128)
    quick_login: bool = Field(default=False)


class ImpersonateRequest(BaseModel):
    """Yalnızca demo modunda Admin rolünün rol/şirket geçişi yapmasını sağlayan istek modeli."""

    target_role: RoleType
    target_tenant_id: Optional[str] = Field(default=None, max_length=64)


# ------------------------------------------------------------------------------
# YARDIMCI DÖNÜŞTÜRÜCÜLER
# ------------------------------------------------------------------------------
def _serialize_state(
    thread_id: str,
    state: ProcurementState,
    tracer: WorkflowTracer,
    mode: str = "offline",
) -> dict:
    """LangGraph State nesnesini tarayıcının anlayacağı temiz JSON sözlüğüne çevirir."""
    inv = state.get("inventory_analysis")
    rec = state.get("recommendation")
    app_dec = state.get("approval")
    order = state.get("logistics_order")
    spans = [s.model_dump() for s in tracer.get_spans(thread_id=thread_id)]
    summary = tracer.get_trace_summary(thread_id=thread_id).model_dump()

    return {
        "thread_id": thread_id,
        "tenant_id": state["tenant_id"],
        "product_id": state["product_id"],
        "status": state["status"],
        "current_step": state["current_step"],
        "retry_count": state.get("retry_count", 0),
        "mode": mode,
        "inventory_analysis": inv.model_dump() if inv is not None else None,
        "recommendation": rec.model_dump() if rec is not None else None,
        "approval": app_dec.model_dump() if app_dec is not None else None,
        "logistics_order": order.model_dump() if order is not None else None,
        "audit_log": list(state.get("audit_log", [])),
        "errors": list(state.get("errors", [])),
        "spans": spans,
        "trace_summary": summary,
    }


class AppRuntime:
    """Uygulama boyunca veritabanı, RAG, Checkpointer ve Tracer bileşenlerini bir arada tutar."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        contracts_dir: Optional[str] = None,
        chroma_persist_dir: Optional[str] = None,
        demo_mode: Optional[bool] = None,
        session_ttl_seconds: Optional[int] = None,
    ) -> None:
        self.settings = get_settings()
        self.demo_mode: bool = (
            demo_mode if demo_mode is not None else self.settings.demo_mode
        )
        self.session_ttl_seconds: int = (
            session_ttl_seconds
            if session_ttl_seconds is not None
            else self.settings.session_ttl_seconds
        )
        self.login_max_attempts: int = self.settings.login_max_attempts
        self.login_window_seconds: int = self.settings.login_window_seconds

        resolved_db = db_path if db_path is not None else self.settings.database_path
        resolved_contracts = contracts_dir if contracts_dir is not None else self.settings.contracts_dir
        # Testlerde ":memory:" kullanıldığında ChromaDB'yi de bellek içi (None) tutarız
        resolved_chroma = (
            chroma_persist_dir
            if chroma_persist_dir is not None
            else (None if resolved_db == ":memory:" else self.settings.chroma_persist_dir)
        )

        self.repo = SQLiteRepository(db_path=resolved_db)
        seed_database_if_empty(self.repo)
        self.store, _ = ingest_contracts(
            contracts_dir=resolved_contracts,
            persist_directory=resolved_chroma,
            embedding_provider=LocalDeterministicEmbeddingProvider(),
        )
        self.tracer = WorkflowTracer()
        self.checkpointer = MemorySaver()
        self.offline_graph = build_procurement_graph(
            repo=self.repo,
            store=self.store,
            llm=None,
            checkpointer=self.checkpointer,
            tracer=self.tracer,
        )
        self.live_graph = None
        # Oturumların son durumlarını hızlı dashboard listesi için bellekte özetleriz
        self.sessions: dict[str, dict] = {}
        # Giriş yapan kullanıcıların doğrulanmış token -> oturum bilgisi haritası
        self.auth_sessions: dict[str, dict] = {}
        # IP / istemci bazlı başarısız giriş deneme zaman damgaları (rate limiting)
        self._login_attempts: dict[str, list[float]] = {}
        # Eşzamanlı onay yarışını (race condition) engelleyen thread_id bazlı kilitler
        self._decision_locks: dict[str, threading.Lock] = {}
        # Eşzamanlı workflow/start çağrıları için (tenant_id, product_id) atomik rezervasyon kümesi
        self._in_flight_starts: set[tuple[str, str]] = set()
        self._locks_guard = threading.Lock()

    def get_decision_lock(self, thread_id: str) -> threading.Lock:
        """Aynı thread_id için gelen eşzamanlı onay isteklerini atomik sıraya koyar."""
        with self._locks_guard:
            lock = self._decision_locks.get(thread_id)
            if lock is None:
                lock = threading.Lock()
                self._decision_locks[thread_id] = lock
            return lock

    def is_gemini_configured(self) -> bool:
        """Geçerli bir GEMINI_API_KEY tanımlıysa True döndürür."""
        return self.settings.llm_provider == "gemini" and not _is_missing_key(
            self.settings.gemini_api_key
        )

    def get_graph(self, use_live_llm: bool):
        """Seçilen moda göre offline veya canlı Gemini grafını döndürür."""
        if not use_live_llm:
            return self.offline_graph
        if self.live_graph is None:
            llm = get_llm(self.settings, temperature=0.0)
            self.live_graph = build_procurement_graph(
                repo=self.repo,
                store=self.store,
                llm=llm,
                checkpointer=self.checkpointer,
                tracer=self.tracer,
            )
        return self.live_graph

    def reset_demo(self) -> None:
        """Tüm demo verilerini, oturumları ve trace kayıtlarını temiz başlangıca döndürür."""
        seed_database(self.repo)
        self.tracer.clear()
        self.checkpointer = MemorySaver()
        self.offline_graph = build_procurement_graph(
            repo=self.repo,
            store=self.store,
            llm=None,
            checkpointer=self.checkpointer,
            tracer=self.tracer,
        )
        self.live_graph = None
        self.sessions.clear()

    def check_login_rate_limit(self, client_key: str) -> None:
        """Zaman penceresi içindeki başarısız giriş sayısı sınırı aştıysa 429 döndürür."""
        now = time.monotonic()
        cutoff = now - self.login_window_seconds
        recent = [ts for ts in self._login_attempts.get(client_key, []) if ts > cutoff]
        self._login_attempts[client_key] = recent
        if len(recent) >= self.login_max_attempts:
            raise HTTPException(
                status_code=429,
                detail="Çok fazla başarısız giriş denemesi. Lütfen bir süre sonra tekrar deneyin.",
            )

    def record_failed_login(self, client_key: str) -> None:
        """Başarısız giriş denemesini hız sınırı penceresine kaydeder."""
        now = time.monotonic()
        cutoff = now - self.login_window_seconds
        recent = [ts for ts in self._login_attempts.get(client_key, []) if ts > cutoff]
        recent.append(now)
        self._login_attempts[client_key] = recent

    def clear_login_attempts(self, client_key: str) -> None:
        """Başarılı giriş sonrası hız sınırı sayacını sıfırlar."""
        self._login_attempts.pop(client_key, None)

    def get_valid_session(self, authorization: Optional[str]) -> dict:
        """
        Bearer token'ı doğrular ve süresi dolmamış sunucu oturumunu döndürür.
        Token yoksa, geçersizse veya süresi dolmuşsa 401 fırlatır.
        """
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Kimlik doğrulama gerekli.")
        token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Kimlik doğrulama gerekli.")
        session = self.auth_sessions.get(token)
        if session is None:
            raise HTTPException(status_code=401, detail="Oturum geçersiz veya süresi dolmuş.")
        if time.time() > session["expires_at"]:
            self.auth_sessions.pop(token, None)
            raise HTTPException(status_code=401, detail="Oturum süresi doldu; lütfen tekrar giriş yapın.")
        return session

    def resolve_context(
        self,
        authorization: Optional[str],
        requested_tenant_id: Optional[str] = None,
    ) -> TenantContext:
        """
        Yalnızca sunucudaki doğrulanmış oturumdan kimlik kartı (TenantContext) üretir.
        İstemciden gelen rol/kullanıcı adı asla kabul edilmez.
        """
        session = self.get_valid_session(authorization)
        if requested_tenant_id is not None and session["active_tenant_id"] != requested_tenant_id:
            raise PermissionError(
                f"Cross-Tenant yetki ihlali: Oturumunuz '{session['active_tenant_id']}' "
                f"şirketine ait; '{requested_tenant_id}' verisine erişemezsiniz!"
            )
        return TenantContext(
            tenant_id=session["active_tenant_id"],
            user_name=session["active_user_name"],
            role=session["active_role"],
        )


def create_app(
    db_path: Optional[str] = None,
    contracts_dir: Optional[str] = None,
    chroma_persist_dir: Optional[str] = None,
    demo_mode: Optional[bool] = None,
    session_ttl_seconds: Optional[int] = None,
) -> FastAPI:
    """FastAPI uygulamasını kurar, tüm API uç noktalarını ve statik web dosyalarını bağlar."""
    runtime = AppRuntime(
        db_path=db_path,
        contracts_dir=contracts_dir,
        chroma_persist_dir=chroma_persist_dir,
        demo_mode=demo_mode,
        session_ttl_seconds=session_ttl_seconds,
    )
    app = FastAPI(
        title="Multi-Tenant Agentic Procurement SaaS",
        description="5 Uzman Ajan + Hybrid RAG + HITL + RBAC + Observability Web Demo API",
        version="0.1.0",
        docs_url="/docs" if runtime.demo_mode else None,
        redoc_url="/redoc" if runtime.demo_mode else None,
        openapi_url="/openapi.json" if runtime.demo_mode else None,
    )
    # Testlerde runtime durumuna kolay erişim için app.state üzerinde saklıyoruz
    app.state.runtime = runtime

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        """Tüm HTTP yanıtlarına temel güvenlik başlıklarını (CSP, X-Frame-Options vb.) ekler."""
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "frame-src 'self' blob:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # Statik CSS / JS dosyalarını /static adresinden sun
    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    @app.get("/orders", include_in_schema=False)
    @app.get("/contracts", include_in_schema=False)
    @app.get("/eval", include_in_schema=False)
    def serve_index():
        """Tüm ön yüz sayfaları (/, /orders, /contracts, /eval) için SaaS kabuğunu sunar."""
        index_path = WEB_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Web arayüzü (index.html) bulunamadı.")
        return FileResponse(str(index_path))

    @app.get("/api/health")
    def health_check() -> dict:
        """Sunucunun ayakta olduğunu, demo modunu ve Gemini API anahtarı durumunu bildirir."""
        return {
            "status": "ok",
            "demo_mode": runtime.demo_mode,
            "gemini_configured": runtime.is_gemini_configured(),
            "tenants": list(TENANT_CATALOG.values()),
        }

    @app.get("/api/auth/accounts")
    def list_demo_accounts() -> dict:
        """Yalnızca DEMO_MODE=true iken giriş ekranındaki hızlı demo hesaplarını listeler."""
        if not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken demo hesap listesi erişime kapalıdır.",
            )
        return {
            "accounts": [
                {
                    "username": acc["username"],
                    "tenant_id": acc["tenant_id"],
                    "user_name": acc["user_name"],
                    "role": acc["role"],
                }
                for acc in DEMO_ACCOUNTS.values()
            ]
        }

    @app.post("/api/auth/login")
    def login_endpoint(payload: LoginRequest, request: Request) -> dict:
        """Kullanıcıyı tuzlu parola hashi ve hız sınırı (rate limit) ile doğrular."""
        client_key = request.client.host if request.client else "unknown"
        runtime.check_login_rate_limit(client_key)

        if payload.quick_login and not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken hızlı giriş kullanılamaz.",
            )

        account = DEMO_ACCOUNTS.get(payload.username.strip())
        if account is None:
            runtime.record_failed_login(client_key)
            raise HTTPException(status_code=401, detail="Geçersiz kullanıcı adı veya şifre.")

        if not payload.quick_login:
            if not payload.password or not _verify_password(payload.password, account["password_hash"]):
                runtime.record_failed_login(client_key)
                raise HTTPException(status_code=401, detail="Geçersiz kullanıcı adı veya şifre.")

        runtime.clear_login_attempts(client_key)
        token = secrets.token_urlsafe(24)
        session_data = {
            "base_username": account["username"],
            "base_tenant_id": account["tenant_id"],
            "base_user_name": account["user_name"],
            "base_role": account["role"],
            "active_tenant_id": account["tenant_id"],
            "active_user_name": account["user_name"],
            "active_role": account["role"],
            "expires_at": time.time() + runtime.session_ttl_seconds,
        }
        runtime.auth_sessions[token] = session_data
        return {"token": token, **session_data}

    @app.post("/api/auth/impersonate")
    def impersonate_endpoint(
        payload: ImpersonateRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """
        Yalnızca DEMO_MODE=true iken ve 'admin' olarak giriş yapmış kullanıcının
        roller/şirketler arasında geçiş yapmasına izin verir.
        """
        if not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken rol veya şirket geçişi yapılamaz.",
            )

        session = runtime.get_valid_session(authorization)

        if session["base_role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail=(
                    f"RBAC Yetki İhlali: '{session['base_user_name']}' (rol='{session['base_role']}') "
                    "başka bir role geçiş yapamaz! Yalnızca 'admin' kullanıcılar rol simülasyonu yapabilir."
                ),
            )

        target_tenant = payload.target_tenant_id or session["active_tenant_id"]
        if target_tenant not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{target_tenant}'")

        role_names = {
            "viewer": "İzleyici (Admin Demo)",
            "operator": "Operatör (Admin Demo)",
            "approver": "Onay Yetkilisi (Admin Demo)",
            "admin": session["base_user_name"],
        }
        session["active_role"] = payload.target_role
        session["active_tenant_id"] = target_tenant
        session["active_user_name"] = role_names[payload.target_role]
        token = authorization.split(" ", 1)[1].strip() if authorization else ""
        return {"token": token, **session}

    @app.post("/api/auth/logout")
    def logout_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Kullanıcının aktif oturum token'ını sunucudan siler."""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
            runtime.auth_sessions.pop(token, None)
        return {"status": "logged_out"}

    @app.get("/api/tenants/{tenant_id}/dashboard")
    def get_tenant_dashboard(
        tenant_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Seçilen şirketin ürünlerini, aktif oturumlarını ve resmi siparişlerini döndürür."""
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="view",
                resource_tenant_id=tenant_id,
                resource_label="şirket paneli",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        products = runtime.repo.list_products(tenant_id)
        product_rows = [
            {
                **p.model_dump(),
                "is_critical": p.current_stock <= p.reorder_point,
            }
            for p in products
        ]
        orders = [o.model_dump() for o in runtime.repo.list_purchase_orders(tenant_id)]
        # Yalnızca bu şirkete ait oturumları en yeniden eskiye sırala
        tenant_sessions = [
            s for s in reversed(list(runtime.sessions.values())) if s["tenant_id"] == tenant_id
        ]

        return {
            "tenant": TENANT_CATALOG[tenant_id],
            "gemini_configured": runtime.is_gemini_configured(),
            "products": product_rows,
            "sessions": tenant_sessions,
            "orders": orders,
        }

    @app.post("/api/workflows/start")
    def start_workflow_endpoint(
        payload: StartWorkflowRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Kritik ürün için 5 ajanlı satın alma sürecini başlatır (HITL noktasında duraklar)."""
        try:
            session = runtime.get_valid_session(authorization)
            ctx = runtime.resolve_context(authorization)

            # Aynı (tenant_id, product_id) için grafı çalıştırmadan ÖNCE atomik rezervasyon al
            product_key = (ctx.tenant_id, payload.product_id)
            with runtime._locks_guard:
                active_pending = next(
                    (
                        s for s in runtime.sessions.values()
                        if s.get("tenant_id") == ctx.tenant_id
                        and s.get("product_id") == payload.product_id
                        and s.get("status") == "awaiting_approval"
                    ),
                    None,
                )
                if active_pending is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"'{payload.product_id}' ürünü için zaten onay bekleyen bir sipariş talebi "
                            f"var ({active_pending['thread_id']}). Önce onu onaylayın veya reddedin."
                        ),
                    )
                if product_key in runtime._in_flight_starts:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"'{payload.product_id}' ürünü için şu anda başlatılmakta olan "
                            "başka bir satın alma süreci var. Lütfen birkaç saniye sonra tekrar kontrol edin."
                        ),
                    )
                runtime._in_flight_starts.add(product_key)

            try:
                graph = runtime.get_graph(use_live_llm=payload.use_live_llm)
                mode = "live_gemini" if payload.use_live_llm else "offline"
                thread_id, state = start_procurement_workflow(
                    graph=graph,
                    tenant_id=ctx.tenant_id,
                    product_id=payload.product_id,
                    max_retries=runtime.settings.max_procurement_retries,
                    context=ctx,
                )
                serialized = _serialize_state(
                    thread_id=thread_id,
                    state=state,
                    tracer=runtime.tracer,
                    mode=mode,
                )
                serialized["initiated_by_username"] = session["base_username"]
                serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
                runtime.sessions[thread_id] = serialized
                return serialized
            finally:
                # Hata alsa da awaiting_approval dışında bitse de rezervasyonu güvenli şekilde serbest bırak
                with runtime._locks_guard:
                    runtime._in_flight_starts.discard(product_key)
        except HTTPException:
            raise
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/workflows/{thread_id}/decision")
    def decide_workflow_endpoint(
        thread_id: str,
        payload: ApprovalDecisionRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Duraklatılmış oturumu atomik kilit, SoD ve RBAC + Cross-Tenant kontrolüyle onaylar/reddeder."""
        with runtime.get_decision_lock(thread_id):
            existing = runtime.sessions.get(thread_id)
            use_live = bool(existing and existing.get("mode") == "live_gemini")
            try:
                session = runtime.get_valid_session(authorization)
                ctx = runtime.resolve_context(authorization)

                # Önce RBAC rol kontrolü: Yalnızca approver/admin onay ekranında karar verebilir
                if ctx.role not in ("approver", "admin"):
                    raise PermissionError(
                        f"Rol yetki ihlali (RBAC): '{ctx.user_name}' (rol='{ctx.role}') "
                        "'approve_order' işlemini yapma yetkisine sahip değil!"
                    )

                # Cross-Tenant kontrolü: Bayat onay kontrolünden ÖNCE çalışmalı (403 dönmeli!)
                if existing is not None and existing.get("tenant_id") != ctx.tenant_id:
                    raise PermissionError(
                        f"Cross-Tenant yetki ihlali: '{thread_id}' süreci '{existing.get('tenant_id')}' "
                        f"şirketine ait; '{ctx.tenant_id}' yetkilisi onay/red veremez!"
                    )

                # Görevler Ayrılığı (Separation of Duties): Başlatan kişi kendi sürecini onaylayamaz!
                # Yalnızca DEMO_MODE=true iken tek-admin demo akışı için istisna tanınır.
                if (
                    existing is not None
                    and existing.get("initiated_by_username") == session["base_username"]
                    and not (runtime.demo_mode and session["base_role"] == "admin")
                ):
                    raise PermissionError(
                        "Görevler ayrılığı (SoD) ihlali: Kendi başlattığınız satın alma sürecini onaylayamazsınız!"
                    )

                # Yalnızca 'awaiting_approval' durumundaki talepler onaylanabilir veya reddedilebilir
                if existing is not None and existing.get("status") != "awaiting_approval":
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"'{thread_id}' talebi onay beklemiyor "
                            f"(mevcut durum: '{existing.get('status')}')."
                        ),
                    )

                graph = runtime.get_graph(use_live_llm=use_live)

                # Bayat onay (Stale approval) kontrolü: Onay anında fiyat, geçerlilik, teslim süresi,
                # para birimi, MOQ, sözleşme indirimi ve ihtiyaç miktarı yeniden doğrulanır.
                if payload.decision == "approved" and existing is not None and existing.get("recommendation"):
                    rec_data = existing["recommendation"]
                    prod_id = existing["product_id"]
                    sel_sup_id = rec_data["selected_supplier_id"]
                    quoted_unit_price = float(rec_data["cost_breakdown"]["unit_price"])
                    quoted_currency = str(rec_data["cost_breakdown"]["currency"]).strip().upper()
                    quoted_discount = float(rec_data["cost_breakdown"]["discount_rate"])
                    quoted_lead_time = int(rec_data["expected_delivery_days"])
                    rec_qty = int(rec_data["quantity"])

                    # Önceki MOQ değerini compared_suppliers listesinden oku
                    prev_comp = next(
                        (
                            c for c in (rec_data.get("compared_suppliers") or [])
                            if c.get("supplier_id") == sel_sup_id
                        ),
                        None,
                    )
                    quoted_moq = int(prev_comp["moq"]) if prev_comp and prev_comp.get("moq") is not None else None

                    product_now = runtime.repo.get_product(ctx.tenant_id, prod_id)
                    stale_reasons: list[str] = []
                    if product_now is None:
                        stale_reasons.append(f"Ürün ('{prod_id}') artık envanterde bulunmuyor.")
                    else:
                        open_qty_now = runtime.repo.get_open_order_quantity(ctx.tenant_id, prod_id)
                        required_qty_now = max(0, product_now.target_stock - (product_now.current_stock + open_qty_now))
                        # İhtiyaç onaylanan miktardan BÜYÜK veya EŞİTSE onaya izin ver (ör. 1 adet tüketim).
                        # Yalnızca ihtiyaç onaylanan miktarın ALTINA düştüyse iptal et.
                        if required_qty_now < rec_qty:
                            stale_reasons.append(
                                f"Gerekli sipariş miktarı onaylanan miktarın altına düşmüş "
                                f"(onaylanan: {rec_qty} adet, güncel ihtiyaç: {required_qty_now} adet; "
                                f"stok={product_now.current_stock}, açık sipariş={open_qty_now})."
                            )

                    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    quotes_now = runtime.repo.get_supplier_quotes(ctx.tenant_id, prod_id)
                    quote_now = next((q for q in quotes_now if q.supplier_id == sel_sup_id), None)
                    if quote_now is None:
                        stale_reasons.append(f"Seçilen tedarikçinin ('{sel_sup_id}') teklifi artık mevcut değil.")
                    else:
                        if quote_now.valid_until < today_str:
                            stale_reasons.append(
                                f"Seçilen tedarikçinin teklif süresi dolmuş ({quote_now.valid_until})."
                            )
                        if abs(float(quote_now.unit_price) - quoted_unit_price) > 1e-6:
                            stale_reasons.append(
                                f"Birim fiyat değişmiş (eski: {quoted_unit_price}, güncel: {quote_now.unit_price})."
                            )
                        if int(quote_now.lead_time_days) != quoted_lead_time:
                            stale_reasons.append(
                                f"Teslim süresi değişmiş (eski: {quoted_lead_time} gün, güncel: {quote_now.lead_time_days} gün)."
                            )
                        if str(quote_now.currency).strip().upper() != quoted_currency:
                            stale_reasons.append(
                                f"Para birimi değişmiş (eski: {quoted_currency}, güncel: {quote_now.currency})."
                            )
                        if quoted_moq is not None and int(quote_now.moq) != quoted_moq:
                            stale_reasons.append(
                                f"Minimum sipariş adedi (MOQ) değişmiş (eski: {quoted_moq}, güncel: {quote_now.moq})."
                            )
                        elif rec_qty < int(quote_now.moq):
                            stale_reasons.append(
                                f"Sipariş miktarı ({rec_qty}) güncel MOQ ({quote_now.moq}) altında kaldı."
                            )

                        # Sözleşme indirimini deterministik olarak yeniden hesapla ve doğrula
                        inv_snapshot = existing.get("inventory_analysis")
                        inv_obj = (
                            InventoryAnalysis(**inv_snapshot)
                            if isinstance(inv_snapshot, dict)
                            else None
                        )
                        recheck_contract = run_contract_agent(
                            state={
                                "tenant_id": ctx.tenant_id,
                                "product_id": prod_id,
                                "supplier_quotes": [quote_now],
                                "inventory_analysis": inv_obj,
                            },
                            store=runtime.store,
                            llm=None,
                            repo=runtime.repo,
                        )
                        fresh_discount, _, _ = _match_supplier_contract_benefits(
                            supplier_id=sel_sup_id,
                            clauses=recheck_contract.get("contract_clauses") or [],
                            product_id=prod_id,
                        )
                        if abs(fresh_discount - quoted_discount) > 1e-6:
                            stale_reasons.append(
                                f"Sözleşme indirim oranı değişmiş (eski: %{quoted_discount}, güncel: %{fresh_discount})."
                            )

                    if stale_reasons:
                        reason_text = " ".join(stale_reasons)
                        existing["status"] = "cancelled"
                        existing["errors"] = list(existing.get("errors") or []) + [
                            f"Bayat onay engellendi: {reason_text}"
                        ]
                        existing["updated_at"] = datetime.now(timezone.utc).isoformat()
                        runtime.sessions[thread_id] = existing
                        # Graf thread'ini de kapat ki fiyat eski haline dönse bile tekrar onaylanamasın
                        graph_config = {"configurable": {"thread_id": thread_id}}
                        graph.update_state(
                            graph_config,
                            {
                                "status": "cancelled",
                                "current_step": "cancelled",
                                "approval": ApprovalDecision(
                                    status="rejected",
                                    approver_name="Sistem",
                                    comment=f"Bayat onay nedeniyle kapatıldı: {reason_text}",
                                ),
                            },
                            as_node="reject_order",
                        )
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"Onay bekleyen teklif güncelliğini yitirdi; sipariş oluşturulmadı ve "
                                f"eski talep kapatıldı. Lütfen yeni bir karşılaştırma başlatın. ({reason_text})"
                            ),
                        )
                final_state = resume_procurement_approval(
                    graph=graph,
                    thread_id=thread_id,
                    tenant_id=ctx.tenant_id,
                    decision=payload.decision,
                    approver_name=ctx.user_name,
                    comment=payload.comment,
                    context=ctx,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            mode = existing.get("mode", "offline") if existing else "offline"
            serialized = _serialize_state(
                thread_id=thread_id,
                state=final_state,
                tracer=runtime.tracer,
                mode=mode,
            )
            if existing is not None and "initiated_by_username" in existing:
                serialized["initiated_by_username"] = existing["initiated_by_username"]
            serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
            runtime.sessions[thread_id] = serialized
            return serialized

    @app.get("/api/traces/{thread_id}")
    def get_trace_endpoint(
        thread_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Belirli bir oturuma ait ajan süre çubuğu (WorkflowTracer) kayıtlarını döndürür."""
        try:
            ctx = runtime.resolve_context(authorization)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        session = runtime.sessions.get(thread_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Oturum bulunamadı: '{thread_id}'")
        if session["tenant_id"] != ctx.tenant_id:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Cross-Tenant iz erişim engeli: '{thread_id}' oturumu "
                    f"'{session['tenant_id']}' şirketine aittir."
                ),
            )
        spans = [
            s.model_dump()
            for s in runtime.tracer.get_spans(thread_id=thread_id, tenant_id=ctx.tenant_id)
        ]
        summary = runtime.tracer.get_trace_summary(
            thread_id=thread_id,
            tenant_id=ctx.tenant_id,
        ).model_dump()
        return {"thread_id": thread_id, "summary": summary, "spans": spans}

    @app.get("/api/tenants/{tenant_id}/contracts")
    def get_tenant_contracts(
        tenant_id: str,
        query: Optional[str] = Query(default=None, max_length=300),
        active_only: bool = Query(default=True),
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """
        Seçilen şirketin sözleşmelerini listeler ve opsiyonel 'query' parametresiyle
        ChromaDB + BM25 + RRF Hibrit RAG aramasını canlı test eder.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="view",
                resource_tenant_id=tenant_id,
                resource_label="sözleşme arşivi",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Şirkete ait tüm sözleşme parçalarını belge bazında özetle (tenant izolasyonlu)
        all_chunks = [
            c
            for c in load_all_contract_chunks(runtime.settings.contracts_dir)
            if c.tenant_id == tenant_id
        ]
        grouped: dict[str, dict] = {}
        for chunk in all_chunks:
            doc = grouped.setdefault(
                chunk.contract_id,
                {
                    "contract_id": chunk.contract_id,
                    "supplier_id": chunk.supplier_id,
                    "supplier_name": chunk.supplier_name,
                    "source_file": chunk.source_file,
                    "status": chunk.status,
                    "effective_year": chunk.effective_year,
                    "clause_count": 0,
                    "clauses": [],
                },
            )
            doc["clause_count"] += 1
            doc["clauses"].append(
                {
                    "clause_number": chunk.clause_number,
                    "title": chunk.title,
                    "citation": chunk.citation,
                }
            )

        search_results = []
        if query and query.strip():
            hits = runtime.store.hybrid_search(
                tenant_id=tenant_id,
                query=query.strip(),
                active_only=active_only,
                top_k=5,
            )
            search_results = [
                {
                    "contract_id": h.chunk.contract_id,
                    "supplier_id": h.chunk.supplier_id,
                    "status": h.chunk.status,
                    "clause_number": h.chunk.clause_number,
                    "title": h.chunk.title,
                    "citation": h.chunk.citation,
                    "rrf_score": round(h.rrf_score, 4),
                    "vector_rank": h.vector_rank,
                    "bm25_rank": h.bm25_rank,
                    "excerpt": h.chunk.text[:260],
                }
                for h in hits
            ]

        return {
            "tenant_id": tenant_id,
            "contracts": list(grouped.values()),
            "search_results": search_results,
        }

    @app.get("/api/tenants/{tenant_id}/contracts/{contract_id}")
    def get_contract_full_text(
        tenant_id: str,
        contract_id: str,
        download: bool = Query(default=False),
        authorization: Optional[str] = Header(default=None),
    ):
        """
        Seçilen sözleşmenin tüm maddelerini ve ham Markdown metnini döndürür.
        download=true verilirse .md dosyası olarak indirilebilir yanıt üretir.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="view",
                resource_tenant_id=tenant_id,
                resource_label="sözleşme detayı",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        chunks = [
            c
            for c in load_all_contract_chunks(runtime.settings.contracts_dir)
            if c.tenant_id == tenant_id and c.contract_id == contract_id
        ]
        if not chunks:
            raise HTTPException(
                status_code=404,
                detail=f"'{tenant_id}' şirketi için '{contract_id}' sözleşmesi bulunamadı.",
            )

        source_file = chunks[0].source_file
        raw_path = Path(runtime.settings.contracts_dir) / source_file
        full_text = raw_path.read_text(encoding="utf-8") if raw_path.exists() else "\n\n".join(
            c.text for c in chunks
        )

        if download:
            return PlainTextResponse(
                content=full_text,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{source_file}"'},
            )

        return {
            "tenant_id": tenant_id,
            "contract_id": contract_id,
            "supplier_id": chunks[0].supplier_id,
            "supplier_name": chunks[0].supplier_name,
            "status": chunks[0].status,
            "effective_year": chunks[0].effective_year,
            "source_file": source_file,
            "full_text": full_text,
            "clauses": [
                {
                    "clause_number": c.clause_number,
                    "title": c.title,
                    "text": c.text,
                    "citation": c.citation,
                }
                for c in chunks
            ],
        }

    @app.post("/api/tenants/{tenant_id}/products/{product_id}/consume")
    def consume_stock_endpoint(
        tenant_id: str,
        product_id: str,
        payload: ConsumeStockRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Canlı sunumda stok düşürme simülasyonu yaparak ürünü kritik eşiğe indirir."""
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="start_workflow",
                resource_tenant_id=tenant_id,
                resource_label="stok hareketi",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        updated = runtime.repo.consume_product_stock(
            tenant_id=tenant_id,
            product_id=product_id,
            quantity=payload.quantity,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Ürün bulunamadı: '{product_id}'")

        return {
            **updated.model_dump(),
            "is_critical": updated.current_stock <= updated.reorder_point,
        }

    @app.get("/api/tenants/{tenant_id}/orders/{order_id}/document", response_class=HTMLResponse)
    def get_purchase_order_document(
        tenant_id: str,
        order_id: str,
        authorization: Optional[str] = Header(default=None),
    ):
        """
        Kurumsal Satın Alma Emri (Purchase Order - PO) belgesini yazdırılabilir /
        PDF olarak kaydedilebilir resmi A4 HTML formatında üretir.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="view",
                resource_tenant_id=tenant_id,
                resource_label="resmi sipariş belgesi",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        order = runtime.repo.get_purchase_order(tenant_id=tenant_id, order_id=order_id)
        if order is None:
            raise HTTPException(status_code=404, detail=f"Sipariş bulunamadı: '{order_id}'")

        product = runtime.repo.get_product(tenant_id=tenant_id, product_id=order.product_id)
        product_name = product.name if product is not None else order.product_id
        tenant_name = TENANT_CATALOG[tenant_id]["name"]

        esc_order_id = html.escape(order.order_id)
        esc_tenant_name = html.escape(tenant_name)
        esc_tenant_id = html.escape(order.tenant_id)
        esc_supplier_id = html.escape(order.supplier_id)
        esc_product_id = html.escape(order.product_id)
        esc_product_name = html.escape(product_name)
        esc_currency = html.escape(order.currency)
        esc_delivery = html.escape(order.estimated_delivery_date)
        esc_created = html.escape(order.created_at[:10])
        esc_status = html.escape(order.status.upper())

        html_doc = f"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <title>Resmi Satın Alma Emri — {esc_order_id}</title>
  <style>
    body {{ font-family: "Segoe UI", Arial, sans-serif; color: #0f172a; margin: 36px; }}
    .po-header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #0f172a; padding-bottom: 14px; margin-bottom: 24px; }}
    .po-title {{ font-size: 22px; font-weight: 700; margin: 0; }}
    .po-meta {{ text-align: right; font-size: 13px; color: #334155; }}
    .box-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; margin-bottom: 24px; }}
    .box {{ border: 1px solid #cbd5e1; border-radius: 8px; padding: 14px; background: #f8fafc; }}
    .box h3 {{ margin: 0 0 6px; font-size: 12px; color: #475569; text-transform: uppercase; }}
    table {{ width: 100%; border-collapse: collapse; margin-bottom: 24px; }}
    th, td {{ border: 1px solid #cbd5e1; padding: 10px 12px; text-align: left; font-size: 13px; }}
    th {{ background: #e2e8f0; }}
    .total-box {{ text-align: right; font-size: 18px; font-weight: 700; margin-bottom: 28px; }}
    .print-bar {{ margin-bottom: 20px; }}
    @media print {{ .print-bar {{ display: none; }} body {{ margin: 18px; }} }}
  </style>
</head>
<body>
  <div class="print-bar">
    <button id="printPoBtn" type="button" style="padding:8px 16px; background:#0284c7; color:#fff; border:none; border-radius:6px; cursor:pointer; font-weight:600;">
      PDF Olarak Kaydet / Yazdır
    </button>
  </div>
  <div class="po-header">
    <div>
      <h1 class="po-title">RESMİ SATIN ALMA EMRİ (PURCHASE ORDER)</h1>
      <div>{esc_tenant_name}</div>
    </div>
    <div class="po-meta">
      <div><strong>Sipariş No:</strong> {esc_order_id}</div>
      <div><strong>Tarih:</strong> {esc_created}</div>
      <div><strong>Durum:</strong> {esc_status}</div>
    </div>
  </div>
  <div class="box-grid">
    <div class="box">
      <h3>Alıcı Şirket (Tenant)</h3>
      <div><strong>{esc_tenant_name}</strong></div>
      <div>Tenant ID: {esc_tenant_id}</div>
    </div>
    <div class="box">
      <h3>Tedarikçi Firma</h3>
      <div><strong>Tedarikçi Kodu: {esc_supplier_id}</strong></div>
      <div>Tahmini Teslimat: {esc_delivery}</div>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>Ürün Kodu</th>
        <th>Ürün Tanımı</th>
        <th>Miktar</th>
        <th>Genel Toplam (KDV Dahil)</th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td>{esc_product_id}</td>
        <td>{esc_product_name}</td>
        <td>{order.quantity} adet</td>
        <td><strong>{order.grand_total} {esc_currency}</strong></td>
      </tr>
    </tbody>
  </table>
  <div class="total-box">GENEL TOPLAM: {order.grand_total} {esc_currency}</div>
  <p style="font-size:12px; color:#64748b;">
    Bu belge ProcureAI Multi-Tenant SaaS platformu tarafından Human-in-the-Loop (HITL) yetkili onayı sonrası otomatik oluşturulmuştur.
  </p>
  <script src="/static/print.js"></script>
</body>
</html>"""
        return HTMLResponse(content=html_doc)

    @app.post("/api/tenants/{tenant_id}/orders/{order_id}/receive")
    def receive_order_endpoint(
        tenant_id: str,
        order_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Açık bir siparişi teslim alındı ('delivered') olarak kapatır ve stoğu artırır."""
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="start_workflow",
                resource_tenant_id=tenant_id,
                resource_label="mal kabul işlemi",
            )
            updated_order = runtime.repo.receive_purchase_order(
                tenant_id=tenant_id,
                order_id=order_id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        if updated_order is None:
            raise HTTPException(status_code=404, detail=f"Sipariş bulunamadı: '{order_id}'")

        return updated_order.model_dump()

    @app.post("/api/eval/run")
    def run_eval_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Geçerli oturumla Eval karnesini canlı çalıştırıp döndürür."""
        try:
            runtime.resolve_context(authorization)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        report = run_evaluation_suite(contracts_dir=runtime.settings.contracts_dir)
        return {
            "report": report.model_dump(),
            "rbac_matrix": {role: sorted(perms) for role, perms in ROLE_PERMISSIONS.items()},
        }

    @app.post("/api/demo/reset")
    def reset_demo_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Yalnızca DEMO_MODE=true iken ve 'admin' rolüyle veritabanını başa sarar."""
        if not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken veritabanı sıfırlanamaz.",
            )
        try:
            ctx = runtime.resolve_context(authorization)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if ctx.role != "admin":
            raise HTTPException(
                status_code=403,
                detail="RBAC Yetki İhlali: Yalnızca 'admin' rolü demoyu sıfırlayabilir.",
            )
        runtime.reset_demo()
        return {"status": "reset_ok", "message": "Demo veritabanı ve oturumlar sıfırlandı."}

    return app


# "uvicorn src.api.app:app --reload" komutuyla doğrudan çalıştırılabilen varsayılan uygulama
app = create_app()
