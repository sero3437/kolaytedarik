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
import sqlite3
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
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel, Field

from src.agents.contract_agent import run_contract_agent
from src.agents.procurement_agent import _match_supplier_contract_benefits
from src.config.llm_factory import _is_missing_key, get_llm
from src.config.settings import get_settings
from src.db.repository import SQLiteRepository
from src.db.seed import ensure_demo_users, seed_database, seed_database_if_empty
from src.eval import run_evaluation_suite
from src.schemas.models import ApprovalDecision, InventoryAnalysis
from src.security.auth_utils import (
    DUMMY_PASSWORD_HASH,
    generate_temp_password,
    hash_session_token,
    normalize_and_validate_email,
    validate_password_policy,
    verify_password,
)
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
    """E-posta + şifre girişi (veya yalnızca DEMO_MODE=true iken tek tık demo girişi)."""

    email: str = Field(..., min_length=1, max_length=254)
    password: Optional[str] = Field(default=None, max_length=128)
    quick_login: bool = Field(default=False)


class ChangePasswordRequest(BaseModel):
    """Kullanıcının kendi şifresini değiştirmesi için istek modeli."""

    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=1, max_length=128)


class CreateUserRequest(BaseModel):
    """Admin'in kendi şirketine yeni kullanıcı eklemesi için istek modeli."""

    email: str = Field(..., min_length=3, max_length=254)
    display_name: str = Field(..., min_length=1, max_length=100)
    role: RoleType


