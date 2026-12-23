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

import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, Field

from src.config.llm_factory import _is_missing_key, get_llm
from src.config.settings import get_settings
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.eval import run_evaluation_suite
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

# Demo giriş ekranı için önceden tanımlı şirket kullanıcı hesapları
DEMO_ACCOUNTS = {
    "alpha_admin": {
        "username": "alpha_admin",
        "password": "1234",
        "tenant_id": "tenant_alpha",
        "user_name": "Selin Admin",
        "role": "admin",
    },
    "alpha_approver": {
        "username": "alpha_approver",
        "password": "1234",
        "tenant_id": "tenant_alpha",
        "user_name": "Ahmet Müdür",
        "role": "approver",
    },
    "alpha_operator": {
        "username": "alpha_operator",
        "password": "1234",
        "tenant_id": "tenant_alpha",
        "user_name": "Ece Operatör",
        "role": "operator",
    },
    "alpha_viewer": {
        "username": "alpha_viewer",
        "password": "1234",
        "tenant_id": "tenant_alpha",
        "user_name": "Ali İzleyici",
        "role": "viewer",
    },
    "beta_admin": {
        "username": "beta_admin",
        "password": "1234",
        "tenant_id": "tenant_beta",
        "user_name": "Burak Beta Admin",
        "role": "admin",
    },
    "beta_approver": {
        "username": "beta_approver",
        "password": "1234",
        "tenant_id": "tenant_beta",
        "user_name": "Deniz Beta Müdür",
        "role": "approver",
    },
    "beta_operator": {
        "username": "beta_operator",
        "password": "1234",
        "tenant_id": "tenant_beta",
        "user_name": "Mert Beta Operatör",
        "role": "operator",
    },
}


# ------------------------------------------------------------------------------
# HTTP İSTEK ŞEMALARI (Pydantic v2 Request Modelleri)
# ------------------------------------------------------------------------------
class StartWorkflowRequest(BaseModel):
    """Tarayıcıdan 'Ajanları Başlat' butonuna basıldığında gelen JSON verisi."""

    tenant_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    user_name: str = Field(default="Ece Operatör", min_length=1)
    role: RoleType = Field(default="operator")
    use_live_llm: bool = Field(default=False)


class ApprovalDecisionRequest(BaseModel):
    """Tarayıcıdan 'Onayla' veya 'Reddet' butonuna basıldığında gelen JSON verisi."""

    tenant_id: str = Field(..., min_length=1)
    user_name: str = Field(default="Ahmet Müdür", min_length=1)
    role: RoleType = Field(default="approver")
    decision: Literal["approved", "rejected"]
    comment: Optional[str] = Field(default=None)


class ConsumeStockRequest(BaseModel):
    """Kontrol Merkezi'nde stok düşürme simülasyonu için gelen JSON verisi."""

    user_name: str = Field(default="Ece Operatör", min_length=1)
    role: RoleType = Field(default="operator")
    quantity: int = Field(..., gt=0, description="Düşülecek stok adedi")


class LoginRequest(BaseModel):
    """Kullanıcı girişi veya tek tıkla demo hesabı seçimi için istek modeli."""

    username: str = Field(..., min_length=1)
    password: Optional[str] = Field(default=None)
    quick_login: bool = Field(default=False)