class UpdateUserRequest(BaseModel):
    """Admin'in kendi şirketindeki kullanıcıyı güncellemesi (rol/aktiflik/ad) için model."""

    role: Optional[RoleType] = None
    is_active: Optional[bool] = None
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=100)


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

    errors_list = list(state.get("errors", []))
    failure_reason = None
    if state["status"] == "failed":
        # Genel 'Eskalasyon:' mesajı yerine ilk gerçek sade Türkçe nedeni öne çıkar
        specific = [e for e in errors_list if not e.startswith("Eskalasyon:")]
        failure_reason = specific[-1] if specific else (
            errors_list[-1] if errors_list else "Uygun tedarikçi teklifi oluşturulamadı."
        )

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
        "failure_reason": failure_reason,
        "audit_log": list(state.get("audit_log", [])),
        "errors": errors_list,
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
        # Sunucu çökmesi/restart sonrası 'starting' durumunda kalan kayıtları temizle
        self.repo.recover_stale_starting_workflows(max_age_seconds=0)
        # Demo kullanıcılar yalnızca DEMO_MODE=true iken oluşturulur
        if self.demo_mode:
            ensure_demo_users(self.repo)
        self.store, _ = ingest_contracts(
            contracts_dir=resolved_contracts,
            persist_directory=resolved_chroma,
            embedding_provider=LocalDeterministicEmbeddingProvider(),
        )
        self.tracer = WorkflowTracer()
        # Kalıcı LangGraph checkpointer (SqliteSaver): bekleyen onaylar restart sonrası korunur
        self._checkpoint_path = (
            ":memory:"
            if resolved_db == ":memory:"
            else str(Path(resolved_db).with_name(f"{Path(resolved_db).stem}_checkpoints.db"))
        )
        self._checkpoint_conn = sqlite3.connect(self._checkpoint_path, check_same_thread=False)
        self.checkpointer = SqliteSaver(self._checkpoint_conn)
        self.checkpointer.setup()
        self.offline_graph = build_procurement_graph(
            repo=self.repo,
            store=self.store,
            llm=None,
            checkpointer=self.checkpointer,
            tracer=self.tracer,
        )
        self.live_graph = None
        # Eski/test erişimi için önbellek sözlüğü; gerçek kaynak SQLite workflow_sessions tablosudur
        self.sessions: dict[str, dict] = {}
        # IP ve email+IP bazlı başarısız giriş deneme zaman damgaları (rate limiting)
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
        """
        Tüm demo verilerini, kalıcı oturumları ve trace kayıtlarını temiz başlangıca döndürür.
        Windows WinError 32'yi önlemek için checkpoint dosyası kapatılmaz veya silinmez;
        yalnızca tabloları açık bağlantı üzerinden temizlenir.
        """
        seed_database(self.repo)
        self.repo.clear_workflow_sessions()
        self.tracer.clear()
        with self._locks_guard:
            with self._checkpoint_conn:
                existing_tables = {
                    row[0]
                    for row in self._checkpoint_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                for tbl in ("checkpoints", "writes", "checkpoint_writes"):
                    if tbl in existing_tables:
                        self._checkpoint_conn.execute(f"DELETE FROM {tbl}")
        self.sessions.clear()

    def check_login_rate_limit(self, email_ip_key: str, ip_key: str) -> None:
        """Zaman penceresi içinde email+IP (5) ve genel IP (20) sınırlarını kontrol eder."""
        now = time.monotonic()
        cutoff = now - self.login_window_seconds
        recent_pair = [ts for ts in self._login_attempts.get(email_ip_key, []) if ts > cutoff]
        self._login_attempts[email_ip_key] = recent_pair
        if len(recent_pair) >= self.login_max_attempts:
            raise HTTPException(
                status_code=429,
                detail="Çok fazla başarısız giriş denemesi. Lütfen bir süre sonra tekrar deneyin.",
            )
        ip_limit = self.login_max_attempts * 4
        recent_ip = [ts for ts in self._login_attempts.get(ip_key, []) if ts > cutoff]
        self._login_attempts[ip_key] = recent_ip
        if len(recent_ip) >= ip_limit:
            raise HTTPException(
                status_code=429,
                detail="Çok fazla başarısız giriş denemesi. Lütfen bir süre sonra tekrar deneyin.",
            )

    def record_failed_login(self, email_ip_key: str, ip_key: str) -> None:
        """Başarısız giriş denemesini hem email+IP hem genel IP sayacına ekler."""
        now = time.monotonic()
        cutoff = now - self.login_window_seconds
        for key in (email_ip_key, ip_key):
            recent = [ts for ts in self._login_attempts.get(key, []) if ts > cutoff]
            recent.append(now)
            self._login_attempts[key] = recent

    def clear_login_attempts(self, email_ip_key: str) -> None:
        """Başarılı giriş sonrası email+IP sayacını sıfırlar."""
        self._login_attempts.pop(email_ip_key, None)

    def get_valid_session(
        self,
        authorization: Optional[str],
        allow_password_change_pending: bool = False,
    ) -> dict:
        """
        Bearer token'ı SQLite auth_sessions (SHA-256 hash) üzerinden doğrular.
        Token yoksa/geçersizse/süresi dolmuşsa/demo modu kapalıyken demo oturumuysa 401 döner.
        must_change_password=True iken izin verilen uçlar dışındaki istekler 403 döner.
        """
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Kimlik doğrulama gerekli.")
        token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Kimlik doğrulama gerekli.")
        session = self.repo.get_auth_session(token)
        if session is None:
            raise HTTPException(status_code=401, detail="Oturum geçersiz veya süresi dolmuş.")
        if time.time() > session["expires_at"]:
            self.repo.delete_auth_session(token)
            raise HTTPException(status_code=401, detail="Oturum süresi doldu; lütfen tekrar giriş yapın.")
        if not session["is_active"]:
            self.repo.delete_auth_session(token)
            raise HTTPException(status_code=401, detail="Hesabınız devre dışı bırakılmıştır.")
        if session["is_demo"] and not self.demo_mode:
            self.repo.delete_auth_session(token)
            raise HTTPException(status_code=401, detail="Demo modu kapalıyken demo oturumları geçersizdir.")
        if session["must_change_password"] and not allow_password_change_pending:
            raise HTTPException(
                status_code=403,
                detail="Devam etmeden önce geçici şifrenizi değiştirmeniz gerekiyor.",
            )
        return session

    def get_tenant_or_404(self, tenant_id: str) -> dict:
        """Şirket kaydını SQLite tenants tablosundan döndürür; yoksa 404 fırlatır."""
        tenant = self.repo.get_tenant(tenant_id)
        if tenant is None:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")
        return tenant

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
    @app.get("/users", include_in_schema=False)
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
        }

    @app.get("/api/auth/accounts")
    def list_demo_accounts() -> dict:
        """Yalnızca DEMO_MODE=true iken giriş ekranındaki hızlı demo hesaplarını listeler."""
        if not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken demo hesap listesi erişime kapalıdır.",
            )
        demo_users = runtime.repo.list_demo_users()
        return {
            "accounts": [
                {
                    "user_id": u["user_id"],
                    "email": u["email"],
                    "tenant_id": u["tenant_id"],
                    "user_name": u["display_name"],
                    "role": u["role"],
                }
                for u in demo_users
            ]
        }

    @app.post("/api/auth/login")
    def login_endpoint(payload: LoginRequest, request: Request) -> dict:
        """Kullanıcıyı e-posta + tuzlu parola hashi + çift hız sınırı (email+IP ve IP) ile doğrular."""
        client_ip = request.client.host if request.client else "unknown"
        email_norm = (payload.email or "").strip().lower()
        email_ip_key = f"{email_norm}|{client_ip}"
        ip_key = f"ip|{client_ip}"
        runtime.check_login_rate_limit(email_ip_key, ip_key)

        if payload.quick_login and not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Demo modu kapalıyken hızlı giriş kullanılamaz.",
            )

        invalid_detail = "Geçersiz e-posta veya şifre."
        user = runtime.repo.get_user_by_email(email_norm, include_hash=True)
        if user is None or not user["is_active"] or (user["is_demo"] and not runtime.demo_mode):
            # Zamanlama farkını azaltmak için sahte parola doğrulaması yap
            if not payload.quick_login:
                verify_password(payload.password or "", DUMMY_PASSWORD_HASH)
            runtime.record_failed_login(email_ip_key, ip_key)
            raise HTTPException(status_code=401, detail=invalid_detail)

        if payload.quick_login and not user["is_demo"]:
            raise HTTPException(
                status_code=403,
                detail="Hızlı giriş yalnızca demo hesapları için geçerlidir.",
            )

        if not payload.quick_login:
            if not payload.password or not verify_password(payload.password, user["password_hash"]):
                runtime.record_failed_login(email_ip_key, ip_key)
                raise HTTPException(status_code=401, detail=invalid_detail)

        runtime.clear_login_attempts(email_ip_key)
        token = secrets.token_urlsafe(24)
        expires_at = time.time() + runtime.session_ttl_seconds
        runtime.repo.create_auth_session(
            raw_token=token,
            user_id=user["user_id"],
            base_tenant_id=user["tenant_id"],
            active_tenant_id=user["tenant_id"],
            active_user_name=user["display_name"],
            active_role=user["role"],
            is_demo=bool(user["is_demo"]),
            expires_at=expires_at,
        )
        return {
            "token": token,
            "user_id": user["user_id"],
            "email": user["email"],
            "base_tenant_id": user["tenant_id"],
            "base_user_name": user["display_name"],
            "base_role": user["role"],
            "active_tenant_id": user["tenant_id"],
            "active_user_name": user["display_name"],
            "active_role": user["role"],
            "must_change_password": bool(user["must_change_password"]),
            "expires_at": expires_at,
        }

    @app.post("/api/auth/change-password")
    def change_password_endpoint(
        payload: ChangePasswordRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Kullanıcının kendi şifresini değiştirmesini sağlar; diğer tüm oturumları kapatır."""
        session = runtime.get_valid_session(authorization, allow_password_change_pending=True)
        pw_rate_key = f"pwchange|{session['user_id']}"
        pw_ip_dummy = f"pwchange_global|{session['user_id']}"
        runtime.check_login_rate_limit(pw_rate_key, pw_ip_dummy)

        user = runtime.repo.get_user_by_id(session["user_id"], include_hash=True)
        if user is None or not verify_password(payload.current_password, user["password_hash"]):
            runtime.record_failed_login(pw_rate_key, pw_ip_dummy)
            raise HTTPException(status_code=401, detail="Mevcut şifre hatalı.")

        # Yeni şifre mevcut/geçici şifreyle aynı olamaz
        if payload.new_password == payload.current_password:
            raise HTTPException(
                status_code=400,
                detail="Yeni şifre mevcut veya geçici şifreyle aynı olamaz.",
            )

        runtime.clear_login_attempts(pw_rate_key)
        runtime.clear_login_attempts(pw_ip_dummy)
        try:
            runtime.repo.set_user_password(
                user_id=session["user_id"],
                new_password_plain=payload.new_password,
                must_change_password=False,
                revoke_sessions=False,
                is_demo=bool(user["is_demo"]),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Mevcut oturum açık kalır, kullanıcının diğer tüm oturumları anında kapatılır
        current_token = authorization.split(" ", 1)[1].strip() if authorization else ""
        runtime.repo.delete_user_sessions(session["user_id"], keep_raw_token=current_token)
        runtime.repo.append_audit_event(
            tenant_id=session["base_tenant_id"],
            actor_user_id=session["user_id"],
            action="password_changed",
            resource_type="user",
            resource_id=session["user_id"],
            reason="Kullanıcı kendi şifresini güncelledi.",
        )
        return {"status": "password_changed", "must_change_password": False}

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

        # Rol/şirket geçişi (impersonate) YALNIZCA demo hesapları için geçerlidir!
        if not session["is_demo"]:
            raise HTTPException(
                status_code=403,
                detail="Rol veya şirket geçişi yalnızca demo hesapları için kullanılabilir.",
            )

        if session["base_role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail=(
                    f"RBAC Yetki İhlali: '{session['base_user_name']}' (rol='{session['base_role']}') "
                    "başka bir role geçiş yapamaz! Yalnızca 'admin' kullanıcılar rol simülasyonu yapabilir."
                ),
            )

        target_tenant = payload.target_tenant_id or session["active_tenant_id"]
        runtime.get_tenant_or_404(target_tenant)

        role_names = {
            "viewer": "İzleyici (Admin Demo)",
            "operator": "Operatör (Admin Demo)",
            "approver": "Onay Yetkilisi (Admin Demo)",
            "admin": session["base_user_name"],
        }
        token = authorization.split(" ", 1)[1].strip() if authorization else ""
        token_hash = hash_session_token(token)
        conn = runtime.repo._connect()
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE auth_sessions
                    SET active_tenant_id = ?, active_user_name = ?, active_role = ?
                    WHERE token_hash = ?
                    """,
                    (target_tenant, role_names[payload.target_role], payload.target_role, token_hash),
                )
        finally:
            runtime.repo._close_if_needed(conn)
        updated = runtime.repo.get_auth_session(token) or session
        return {"token": token, **updated}

    @app.post("/api/auth/logout")
    def logout_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Kullanıcının aktif oturum token'ını SQLite auth_sessions tablosundan siler."""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
            runtime.repo.delete_auth_session(token)
        return {"status": "logged_out"}

    # ------------------------------------------------------------------
    # ADMİN-ONLY KULLANICI YÖNETİMİ (Kendi şirketiyle sınırlı)
    # ------------------------------------------------------------------
    def _require_admin(authorization: Optional[str]) -> tuple[dict, TenantContext]:
        session = runtime.get_valid_session(authorization)
        ctx = runtime.resolve_context(authorization)
        if ctx.role != "admin":
            raise HTTPException(
                status_code=403,
                detail="RBAC Yetki İhlali: Bu işlem için 'admin' yetkisi gereklidir.",
            )
        return session, ctx

    @app.get("/api/users")
    def list_users_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Admin kullanıcının yalnızca kendi şirketindeki (demo/gerçek ayrımıyla) kullanıcıları listeler."""
        session, ctx = _require_admin(authorization)
        if session["is_demo"]:
            users = runtime.repo.list_users(ctx.tenant_id, only_demo=True)
        else:
            users = runtime.repo.list_users(ctx.tenant_id, include_demo=False)
        return {"users": users}

    @app.post("/api/users")
    def create_user_endpoint(
        payload: CreateUserRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Admin kendi şirketine yeni kullanıcı ekler; demo admin yalnızca demo kullanıcı açabilir."""
        session, ctx = _require_admin(authorization)
        temp_password = generate_temp_password(16)
        actor_is_demo = bool(session["is_demo"])
        try:
            user = runtime.repo.create_user(
                tenant_id=ctx.tenant_id,
                email=payload.email,
                display_name=payload.display_name,
                role=payload.role,
                password_plain=temp_password,
                must_change_password=True,
                is_demo=actor_is_demo,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        runtime.repo.append_audit_event(
            tenant_id=ctx.tenant_id,
            actor_user_id=session["user_id"],
            action="user_created",
            resource_type="user",
            resource_id=user["user_id"],
            reason=f"Yeni kullanıcı eklendi: {user['email']} ({user['role']})",
        )
        return {
            "user": user,
            "temporary_password": temp_password,
            "notice": "Bu geçici şifre yalnızca bir kez gösterilir; e-posta gönderilmez.",
        }

    @app.patch("/api/users/{user_id}")
    def update_user_endpoint(
        user_id: str,
        payload: UpdateUserRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Admin kendi şirketindeki kullanıcıyı günceller (demo admin gerçek kullanıcıya dokunamaz)."""
        session, ctx = _require_admin(authorization)
        target = runtime.repo.get_user_by_id(user_id)
        if target is None or target["tenant_id"] != ctx.tenant_id:
            raise HTTPException(status_code=404, detail="Kullanıcı bu şirkette bulunamadı.")
        if bool(target["is_demo"]) != bool(session["is_demo"]):
            raise HTTPException(
                status_code=403,
                detail="Demo hesapları gerçek kullanıcıları yönetemez.",
            )
        try:
            updated = runtime.repo.update_user(
                tenant_id=ctx.tenant_id,
                user_id=user_id,
                role=payload.role,
                is_active=payload.is_active,
                display_name=payload.display_name,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Kullanıcı bu şirkette bulunamadı.")
        runtime.repo.append_audit_event(
            tenant_id=ctx.tenant_id,
            actor_user_id=session["user_id"],
            action="user_updated",
            resource_type="user",
            resource_id=user_id,
            reason=f"role={updated['role']}, is_active={updated['is_active']}",
        )
        return {"user": updated}

    @app.post("/api/users/{user_id}/reset-password")
    def reset_user_password_endpoint(
        user_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Admin kendi şirketindeki kullanıcının şifresini sıfırlar (demo/gerçek ayrımı zorunlu)."""
        session, ctx = _require_admin(authorization)
        target = runtime.repo.get_user_by_id(user_id)
        if target is None or target["tenant_id"] != ctx.tenant_id:
            raise HTTPException(status_code=404, detail="Kullanıcı bu şirkette bulunamadı.")
        if bool(target["is_demo"]) != bool(session["is_demo"]):
            raise HTTPException(
                status_code=403,
                detail="Demo hesapları gerçek kullanıcıların şifresini sıfırlayamaz.",
            )
        temp_password = generate_temp_password(16)
        updated = runtime.repo.set_user_password(
            user_id=user_id,
            new_password_plain=temp_password,
            must_change_password=True,
            revoke_sessions=True,
            is_demo=bool(target["is_demo"]),
        )
        runtime.repo.append_audit_event(
            tenant_id=ctx.tenant_id,
            actor_user_id=session["user_id"],
            action="user_password_reset",
            resource_type="user",
            resource_id=user_id,
            reason="Admin tarafından şifre sıfırlandı.",
        )
        return {
            "user": updated,
            "temporary_password": temp_password,
            "notice": "Bu geçici şifre yalnızca bir kez gösterilir; e-posta gönderilmez.",
        }

    @app.get("/api/tenants/{tenant_id}/dashboard")
    def get_tenant_dashboard(
        tenant_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Seçilen şirketin ürünlerini, aktif oturumlarını ve resmi siparişlerini döndürür."""
        tenant_info = runtime.get_tenant_or_404(tenant_id)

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
        all_sessions = runtime.repo.list_workflow_sessions(tenant_id)
        pending_product_ids = {
            s["product_id"]
            for s in all_sessions
            if s.get("status") in ("starting", "awaiting_approval")
        }
        product_rows = [
            {
                **p.model_dump(),
                "is_critical": p.current_stock <= p.reorder_point,
                "has_pending_request": p.product_id in pending_product_ids,
                "open_order_quantity": runtime.repo.get_open_order_quantity(tenant_id, p.product_id),
            }
            for p in products
        ]
        orders = [o.model_dump() for o in runtime.repo.list_purchase_orders(tenant_id)]
        # Kalıcı SQLite workflow_sessions tablosundan oku (restart sonrası bekleyen onaylar korunur);
        # admin dışı rollerde teknik trace (spans, trace_summary) gizlenir.
        current_session = runtime.get_valid_session(authorization)
        product_name_map = {p.product_id: p.name for p in products}
        tenant_sessions = []
        for s in all_sessions:
            enriched = dict(s)
            enriched["product_name"] = product_name_map.get(s["product_id"], "Bilinmiyor")
            enriched["is_mine"] = (s.get("initiated_by_user_id") == current_session["user_id"])
            if not enriched.get("failure_reason") and enriched.get("status") == "failed":
                errs = list(enriched.get("errors") or [])
                specific = [e for e in errs if not str(e).startswith("Eskalasyon:")]
                enriched["failure_reason"] = specific[-1] if specific else (
                    errs[-1] if errs else "Uygun tedarikçi teklifi oluşturulamadı."
                )
            if ctx.role == "admin":
                tenant_sessions.append(enriched)
            else:
                tenant_sessions.append(
                    {k: v for k, v in enriched.items() if k not in ("spans", "trace_summary")}
                )

        return {
            "tenant": tenant_info,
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
            authorize_tenant_action(
                context=ctx,
                action="start_workflow",
                resource_tenant_id=ctx.tenant_id,
                resource_label="satın alma iş akışı",
            )

            mode = "live_gemini" if payload.use_live_llm else "offline"
            from src.graph.workflow import make_thread_id
            thread_id = make_thread_id(tenant_id=ctx.tenant_id, product_id=payload.product_id)

            # DB unique partial index ile (tenant_id, product_id) için tek aktif talep rezervasyonu
            try:
                runtime.repo.reserve_workflow_session(
                    thread_id=thread_id,
                    tenant_id=ctx.tenant_id,
                    product_id=payload.product_id,
                    initiated_by_user_id=session["user_id"],
                    mode=mode,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="Bu ürün için zaten onay bekleyen bir sipariş talebi var. Önce onu onaylayın veya reddedin.",
                ) from exc

            try:
                graph = runtime.get_graph(use_live_llm=payload.use_live_llm)
                _, state = start_procurement_workflow(
                    graph=graph,
                    tenant_id=ctx.tenant_id,
                    product_id=payload.product_id,
                    thread_id=thread_id,
                    max_retries=runtime.settings.max_procurement_retries,
                    context=ctx,
                    initiated_by_user_id=session["user_id"],
                )
                serialized = _serialize_state(
                    thread_id=thread_id,
                    state=state,
                    tracer=runtime.tracer,
                    mode=mode,
                )
                serialized["initiated_by_user_id"] = session["user_id"]
                serialized["initiated_by_username"] = session["user_id"]
                serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
                runtime.repo.save_workflow_session(
                    thread_id=thread_id,
                    tenant_id=ctx.tenant_id,
                    product_id=payload.product_id,
                    status=serialized["status"],
                    current_step=serialized["current_step"],
                    mode=mode,
                    initiated_by_user_id=session["user_id"],
                    approved_by_user_id=None,
                    payload=serialized,
                )
                runtime.repo.append_audit_event(
                    tenant_id=ctx.tenant_id,
                    actor_user_id=session["user_id"],
                    action="workflow_started",
                    resource_type="workflow",
                    resource_id=thread_id,
                    reason=f"Ürün={payload.product_id}, durum={serialized['status']}",
                )
                runtime.sessions[thread_id] = serialized
                return serialized
            except Exception as exc:
                # Hata olursa rezervasyonu 'failed' olarak kapat ki ürün sonsuza dek kilitli kalmasın
                runtime.repo.save_workflow_session(
                    thread_id=thread_id,
                    tenant_id=ctx.tenant_id,
                    product_id=payload.product_id,
                    status="failed",
                    current_step="failed",
                    mode=mode,
                    initiated_by_user_id=session["user_id"],
                    approved_by_user_id=None,
                    payload={"errors": [str(exc)]},
                )
                raise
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
            existing = runtime.repo.get_workflow_session(thread_id) or runtime.sessions.get(thread_id)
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

                # Görevler Ayrılığı: Başlatan kişi kendi sürecini onaylayamaz!
                # Yalnızca DEMO_MODE=true iken tek-admin demo akışı için istisna tanınır.
                if (
                    existing is not None
                    and existing.get("initiated_by_username") == session["base_username"]
                    and not (runtime.demo_mode and session["base_role"] == "admin")
                ):
                    raise PermissionError(
                        "Bu talebi siz başlattığınız için onaylayamazsınız. Farklı bir yetkili karar vermelidir."
                    )

                # Reddetme işlemi için kısa yazılı gerekçe sunucuda zorunludur (Kural 3A.4)
                if payload.decision == "rejected" and not (payload.comment and payload.comment.strip()):
                    raise HTTPException(
                        status_code=400,
                        detail="Siparişi reddetmek için lütfen kısa bir gerekçe yazın.",
                    )

                # Kurtarma Kontrolü: Sipariş DB'ye zaten yazılmış ama workflow_sessions
                # kaydedilmeden önce süreç hata almışsa, talebi ASLA 'cancelled' yapma;
                # mevcut siparişle 'completed' olarak tamamla ve denetim kaydı düş.
                already_created_po = runtime.repo.get_purchase_order_by_thread(ctx.tenant_id, thread_id)
                if already_created_po is not None and (
                    existing is None or existing.get("status") != "completed"
                ):
                    initiator_uid = (
                        already_created_po.initiated_by_user_id
                        or (
                            existing.get("initiated_by_user_id") or existing.get("initiated_by_username")
                            if existing is not None
                            else None
                        )
                    )
                    approver_uid = already_created_po.approved_by_user_id or session["user_id"]
                    recovered = dict(existing) if existing is not None else {
                        "thread_id": thread_id,
                        "tenant_id": ctx.tenant_id,
                        "product_id": already_created_po.product_id,
                        "mode": "offline",
                    }
                    recovered.update(
                        {
                            "status": "completed",
                            "current_step": "order_created",
                            "logistics_order": already_created_po.model_dump(),
                            "initiated_by_user_id": initiator_uid,
                            "initiated_by_username": initiator_uid,
                            "approved_by_user_id": approver_uid,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    runtime.repo.save_workflow_session(
                        thread_id=thread_id,
                        tenant_id=ctx.tenant_id,
                        product_id=already_created_po.product_id,
                        status="completed",
                        current_step="order_created",
                        mode=recovered.get("mode", "offline"),
                        initiated_by_user_id=initiator_uid,
                        approved_by_user_id=approver_uid,
                        payload=recovered,
                    )
                    runtime.repo.append_audit_event(
                        tenant_id=ctx.tenant_id,
                        actor_user_id=approver_uid,
                        action="workflow_recovered_completed",
                        resource_type="workflow",
                        resource_id=thread_id,
                        reason="Sipariş veritabanında mevcut olduğu için oturum tamamlandı olarak kurtarıldı.",
                        details={"order_id": already_created_po.order_id},
                    )
                    runtime.sessions[thread_id] = recovered
                    return recovered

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
                        runtime.repo.save_workflow_session(
                            thread_id=thread_id,
                            tenant_id=ctx.tenant_id,
                            product_id=existing["product_id"],
                            status="cancelled",
                            current_step="cancelled",
                            mode=existing.get("mode", "offline"),
                            initiated_by_user_id=existing.get("initiated_by_user_id") or existing.get("initiated_by_username"),
                            approved_by_user_id=None,
                            payload=existing,
                        )
                        runtime.repo.append_audit_event(
                            tenant_id=ctx.tenant_id,
                            actor_user_id=session["user_id"],
                            action="workflow_stale_cancelled",
                            resource_type="workflow",
                            resource_id=thread_id,
                            reason=reason_text,
                        )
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
                    approver_user_id=session["user_id"],
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="Bu ürün için zaten onay bekleyen bir sipariş talebi var. Önce onu onaylayın veya reddedin.",
                ) from exc

            mode = existing.get("mode", "offline") if existing else "offline"
            serialized = _serialize_state(
                thread_id=thread_id,
                state=final_state,
                tracer=runtime.tracer,
                mode=mode,
            )
            initiator_uid = (
                existing.get("initiated_by_user_id") or existing.get("initiated_by_username")
                if existing is not None
                else None
            )
            serialized["initiated_by_user_id"] = initiator_uid
            serialized["initiated_by_username"] = initiator_uid
            serialized["approved_by_user_id"] = session["user_id"]
            serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
            runtime.repo.save_workflow_session(
                thread_id=thread_id,
                tenant_id=ctx.tenant_id,
                product_id=serialized["product_id"],
                status=serialized["status"],
                current_step=serialized["current_step"],
                mode=mode,
                initiated_by_user_id=initiator_uid,
                approved_by_user_id=session["user_id"],
                payload=serialized,
            )
            runtime.repo.append_audit_event(
                tenant_id=ctx.tenant_id,
                actor_user_id=session["user_id"],
                action="workflow_approved" if payload.decision == "approved" else "workflow_rejected",
                resource_type="workflow",
                resource_id=thread_id,
                reason=payload.comment or "",
                details={
                    "order_id": (serialized.get("logistics_order") or {}).get("order_id"),
                },
            )
            runtime.sessions[thread_id] = serialized
            return serialized

    @app.get("/api/traces/{thread_id}")
    def get_trace_endpoint(
        thread_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Belirli bir oturuma ait ajan süre çubuğu (WorkflowTracer) kayıtlarını döndürür (admin only)."""
        try:
            ctx = runtime.resolve_context(authorization)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if ctx.role != "admin":
            raise HTTPException(
                status_code=403,
                detail="RBAC Yetki İhlali: Teknik izleme kayıtları yalnızca 'admin' rolüne açıktır.",
            )

        session = runtime.repo.get_workflow_session(thread_id) or runtime.sessions.get(thread_id)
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
        runtime.get_tenant_or_404(tenant_id)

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
        runtime.get_tenant_or_404(tenant_id)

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
        """Yalnızca DEMO_MODE=true iken canlı sunumda stok düşürme simülasyonu yapar."""
        if not runtime.demo_mode:
            raise HTTPException(
                status_code=403,
                detail="Stok düşürme denemesi yalnızca demo modunda kullanılabilir.",
            )
        runtime.get_tenant_or_404(tenant_id)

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
        tenant_info = runtime.get_tenant_or_404(tenant_id)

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
        tenant_name = tenant_info["name"]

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
        runtime.get_tenant_or_404(tenant_id)

        try:
            session = runtime.get_valid_session(authorization)
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="start_workflow",
                resource_tenant_id=tenant_id,
                resource_label="mal kabul işlemi",
            )
            # Görevler Ayrılığı (SoD): Siparişi başlatan user_id mal kabul YAPAMAZ!
            # Restart sonrası atlatılmaması için doğrudan veritabanındaki sipariş kaydından okunur.
            existing_order = runtime.repo.get_purchase_order(tenant_id=tenant_id, order_id=order_id)
            if existing_order is None:
                raise HTTPException(status_code=404, detail=f"Sipariş bulunamadı: '{order_id}'")
            if (
                existing_order.initiated_by_user_id is not None
                and existing_order.initiated_by_user_id == session["user_id"]
                and not (runtime.demo_mode and session["base_role"] == "admin")
            ):
                raise PermissionError(
                    "Bu siparişin talebini siz başlattığınız için teslim alma işlemini yapamazsınız."
                )
            updated_order = runtime.repo.receive_purchase_order(
                tenant_id=tenant_id,
                order_id=order_id,
            )
        except HTTPException:
            raise
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        if updated_order is None:
            raise HTTPException(status_code=404, detail=f"Sipariş bulunamadı: '{order_id}'")

        runtime.repo.append_audit_event(
            tenant_id=tenant_id,
            actor_user_id=session["user_id"],
            action="order_received",
            resource_type="purchase_order",
            resource_id=order_id,
            reason="Mal kabul tamamlandı.",
        )
        return updated_order.model_dump()

    @app.post("/api/eval/run")
    def run_eval_endpoint(authorization: Optional[str] = Header(default=None)) -> dict:
        """Geçerli oturumla Eval karnesini canlı çalıştırıp döndürür (yalnızca admin)."""
        try:
            ctx = runtime.resolve_context(authorization)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if ctx.role != "admin":
            raise HTTPException(
                status_code=403,
                detail="RBAC Yetki İhlali: Değerlendirme paketi yalnızca 'admin' rolüne açıktır.",
            )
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