class ImpersonateRequest(BaseModel):
    """Yalnızca Admin rolünün jüri demosu için rol değiştirmesini sağlayan istek modeli."""

    target_role: RoleType
    target_tenant_id: Optional[str] = Field(default=None)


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
    ) -> None:
        self.settings = get_settings()
        resolved_db = db_path if db_path is not None else self.settings.database_path
        resolved_contracts = contracts_dir if contracts_dir is not None else self.settings.contracts_dir
        # Testlerde ":memory:" kullanıldığında ChromaDB'yi de bellek içi (None) tutarız
        resolved_chroma = (
            chroma_persist_dir
            if chroma_persist_dir is not None
            else (None if resolved_db == ":memory:" else self.settings.chroma_persist_dir)
        )

        self.repo = SQLiteRepository(db_path=resolved_db)
        seed_database(self.repo)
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

    def resolve_context(
        self,
        authorization: Optional[str],
        requested_tenant_id: str,
        fallback_user_name: str,
        fallback_role: RoleType,
    ) -> TenantContext:
        """
        Eğer Authorization Bearer token verilmişse sunucudaki gerçek oturumdan
        kimlik kartı (TenantContext) üretir; böylece istemci rolünü sahteyle yükseltemez.
        Token yoksa (ör. doğrudan API testlerinde) verilen parametreleri kullanır.
        """
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
            session = self.auth_sessions.get(token)
            if session is None:
                raise HTTPException(status_code=401, detail="Oturum geçersiz veya süresi dolmuş.")
            if session["active_tenant_id"] != requested_tenant_id:
                raise PermissionError(
                    f"Cross-Tenant yetki ihlali: Oturumunuz '{session['active_tenant_id']}' "
                    f"şirketine ait; '{requested_tenant_id}' verisine erişemezsiniz!"
                )
            return TenantContext(
                tenant_id=session["active_tenant_id"],
                user_name=session["active_user_name"],
                role=session["active_role"],
            )
        return TenantContext(
            tenant_id=requested_tenant_id,
            user_name=fallback_user_name,
            role=fallback_role,
        )


def create_app(
    db_path: Optional[str] = None,
    contracts_dir: Optional[str] = None,
    chroma_persist_dir: Optional[str] = None,
) -> FastAPI:
    """FastAPI uygulamasını kurar, tüm API uç noktalarını ve statik web dosyalarını bağlar."""
    app = FastAPI(
        title="Multi-Tenant Agentic Procurement SaaS",
        description="5 Uzman Ajan + Hybrid RAG + HITL + RBAC + Observability Web Demo API",
        version="0.1.0",
    )
    runtime = AppRuntime(
        db_path=db_path,
        contracts_dir=contracts_dir,
        chroma_persist_dir=chroma_persist_dir,
    )
    # Testlerde runtime durumuna kolay erişim için app.state üzerinde saklıyoruz
    app.state.runtime = runtime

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
        """Sunucunun ayakta olduğunu ve Gemini API anahtarı durumunu bildirir."""
        return {
            "status": "ok",
            "gemini_configured": runtime.is_gemini_configured(),
            "tenants": list(TENANT_CATALOG.values()),
        }

    @app.get("/api/auth/accounts")
    def list_demo_accounts() -> dict:
        """Giriş ekranında tek tıkla seçilebilecek demo hesaplarını (şifresiz) listeler."""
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
    def login_endpoint(payload: LoginRequest) -> dict:
        """Kullanıcıyı doğrular ve sunucu taraflı güvenli oturum token'ı üretir."""
        account = DEMO_ACCOUNTS.get(payload.username.strip())
        if account is None:
            raise HTTPException(status_code=401, detail="Geçersiz kullanıcı adı.")
        if not payload.quick_login and payload.password != account["password"]:
            raise HTTPException(status_code=401, detail="Hatalı şifre (demo şifresi: 1234).")

        token = secrets.token_urlsafe(24)
        session_data = {
            "base_username": account["username"],
            "base_tenant_id": account["tenant_id"],
            "base_user_name": account["user_name"],
            "base_role": account["role"],
            "active_tenant_id": account["tenant_id"],
            "active_user_name": account["user_name"],
            "active_role": account["role"],
        }
        runtime.auth_sessions[token] = session_data
        return {"token": token, **session_data}

    @app.post("/api/auth/impersonate")
    def impersonate_endpoint(
        payload: ImpersonateRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """
        Yalnızca 'admin' olarak giriş yapmış kullanıcının jüri demosu amacıyla
        roller (veya şirketler) arasında geçiş yapmasına izin verir.
        Diğer roller bu uç noktayı çağırmaya çalışırsa HTTP 403 alır!
        """
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Oturum token'ı gerekli.")
        token = authorization.split(" ", 1)[1].strip()
        session = runtime.auth_sessions.get(token)
        if session is None:
            raise HTTPException(status_code=401, detail="Geçersiz veya süresi dolmuş oturum.")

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
        user_name: str = Query(default="Kullanıcı"),
        role: RoleType = Query(default="viewer"),
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Seçilen şirketin ürünlerini, aktif oturumlarını ve resmi siparişlerini döndürür."""
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = runtime.resolve_context(authorization, tenant_id, user_name, role)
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
            ctx = runtime.resolve_context(
                authorization, payload.tenant_id, payload.user_name, payload.role
            )
            graph = runtime.get_graph(use_live_llm=payload.use_live_llm)
            mode = "live_gemini" if payload.use_live_llm else "offline"
            thread_id, state = start_procurement_workflow(
                graph=graph,
                tenant_id=payload.tenant_id,
                product_id=payload.product_id,
                max_retries=runtime.settings.max_procurement_retries,
                context=ctx,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        serialized = _serialize_state(
            thread_id=thread_id,
            state=state,
            tracer=runtime.tracer,
            mode=mode,
        )
        serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
        runtime.sessions[thread_id] = serialized
        return serialized

    @app.post("/api/workflows/{thread_id}/decision")
    def decide_workflow_endpoint(
        thread_id: str,
        payload: ApprovalDecisionRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """Duraklatılmış oturumu RBAC + Cross-Tenant kontrolüyle onaylar veya reddeder."""
        existing = runtime.sessions.get(thread_id)
        use_live = bool(existing and existing.get("mode") == "live_gemini")
        try:
            ctx = runtime.resolve_context(
                authorization, payload.tenant_id, payload.user_name, payload.role
            )
            graph = runtime.get_graph(use_live_llm=use_live)
            final_state = resume_procurement_approval(
                graph=graph,
                thread_id=thread_id,
                tenant_id=payload.tenant_id,
                decision=payload.decision,
                approver_name=ctx.user_name,
                comment=payload.comment,
                context=ctx,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        mode = existing.get("mode", "offline") if existing else "offline"
        serialized = _serialize_state(
            thread_id=thread_id,
            state=final_state,
            tracer=runtime.tracer,
            mode=mode,
        )
        serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
        runtime.sessions[thread_id] = serialized
        return serialized

    @app.get("/api/traces/{thread_id}")
    def get_trace_endpoint(
        thread_id: str,
        tenant_id: str = Query(..., min_length=1),
    ) -> dict:
        """Belirli bir oturuma ait ajan süre çubuğu (WorkflowTracer) kayıtlarını döndürür."""
        session = runtime.sessions.get(thread_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Oturum bulunamadı: '{thread_id}'")
        if session["tenant_id"] != tenant_id:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Cross-Tenant iz erişim engeli: '{thread_id}' oturumu "
                    f"'{session['tenant_id']}' şirketine aittir."
                ),
            )
        spans = [
            s.model_dump()
            for s in runtime.tracer.get_spans(thread_id=thread_id, tenant_id=tenant_id)
        ]
        summary = runtime.tracer.get_trace_summary(
            thread_id=thread_id,
            tenant_id=tenant_id,
        ).model_dump()
        return {"thread_id": thread_id, "summary": summary, "spans": spans}

    @app.get("/api/tenants/{tenant_id}/contracts")
    def get_tenant_contracts(
        tenant_id: str,
        query: Optional[str] = Query(default=None),
        active_only: bool = Query(default=True),
        user_name: str = Query(default="Kullanıcı"),
        role: RoleType = Query(default="viewer"),
    ) -> dict:
        """
        Seçilen şirketin sözleşmelerini listeler ve opsiyonel 'query' parametresiyle
        ChromaDB + BM25 + RRF Hibrit RAG aramasını canlı test eder.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = TenantContext(tenant_id=tenant_id, user_name=user_name, role=role)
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
        user_name: str = Query(default="Kullanıcı"),
        role: RoleType = Query(default="viewer"),
    ):
        """
        Seçilen sözleşmenin tüm maddelerini ve ham Markdown metnini döndürür.
        download=true verilirse .md dosyası olarak indirilebilir yanıt üretir.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = TenantContext(tenant_id=tenant_id, user_name=user_name, role=role)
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
            ctx = runtime.resolve_context(
                authorization, tenant_id, payload.user_name, payload.role
            )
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
        user_name: str = Query(default="Kullanıcı"),
        role: RoleType = Query(default="viewer"),
    ):
        """
        Kurumsal Satın Alma Emri (Purchase Order - PO) belgesini yazdırılabilir /
        PDF olarak kaydedilebilir resmi A4 HTML formatında üretir.
        """
        if tenant_id not in TENANT_CATALOG:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen şirket: '{tenant_id}'")

        try:
            ctx = TenantContext(tenant_id=tenant_id, user_name=user_name, role=role)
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

        html_doc = f"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <title>Resmi Satın Alma Emri — {order.order_id}</title>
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
    <button onclick="window.print()" style="padding:8px 16px; background:#0284c7; color:#fff; border:none; border-radius:6px; cursor:pointer; font-weight:600;">
      PDF Olarak Kaydet / Yazdır
    </button>
  </div>
  <div class="po-header">
    <div>
      <h1 class="po-title">RESMİ SATIN ALMA EMRİ (PURCHASE ORDER)</h1>
      <div>{tenant_name}</div>
    </div>
    <div class="po-meta">
      <div><strong>Sipariş No:</strong> {order.order_id}</div>
      <div><strong>Tarih:</strong> {order.created_at[:10]}</div>
      <div><strong>Durum:</strong> {order.status.upper()}</div>
    </div>
  </div>
  <div class="box-grid">
    <div class="box">
      <h3>Alıcı Şirket (Tenant)</h3>
      <div><strong>{tenant_name}</strong></div>
      <div>Tenant ID: {order.tenant_id}</div>
    </div>
    <div class="box">
      <h3>Tedarikçi Firma</h3>
      <div><strong>Tedarikçi Kodu: {order.supplier_id}</strong></div>
      <div>Tahmini Teslimat: {order.estimated_delivery_date}</div>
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
        <td>{order.product_id}</td>
        <td>{product_name}</td>
        <td>{order.quantity} adet</td>
        <td><strong>{order.grand_total} {order.currency}</strong></td>
      </tr>
    </tbody>
  </table>
  <div class="total-box">GENEL TOPLAM: {order.grand_total} {order.currency}</div>
  <p style="font-size:12px; color:#64748b;">
    Bu belge ProcureAI Multi-Tenant SaaS platformu tarafından Human-in-the-Loop (HITL) yetkili onayı sonrası otomatik oluşturulmuştur.
  </p>
</body>
</html>"""
        return HTMLResponse(content=html_doc)

    @app.post("/api/eval/run")
    def run_eval_endpoint() -> dict:
        """Jüri sunumu için 8 altın senaryolu Eval karnesini canlı çalıştırıp döndürür."""
        report = run_evaluation_suite(contracts_dir=runtime.settings.contracts_dir)
        return {
            "report": report.model_dump(),
            "rbac_matrix": {role: sorted(perms) for role, perms in ROLE_PERMISSIONS.items()},
        }

    @app.post("/api/demo/reset")
    def reset_demo_endpoint() -> dict:
        """Jüri sunumu için veritabanını ve oturumları başlangıç durumuna sıfırlar."""
        runtime.reset_demo()
        return {"status": "reset_ok", "message": "Demo veritabanı ve oturumlar sıfırlandı."}

    return app


# "uvicorn src.api.app:app --reload" komutuyla doğrudan çalıştırılabilen varsayılan uygulama
app = create_app()
