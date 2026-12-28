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
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel, Field

from src.agents.contract_agent import run_contract_agent
from src.agents.procurement_agent import (
    SELECTION_RULE_TR,
    _match_supplier_contract_benefits,
    evaluate_live_comparison,
)
from src.config.llm_factory import (
    _is_missing_key,
    _sanitize_error_message,
    get_llm,
    is_recoverable_provider_error,
)
from src.config.settings import get_settings
from src.db.repository import SQLiteRepository
from src.db.seed import ensure_demo_users, seed_database, seed_database_if_empty
from src.eval import run_evaluation_suite
from src.schemas.models import (
    ApprovalDecision,
    CostBreakdown,
    InventoryAnalysis,
    PurchaseRecommendation,
)
from src.tools.procurement_tools import create_procurement_tools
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
from src.rag import (
    LocalDeterministicEmbeddingProvider,
    get_embedding_provider,
    ingest_contracts,
    load_all_contract_chunks,
)
from src.rag.store import FallbackContractStore
from src.schemas import ProcurementState
from src.security import ROLE_PERMISSIONS, RoleType, TenantContext, authorize_tenant_action
from src.security.recommendation_verifier import verify_recommendation_independently

# Türkiye kalıcı olarak UTC+3 (Europe/Istanbul) kullanır; Windows'ta tzdata yoksa UTC+3'e düşer
try:
    _ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")
except ZoneInfoNotFoundError:
    _ISTANBUL_TZ = timezone(timedelta(hours=3))


def _format_istanbul_datetime_tr(value: Optional[str]) -> str:
    """UTC ISO zaman damgasını Europe/Istanbul saatinde DD.MM.YYYY HH:MM olarak biçimlendirir."""
    if not value:
        return "Bilinmiyor"
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_ISTANBUL_TZ).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return raw


def _format_date_tr(value: Optional[str]) -> str:
    """YYYY-MM-DD tarihini DD.MM.YYYY biçiminde döndürür."""
    if not value:
        return "Bilinmiyor"
    raw = str(value).strip()
    parts = raw.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return raw


def _format_money_tr(amount: float, currency: str = "TRY") -> str:
    """Sayısal tutarı Türkçe para biçimine (ör. 219.779,04 TL) çevirir."""
    formatted = f"{float(amount):,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    unit = "TL" if str(currency or "TRY").upper() == "TRY" else str(currency).upper()
    return f"{formatted} {unit}"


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
    selected_supplier_id: Optional[str] = Field(default=None, max_length=64)
    override_reason: Optional[str] = Field(default=None, max_length=500)
    expected_grand_total: Optional[float] = Field(default=None, gt=0)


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

    rec_dump = rec.model_dump() if rec is not None else None
    comp_snapshot = state.get("comparison_snapshot")
    if comp_snapshot is None and rec_dump is not None:
        comp_snapshot = {
            "quantity": rec_dump.get("quantity"),
            "max_lead_time_days": rec_dump.get("max_lead_time_days") or (10 + int(state.get("retry_count", 0)) * 10),
            "unit_budget_limit": rec_dump.get("unit_budget_limit"),
            "max_total_budget": rec_dump.get("max_total_budget"),
            "days_until_stockout": inv.days_until_stockout if inv is not None else None,
            "selection_rule": rec_dump.get("selection_rule") or SELECTION_RULE_TR,
            "selected_supplier_id": rec_dump.get("selected_supplier_id"),
            "selected_supplier_name": rec_dump.get("selected_supplier_name"),
            "compared_suppliers": rec_dump.get("compared_suppliers") or [],
        }

    return {
        "thread_id": thread_id,
        "tenant_id": state["tenant_id"],
        "product_id": state["product_id"],
        "status": state["status"],
        "current_step": state["current_step"],
        "retry_count": state.get("retry_count", 0),
        "mode": mode,
        "inventory_analysis": inv.model_dump() if inv is not None else None,
        "recommendation": rec_dump,
        "comparison_snapshot": comp_snapshot,
        "approval": app_dec.model_dump() if app_dec is not None else None,
        "logistics_order": order.model_dump() if order is not None else None,
        "failure_reason": failure_reason,
        "audit_log": list(state.get("audit_log", [])),
        "errors": errors_list,
        "spans": spans,
        "trace_summary": summary,
    }


def _extract_comparison_snapshot(session_dict: Optional[dict]) -> Optional[dict]:
    """Oturum kaydından karar geçmişinde saklanacak şeffaf karşılaştırma özetini çıkarır."""
    if not session_dict:
        return None
    snap = session_dict.get("comparison_snapshot")
    if isinstance(snap, dict) and snap.get("compared_suppliers"):
        return snap
    rec = session_dict.get("recommendation")
    if isinstance(rec, dict) and rec.get("compared_suppliers"):
        inv = session_dict.get("inventory_analysis") or {}
        return {
            "quantity": rec.get("quantity"),
            "max_lead_time_days": rec.get("max_lead_time_days") or (10 + int(session_dict.get("retry_count") or 0) * 10),
            "unit_budget_limit": rec.get("unit_budget_limit"),
            "max_total_budget": rec.get("max_total_budget"),
            "days_until_stockout": inv.get("days_until_stockout"),
            "selection_rule": rec.get("selection_rule") or SELECTION_RULE_TR,
            "selected_supplier_id": rec.get("selected_supplier_id"),
            "selected_supplier_name": rec.get("selected_supplier_name"),
            "compared_suppliers": rec.get("compared_suppliers") or [],
        }
    return None


def _short_supplier_label(supplier_name: str) -> str:
    """Sözleşme adı için şirket son eklerini (A.Ş., Ltd., Şti.) sadeleştirir."""
    cleaned = re.sub(
        r"\s+(?:A\.?Ş\.?|Ltd\.?|LTD\.?|Şti\.?|ŞTİ\.?|San\.?\s*ve\s*Tic\.?)\s*$",
        "",
        str(supplier_name or "").strip(),
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or str(supplier_name or "Tedarikçi").strip()


def _humanize_single_citation(raw_citation: str, supplier_name: str) -> str:
    """Ham dosya/kod kaynağını normal kullanıcı için 'Tedarikçi sözleşmesi, Madde X.Y' biçimine çevirir."""
    raw = str(raw_citation or "").strip()
    clause_match = re.search(r"Madde[\s_-]*([0-9]+(?:\.[0-9]+)*)", raw, flags=re.IGNORECASE)
    short_sup = _short_supplier_label(supplier_name)
    if clause_match:
        return f"{short_sup} sözleşmesi, Madde {clause_match.group(1)}"
    if ".md" in raw or "CNT-" in raw:
        return f"{short_sup} sözleşmesi"
    return raw


def _sanitize_comparison_snapshot_for_role(snapshot: Optional[dict], role: str) -> Optional[dict]:
    """Admin dışı rollerde .md dosya adı ve CNT- sözleşme kodu yerine sade Türkçe kaynak döndürür."""
    if not isinstance(snapshot, dict) or role == "admin":
        return snapshot
    rows_out = []
    for row in (snapshot.get("compared_suppliers") or []):
        r_copy = dict(row)
        sup_name = str(r_copy.get("supplier_name") or "Tedarikçi")
        raw_cites = list(r_copy.get("contract_citations") or [])
        note = r_copy.get("discount_note")
        if isinstance(note, str) and note:
            for c_raw in raw_cites:
                if c_raw and c_raw in note:
                    note = note.replace(c_raw, _humanize_single_citation(c_raw, sup_name))
            note = re.sub(
                r"[A-Za-z0-9_.-]+\.md\s*\|\s*(Madde\s*[0-9]+(?:\.[0-9]+)*)\s*\|\s*CNT-[A-Z0-9-]+",
                lambda m: f"{_short_supplier_label(sup_name)} sözleşmesi, {m.group(1)}",
                note,
                flags=re.IGNORECASE,
            )
            note = re.sub(
                r"[A-Za-z0-9_.-]+\.md#(Madde-[0-9]+(?:\.[0-9]+)*)",
                lambda m: f"{_short_supplier_label(sup_name)} sözleşmesi, {m.group(1).replace('-', ' ')}",
                note,
                flags=re.IGNORECASE,
            )
            r_copy["discount_note"] = note
        if raw_cites:
            r_copy["contract_citations"] = [
                _humanize_single_citation(c_raw, sup_name) for c_raw in raw_cites
            ]
        rows_out.append(r_copy)
    return {**snapshot, "compared_suppliers": rows_out}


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
        self.contracts_dir = resolved_contracts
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
        contract_dirs = self.get_contract_dirs()
        _logger = logging.getLogger(__name__)
        # Yerel indeks her zaman ayrı koleksiyonda hazır tutulur (Gemini koparsa kesintisiz fallback için)
        local_embedder = LocalDeterministicEmbeddingProvider()
        self.local_store, _ = ingest_contracts(
            contracts_dir=contract_dirs[0],
            persist_directory=resolved_chroma,
            embedding_provider=local_embedder,
            extra_contracts_dirs=contract_dirs[1:],
        )
        # EMBEDDING_PROVIDER ayarına uy; Gemini erişilemezse çalışmayı kesmeden çevrimdışı moda geç
        self.embedding_fallback_active: bool = False
        self.embedding_status_message: str = "Kural tabanlı / çevrimdışı arama modu etkin."
        self.store = self.local_store
        self.active_embedding_provider: str = local_embedder.provider_name
        try:
            embedder = get_embedding_provider(self.settings)
            if embedder.provider_name != local_embedder.provider_name:
                primary_store, _ = ingest_contracts(
                    contracts_dir=contract_dirs[0],
                    persist_directory=resolved_chroma,
                    embedding_provider=embedder,
                    extra_contracts_dirs=contract_dirs[1:],
                )
                self.store = FallbackContractStore(
                    primary_store=primary_store,
                    fallback_store=self.local_store,
                    primary_provider_name=embedder.provider_name,
                    fallback_provider_name=local_embedder.provider_name,
                )
                self.active_embedding_provider = embedder.provider_name
                self.embedding_status_message = f"Canlı yapay zeka arama etkin ({embedder.provider_name})."
        except Exception as exc:
            if not is_recoverable_provider_error(exc):
                raise
            _logger.warning(
                "Embedding sağlayıcısı başlatılamadı (%s: %s); çevrimdışı moda düşüldü.",
                type(exc).__name__,
                _sanitize_error_message(exc),
            )
            self.embedding_fallback_active = True
            self.embedding_status_message = (
                "Yapay zeka arama hizmetine ulaşılamadı; sistem çevrimdışı modda çalışmaya devam ediyor."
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
        # Eşzamanlı onay yarışını engelleyen re-entrant thread_id kilitleri (kurtarma çağrısı kilitlenmesin)
        self._decision_locks: dict[str, threading.RLock] = {}
        # Eşzamanlı workflow/start çağrıları için (tenant_id, product_id) atomik rezervasyon kümesi
        self._in_flight_starts: set[tuple[str, str]] = set()
        self._locks_guard = threading.Lock()
        # Sunucu açılışında PO'su yazılmış ama awaiting_approval kalmış çökme artıklarını tamamla
        self.recover_all_completed_workflows()

    def recover_completed_workflow(
        self,
        tenant_id: str,
        thread_id: str,
        already_created_po,
        fallback_actor_user_id: Optional[str] = None,
    ) -> Optional[dict]:
        """
        PO'su veritabanına zaten yazılmış ama oturumu henüz 'completed' olmamış iş akışını
        gerçek tedarikçi, tutar, onaylayan ve override gerekçesiyle idempotent tamamlar.
        """
        with self.get_decision_lock(thread_id):
            existing = self.repo.get_workflow_session(thread_id) or self.sessions.get(thread_id)
            if existing is not None and existing.get("status") == "completed":
                return existing

            use_live = bool(existing and existing.get("mode") == "live_gemini")
            graph_values: dict = {}
            try:
                rec_graph = self.get_graph(use_live_llm=use_live)
                snap = rec_graph.get_state({"configurable": {"thread_id": thread_id}})
                graph_values = dict(snap.values or {})
            except Exception:
                graph_values = {}

            graph_rec = graph_values.get("recommendation")
            graph_rec_dict = (
                graph_rec.model_dump()
                if hasattr(graph_rec, "model_dump")
                else (dict(graph_rec) if isinstance(graph_rec, dict) else None)
            )
            graph_app = graph_values.get("approval")
            graph_app_dict = (
                graph_app.model_dump()
                if hasattr(graph_app, "model_dump")
                else (dict(graph_app) if isinstance(graph_app, dict) else None)
            )

            pending_ov = existing.get("pending_override") if existing is not None else None
            if (
                isinstance(pending_ov, dict)
                and pending_ov.get("selected_supplier_id") != already_created_po.supplier_id
            ):
                pending_ov = None

            initiator_uid = (
                already_created_po.initiated_by_user_id
                or (
                    existing.get("initiated_by_user_id") or existing.get("initiated_by_username")
                    if existing is not None
                    else None
                )
            )
            approver_uid = (
                already_created_po.approved_by_user_id
                or (graph_app_dict or {}).get("approver_user_id")
                or (pending_ov or {}).get("approver_user_id")
                or fallback_actor_user_id
            )
            override_reason_text = (
                (graph_app_dict or {}).get("override_reason")
                or (pending_ov or {}).get("reason")
                or (graph_app_dict or {}).get("comment")
                or ""
            )

            orig_rec = None
            if existing is not None:
                if existing.get("original_recommendation"):
                    orig_rec = dict(existing["original_recommendation"])
                elif (
                    existing.get("recommendation")
                    and existing["recommendation"].get("selected_supplier_id") != already_created_po.supplier_id
                ):
                    orig_rec = dict(existing["recommendation"])

            # Gerçek tedarikçi adını graph state -> pending_override -> compared_suppliers -> quotes sırasıyla bul
            real_sup_name = already_created_po.supplier_id
            if graph_rec_dict and graph_rec_dict.get("selected_supplier_id") == already_created_po.supplier_id:
                real_sup_name = graph_rec_dict.get("selected_supplier_name") or real_sup_name
            elif pending_ov and pending_ov.get("selected_supplier_name"):
                real_sup_name = pending_ov["selected_supplier_name"]
            else:
                comp_hit = next(
                    (
                        c for c in ((orig_rec or (existing or {}).get("recommendation") or {}).get("compared_suppliers") or [])
                        if c.get("supplier_id") == already_created_po.supplier_id
                    ),
                    None,
                )
                if comp_hit and comp_hit.get("supplier_name"):
                    real_sup_name = comp_hit["supplier_name"]
                else:
                    q_hit = next(
                        (
                            q for q in self.repo.get_supplier_quotes(tenant_id, already_created_po.product_id)
                            if q.supplier_id == already_created_po.supplier_id
                        ),
                        None,
                    )
                    if q_hit is not None:
                        real_sup_name = q_hit.supplier_name

            if (
                graph_rec_dict
                and graph_rec_dict.get("selected_supplier_id") == already_created_po.supplier_id
                and abs(
                    float((graph_rec_dict.get("cost_breakdown") or {}).get("grand_total") or 0.0)
                    - already_created_po.grand_total
                ) <= 0.01
            ):
                recovered_rec = graph_rec_dict
            elif orig_rec is not None or (existing and existing.get("recommendation")):
                base_rec = dict(orig_rec or existing["recommendation"])
                base_cost = dict(base_rec.get("cost_breakdown") or {})
                base_cost["grand_total"] = already_created_po.grand_total
                base_cost["currency"] = already_created_po.currency
                base_rec.update(
                    {
                        "selected_supplier_id": already_created_po.supplier_id,
                        "selected_supplier_name": real_sup_name,
                        "cost_breakdown": base_cost,
                    }
                )
                recovered_rec = base_rec
            else:
                recovered_rec = None

            recovered = dict(existing) if existing is not None else {
                "thread_id": thread_id,
                "tenant_id": tenant_id,
                "product_id": already_created_po.product_id,
                "mode": "offline",
            }
            recovered.pop("pending_override", None)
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
            if recovered_rec is not None:
                recovered["recommendation"] = recovered_rec
            if orig_rec is not None:
                recovered["original_recommendation"] = orig_rec
            if graph_app_dict is not None:
                recovered["approval"] = graph_app_dict
            elif pending_ov is not None:
                recovered["approval"] = ApprovalDecision(
                    status="approved",
                    approver_name=pending_ov.get("approver_name") or "Yetkili",
                    approver_user_id=approver_uid,
                    comment=override_reason_text or None,
                    override_reason=override_reason_text or None,
                    approved_supplier_id=already_created_po.supplier_id,
                    approved_grand_total=already_created_po.grand_total,
                ).model_dump()

            events_to_write: list[dict] = []
            if orig_rec is not None and orig_rec.get("selected_supplier_id") != already_created_po.supplier_id:
                events_to_write.append(
                    {
                        "actor_user_id": approver_uid,
                        "action": "supplier_changed",
                        "resource_type": "workflow",
                        "resource_id": thread_id,
                        "reason": override_reason_text,
                        "details": {
                            "product_id": already_created_po.product_id,
                            "original_supplier_id": orig_rec.get("selected_supplier_id"),
                            "original_supplier_name": orig_rec.get("selected_supplier_name"),
                            "original_grand_total": float((orig_rec.get("cost_breakdown") or {}).get("grand_total") or 0.0),
                            "selected_supplier_id": already_created_po.supplier_id,
                            "selected_supplier_name": real_sup_name,
                            "new_grand_total": already_created_po.grand_total,
                        },
                    }
                )
            events_to_write.append(
                {
                    "actor_user_id": approver_uid,
                    "action": "workflow_recovered_completed",
                    "resource_type": "workflow",
                    "resource_id": thread_id,
                    "reason": "Sipariş veritabanında mevcut olduğu için oturum tamamlandı olarak kurtarıldı.",
                    "details": {
                        "product_id": already_created_po.product_id,
                        "order_id": already_created_po.order_id,
                        "supplier_name": real_sup_name,
                        "grand_total": already_created_po.grand_total,
                        "currency": already_created_po.currency,
                    },
                }
            )
            # Oturum tamamlama ve denetim olaylarını tek atomik DB transaction'ında yaz
            won = self.repo.complete_workflow_session_and_audit(
                tenant_id=tenant_id,
                thread_id=thread_id,
                product_id=already_created_po.product_id,
                mode=recovered.get("mode", "offline"),
                initiated_by_user_id=initiator_uid,
                approved_by_user_id=approver_uid,
                payload=recovered,
                audit_events=events_to_write,
            )
            if not won:
                latest = self.repo.get_workflow_session(thread_id)
                if latest is not None:
                    self.sessions[thread_id] = latest
                    return latest
            self.sessions[thread_id] = recovered
            return recovered

    def recover_all_completed_workflows(self, tenant_id: Optional[str] = None) -> int:
        """PO'su zaten oluşmuş ama hâlâ bekleyen tüm oturumları otomatik tamamlar."""
        stale_pairs = self.repo.list_awaiting_workflows_with_existing_po(tenant_id=tenant_id)
        count = 0
        for ws, po in stale_pairs:
            self.recover_completed_workflow(
                tenant_id=ws["tenant_id"],
                thread_id=ws["thread_id"],
                already_created_po=po,
            )
            count += 1
        return count

    def get_decision_lock(self, thread_id: str) -> threading.RLock:
        """Aynı thread_id için gelen eşzamanlı onay isteklerini atomik sıraya koyar (re-entrant)."""
        with self._locks_guard:
            lock = self._decision_locks.get(thread_id)
            if lock is None:
                lock = threading.RLock()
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

    def get_embedding_status(self) -> dict:
        """Açılış veya çalışma anındaki arama sağlayıcısı fallback durumunu döndürür."""
        if self.embedding_fallback_active:
            return {
                "embedding_provider": self.active_embedding_provider,
                "embedding_fallback_active": True,
                "embedding_status_message": self.embedding_status_message,
            }
        if isinstance(self.store, FallbackContractStore) and self.store.last_fallback_active:
            return {
                "embedding_provider": self.store.fallback_provider_name,
                "embedding_fallback_active": True,
                "embedding_status_message": self.store.last_fallback_message,
            }
        return {
            "embedding_provider": self.active_embedding_provider,
            "embedding_fallback_active": False,
            "embedding_status_message": self.embedding_status_message,
        }

    def get_contract_dirs(self) -> list[Path]:
        """Ana sözleşme klasörünü ve tenant_anadolu yüklüyse alt klasörünü döndürür."""
        base_dir = Path(self.contracts_dir)
        dirs = [base_dir]
        anadolu_dir = base_dir / "anadolu"
        if anadolu_dir.is_dir() and self.repo.get_tenant("tenant_anadolu") is not None:
            dirs.append(anadolu_dir)
        return dirs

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
    @app.get("/history", include_in_schema=False)
    @app.get("/eval", include_in_schema=False)
    @app.get("/users", include_in_schema=False)
    def serve_index():
        """Tüm ön yüz sayfaları (/, /orders, /contracts, /history, /eval, /users) için SaaS kabuğunu sunar."""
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
            **runtime.get_embedding_status(),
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
        tenant_order = {"tenant_anadolu": 0, "tenant_alpha": 1, "tenant_beta": 2}
        role_order = {"admin": 0, "approver": 1, "operator": 2, "viewer": 3}
        demo_users.sort(
            key=lambda u: (
                tenant_order.get(u["tenant_id"], 99),
                u["tenant_id"],
                role_order.get(u["role"], 99),
            )
        )
        tenant_names: dict[str, str] = {}
        for u in demo_users:
            tid = u["tenant_id"]
            if tid not in tenant_names:
                tenant = runtime.repo.get_tenant(tid)
                tenant_names[tid] = tenant["name"] if tenant else tid
        return {
            "accounts": [
                {
                    "user_id": u["user_id"],
                    "email": u["email"],
                    "tenant_id": u["tenant_id"],
                    "tenant_name": tenant_names.get(u["tenant_id"], u["tenant_id"]),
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

        # PO'su başka süreçte yazılmış ama oturumu henüz tamamlanmamış çökme artıklarını kapat
        runtime.recover_all_completed_workflows(tenant_id=tenant_id)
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
        product_name_map = {p.product_id: p.name for p in products}
        supplier_name_map = runtime.repo.list_supplier_names(tenant_id)
        orders = [
            {
                **o.model_dump(),
                "product_name": product_name_map.get(o.product_id, o.product_id),
                "supplier_name": supplier_name_map.get(o.supplier_id, o.supplier_id),
            }
            for o in runtime.repo.list_purchase_orders(tenant_id)
        ]
        # Kalıcı SQLite workflow_sessions tablosundan oku (restart sonrası bekleyen onaylar korunur);
        # admin dışı rollerde teknik trace (spans, trace_summary) gizlenir.
        current_session = runtime.get_valid_session(authorization)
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
            # Faz 6A: Onay bekleyen her talep BAĞIMSIZ doğrulayıcıyla kontrol edilir.
            # Bir talebin sözleşme araması hata verirse tüm dashboard 500 dönmez; yalnızca o kart etkilenir.
            if enriched.get("status") == "awaiting_approval" and enriched.get("recommendation"):
                rec_d = enriched["recommendation"]
                prod_id_d = enriched["product_id"]
                rec_qty_d = int(rec_d.get("quantity") or 0)
                max_lt_d = int(rec_d.get("max_lead_time_days") or (10 + int(enriched.get("retry_count") or 0) * 10))
                inv_d = enriched.get("inventory_analysis")
                inv_obj_d = InventoryAnalysis(**inv_d) if isinstance(inv_d, dict) else None
                try:
                    verify_res = verify_recommendation_independently(
                        repo=runtime.repo,
                        store=runtime.store,
                        tenant_id=tenant_id,
                        product_id=prod_id_d,
                        recommendation=rec_d,
                        max_lead_time_days=max_lt_d,
                    )
                    enriched["verification_status"] = verify_res["status"]
                    enriched["verification_message"] = verify_res["message"]
                    try:
                        live_eval = evaluate_live_comparison(
                            repo=runtime.repo,
                            store=runtime.store,
                            tenant_id=tenant_id,
                            product_id=prod_id_d,
                            quantity=max(1, rec_qty_d),
                            max_lead_time_days=max_lt_d,
                            inventory_analysis=inv_obj_d,
                        )
                        live_snap = live_eval.get("comparison_snapshot")
                        enriched["live_comparison"] = live_snap
                        if live_snap:
                            enriched["comparison_snapshot"] = live_snap
                    except Exception as live_exc:
                        # Tablo yenileme hatası bağımsız doğrulayıcının kararını gizlememeli
                        logging.getLogger(__name__).warning(
                            "Canlı karşılaştırma tablosu yenilenemedi (thread=%s): %s: %s",
                            enriched.get("thread_id"),
                            type(live_exc).__name__,
                            _sanitize_error_message(live_exc),
                        )
                        enriched["live_comparison"] = None
                except Exception as exc:
                    logging.getLogger(__name__).error(
                        "Öneri doğrulama başarısız (thread=%s): %s: %s",
                        enriched.get("thread_id"),
                        type(exc).__name__,
                        _sanitize_error_message(exc),
                    )
                    enriched["verification_status"] = "check_failed"
                    enriched["verification_message"] = "Şu anda kontrol edilemedi."
                    enriched["live_comparison"] = None

            if ctx.role != "admin":
                if enriched.get("comparison_snapshot"):
                    enriched["comparison_snapshot"] = _sanitize_comparison_snapshot_for_role(
                        enriched["comparison_snapshot"], ctx.role
                    )
                if enriched.get("live_comparison"):
                    enriched["live_comparison"] = _sanitize_comparison_snapshot_for_role(
                        enriched["live_comparison"], ctx.role
                    )
                tenant_sessions.append(
                    {k: v for k, v in enriched.items() if k not in ("spans", "trace_summary")}
                )
            else:
                tenant_sessions.append(enriched)

        return {
            "tenant": tenant_info,
            "gemini_configured": runtime.is_gemini_configured(),
            "products": product_rows,
            "sessions": tenant_sessions,
            "orders": orders,
            **runtime.get_embedding_status(),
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
                fallback_note: Optional[str] = None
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
                except Exception as exc:
                    if not payload.use_live_llm or not is_recoverable_provider_error(exc):
                        raise
                    logging.getLogger(__name__).warning(
                        "Canlı LLM ulaşılamadı (%s: %s); talep çevrimdışı modda değerlendirildi.",
                        type(exc).__name__,
                        _sanitize_error_message(exc),
                    )
                    # Canlı LLM ulaşılamazsa kullanıcıyı kilitleme; çevrimdışı modda tamamla ve dürüstçe bildir
                    mode = "offline"
                    fallback_note = (
                        "Canlı yapay zeka hizmetine ulaşılamadı; talep çevrimdışı modda değerlendirildi."
                    )
                    graph = runtime.get_graph(use_live_llm=False)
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
                if fallback_note:
                    serialized["llm_fallback_active"] = True
                    serialized["llm_fallback_message"] = fallback_note
                    serialized["audit_log"] = [fallback_note, *(serialized.get("audit_log") or [])]
                serialized.update(runtime.get_embedding_status())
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
                    reason=(
                        f"{(serialized.get('inventory_analysis') or {}).get('product_name') or payload.product_id} "
                        "için satın alma talebi başlatıldı."
                    ),
                    details={
                        "product_id": payload.product_id,
                        "status": serialized["status"],
                    },
                )
                if serialized["status"] == "failed":
                    # Teklif alınamayan veya bütçe dışı kalan talepleri karar geçmişine ayrıca kaydet
                    runtime.repo.append_audit_event(
                        tenant_id=ctx.tenant_id,
                        actor_user_id=session["user_id"],
                        action="workflow_failed",
                        resource_type="workflow",
                        resource_id=thread_id,
                        reason=serialized.get("failure_reason") or "Uygun tedarikçi teklifi bulunamadı.",
                        details={
                            "product_id": payload.product_id,
                            "comparison_snapshot": _extract_comparison_snapshot(serialized),
                        },
                    )
                runtime.sessions[thread_id] = serialized
                if ctx.role != "admin" and serialized.get("comparison_snapshot"):
                    return {
                        **serialized,
                        "comparison_snapshot": _sanitize_comparison_snapshot_for_role(
                            serialized["comparison_snapshot"], ctx.role
                        ),
                    }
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
                # gerçek tedarikçi, tutar, onaylayan ve override gerekçesiyle tamamla.
                already_created_po = runtime.repo.get_purchase_order_by_thread(ctx.tenant_id, thread_id)
                if already_created_po is not None and payload.decision == "rejected":
                    raise HTTPException(
                        status_code=409,
                        detail="Bu talep için zaten bir sipariş oluşturulduğu için reddedilemez.",
                    )
                if already_created_po is not None and (
                    existing is None or existing.get("status") != "completed"
                ):
                    return runtime.recover_completed_workflow(
                        tenant_id=ctx.tenant_id,
                        thread_id=thread_id,
                        already_created_po=already_created_po,
                        fallback_actor_user_id=session["user_id"],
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

                def _cancel_stale_workflow(reason_text: str) -> None:
                    """Güncelliğini yitiren talebi hem DB'de hem graf thread'inde kapatıp 409 döndürür."""
                    prod_id_local = existing["product_id"]
                    existing.pop("pending_override", None)
                    existing["status"] = "cancelled"
                    existing["errors"] = list(existing.get("errors") or []) + [
                        f"Bayat onay engellendi: {reason_text}"
                    ]
                    existing["updated_at"] = datetime.now(timezone.utc).isoformat()
                    runtime.repo.save_workflow_session(
                        thread_id=thread_id,
                        tenant_id=ctx.tenant_id,
                        product_id=prod_id_local,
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
                        details={
                            "product_id": prod_id_local,
                            "comparison_snapshot": _extract_comparison_snapshot(existing),
                        },
                    )
                    runtime.sessions[thread_id] = existing
                    graph_config_local = {"configurable": {"thread_id": thread_id}}
                    graph.update_state(
                        graph_config_local,
                        {
                            "status": "cancelled",
                            "current_step": "cancelled",
                            "approval": ApprovalDecision(
                                status="rejected",
                                approver_name="Sistem",
                                comment=f"Güncelliğini yitirdiği için kapatıldı: {reason_text}",
                            ),
                        },
                        as_node="reject_order",
                    )
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Onay bekleyen talep güncelliğini yitirdi; sipariş oluşturulmadı ve "
                            f"eski talep kapatıldı. Lütfen yeni bir karşılaştırma başlatın. ({reason_text})"
                        ),
                    )

                # Bayat onay (Stale approval) ve alternatif tedarikçi seçimi (override) kontrolü:
                # Onay anında fiyat, geçerlilik, teslim süresi, para birimi, MOQ, sözleşme indirimi,
                # bütçe, ihtiyaç miktarı ve ekranda gösterilen toplam tutar (expected_grand_total) doğrulanır.
                override_info: Optional[dict] = None
                original_recommendation_snapshot: Optional[dict] = None
                approved_rec_obj: Optional[PurchaseRecommendation] = None
                approved_sup_id_for_check: Optional[str] = None
                approved_total_for_check: Optional[float] = None
                override_reason_for_resume: Optional[str] = None
                pending_override_saved = False
                if payload.decision == "approved" and existing is not None and existing.get("recommendation"):
                    rec_data = existing["recommendation"]
                    prod_id = existing["product_id"]
                    orig_sup_id = rec_data["selected_supplier_id"]
                    target_sup_id = (payload.selected_supplier_id or orig_sup_id).strip()
                    is_override = target_sup_id != orig_sup_id
                    rec_qty = int(rec_data["quantity"])
                    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    quotes_now = runtime.repo.get_supplier_quotes(ctx.tenant_id, prod_id)
                    product_now = runtime.repo.get_product(ctx.tenant_id, prod_id)

                    if is_override:
                        # Alternatif tedarikçi seçildiğinde gerekçe sunucuda zorunludur
                        override_reason_clean = (payload.override_reason or "").strip()
                        if not override_reason_clean:
                            raise HTTPException(
                                status_code=400,
                                detail="Farklı bir tedarikçi seçtiğinizde gerekçe yazmanız zorunludur.",
                            )

                        # Yalnızca ön elemeden geçmiş ve bütçe-içi adaylar ('selected' / 'alternative') seçilebilir
                        prev_target_comp = next(
                            (
                                c for c in (rec_data.get("compared_suppliers") or [])
                                if c.get("supplier_id") == target_sup_id
                            ),
                            None,
                        )
                        if prev_target_comp is None or prev_target_comp.get("status") not in ("selected", "alternative"):
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "Seçilen tedarikçi bu ürün için uygun adaylar arasında yer almıyor; "
                                    "sipariş oluşturulmadı."
                                ),
                            )

                        # İhtiyaç azaldıysa talebi kapat (Phase 1.3 & 1.4 kuralı override için de geçerli)
                        stale_need_reasons: list[str] = []
                        if product_now is None:
                            stale_need_reasons.append(f"Ürün ('{prod_id}') artık envanterde bulunmuyor.")
                        else:
                            open_qty_now = runtime.repo.get_open_order_quantity(ctx.tenant_id, prod_id)
                            required_qty_now = max(0, product_now.target_stock - (product_now.current_stock + open_qty_now))
                            if required_qty_now < rec_qty:
                                stale_need_reasons.append(
                                    f"Gerekli sipariş miktarı onaylanan miktarın altına düşmüş "
                                    f"(onaylanan: {rec_qty} adet, güncel ihtiyaç: {required_qty_now} adet)."
                                )
                        if stale_need_reasons:
                            _cancel_stale_workflow(" ".join(stale_need_reasons))

                        target_quote = next((q for q in quotes_now if q.supplier_id == target_sup_id), None)
                        if target_quote is None:
                            _cancel_stale_workflow("Seçilen tedarikçinin güncel teklifi bulunamadı.")
                        if target_quote.valid_until < today_str:
                            _cancel_stale_workflow(
                                f"Seçilen tedarikçinin teklif süresi dolmuş ({target_quote.valid_until})."
                            )
                        if str(target_quote.currency).strip().upper() != "TRY":
                            _cancel_stale_workflow(
                                "Seçilen tedarikçinin teklifi TL dışında bir para biriminde."
                            )
                        if rec_qty < int(target_quote.moq):
                            _cancel_stale_workflow(
                                f"Sipariş adedi ({rec_qty}) seçilen tedarikçinin en az alım şartının ({target_quote.moq}) altında kalıyor."
                            )

                        # Sözleşme indirimini ve KDV dahil maliyeti Python'da deterministik yeniden hesapla
                        inv_snapshot = existing.get("inventory_analysis")
                        inv_obj = (
                            InventoryAnalysis(**inv_snapshot)
                            if isinstance(inv_snapshot, dict)
                            else None
                        )
                        try:
                            recheck_contract = run_contract_agent(
                                state={
                                    "tenant_id": ctx.tenant_id,
                                    "product_id": prod_id,
                                    "supplier_quotes": [target_quote],
                                    "inventory_analysis": inv_obj,
                                },
                                store=runtime.store,
                                llm=None,
                                repo=runtime.repo,
                            )
                        except Exception as exc:
                            logging.getLogger(__name__).error(
                                "Alternatif tedarikçi sözleşme kontrolü başarısız (thread=%s): %s: %s",
                                thread_id,
                                type(exc).__name__,
                                _sanitize_error_message(exc),
                            )
                            raise HTTPException(
                                status_code=503,
                                detail=(
                                    "Teklif ve sözleşme kontrolü şu anda yapılamadığı için onay işlemi "
                                    "tamamlanamadı. Talep iptal edilmedi; lütfen daha sonra tekrar deneyin."
                                ),
                            ) from exc
                        fresh_discount, fresh_citations, _ = _match_supplier_contract_benefits(
                            supplier_id=target_sup_id,
                            clauses=recheck_contract.get("contract_clauses") or [],
                            product_id=prod_id,
                        )
                        proc_tools = {t.name: t for t in create_procurement_tools()}
                        calc_dict = proc_tools["calculate_order_cost"].invoke(
                            {
                                "unit_price": target_quote.unit_price,
                                "quantity": rec_qty,
                                "discount_rate": fresh_discount,
                                "tax_rate": 20.0,
                                "currency": target_quote.currency,
                            }
                        )
                        new_breakdown = CostBreakdown(**calc_dict)

                        # Bütçe sınırı kontrolü — teklif bütçeyi aştıysa eski talebi kapat ki yeniden başlatılabilsin
                        if product_now is not None and product_now.unit_budget_limit is not None:
                            max_total_budget = round(product_now.unit_budget_limit * rec_qty * 1.20, 2)
                            budget_res = proc_tools["check_budget_compliance"].invoke(
                                {"grand_total": new_breakdown.grand_total, "max_budget": max_total_budget}
                            )
                            if not bool(budget_res["within_budget"]):
                                _cancel_stale_workflow(
                                    "Seçilen tedarikçinin güncel tutarı belirlenen bütçe sınırını aşıyor."
                                )

                        # Teklif verileri karşılaştırma anına göre değiştiyse eski talebi kapat ve yeni karşılaştırmaya izin ver
                        if (
                            abs(float(target_quote.unit_price) - float(prev_target_comp["unit_price"])) > 1e-6
                            or int(target_quote.lead_time_days) != int(prev_target_comp["lead_time_days"])
                            or abs(fresh_discount - float(prev_target_comp.get("discount_rate") or 0.0)) > 1e-6
                        ):
                            _cancel_stale_workflow(
                                "Seçilen tedarikçinin teklif veya sözleşme bilgileri değişti."
                            )

                        # Teklif güncel ama ekranda gösterilen tutar uyuşmuyorsa sipariş oluşturma; talep açık kalsın
                        if (
                            payload.expected_grand_total is not None
                            and abs(new_breakdown.grand_total - payload.expected_grand_total) > 0.01
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "Ekrandaki toplam tutar güncel tutarla uyuşmuyor; "
                                    "sipariş oluşturulmadı. Lütfen sayfayı yenileyip tekrar kontrol edin."
                                ),
                            )

                        # Güncellenmiş öneri nesnesini oluştur; graf checkpoint'ine update_state YAPMADAN
                        # Command(resume=...) içinde atomik olarak gönder!
                        original_recommendation_snapshot = dict(rec_data)
                        updated_compared = []
                        for item in (rec_data.get("compared_suppliers") or []):
                            row = dict(item)
                            if row.get("supplier_id") == target_sup_id:
                                row["status"] = "selected"
                                row["grand_total"] = new_breakdown.grand_total
                                row["discount_rate"] = new_breakdown.discount_rate
                                row["reason"] = "Onay yetkilisi tarafından alternatif olarak seçildi."
                            elif row.get("supplier_id") == orig_sup_id:
                                row["status"] = "alternative"
                                row["reason"] = "İlk önerilen tedarikçi (yetkili başka tedarikçi seçti)."
                            updated_compared.append(row)

                        updated_rec_dict = dict(rec_data)
                        updated_rec_dict.update(
                            {
                                "selected_supplier_id": target_quote.supplier_id,
                                "selected_supplier_name": target_quote.supplier_name,
                                "cost_breakdown": new_breakdown.model_dump(),
                                "expected_delivery_days": int(target_quote.lead_time_days),
                                "applied_contract_citations": fresh_citations,
                                "justification": (
                                    f"Onay yetkilisi tarafından {target_quote.supplier_name} seçildi. "
                                    f"Gerekçe: {override_reason_clean}"
                                ),
                                "compared_suppliers": updated_compared,
                            }
                        )
                        approved_rec_obj = PurchaseRecommendation(**updated_rec_dict)
                        approved_sup_id_for_check = approved_rec_obj.selected_supplier_id
                        approved_total_for_check = approved_rec_obj.cost_breakdown.grand_total
                        override_reason_for_resume = override_reason_clean
                        override_info = {
                            "product_id": prod_id,
                            "original_supplier_id": orig_sup_id,
                            "original_supplier_name": rec_data.get("selected_supplier_name"),
                            "original_grand_total": float(rec_data["cost_breakdown"]["grand_total"]),
                            "selected_supplier_id": target_quote.supplier_id,
                            "selected_supplier_name": target_quote.supplier_name,
                            "new_grand_total": new_breakdown.grand_total,
                            "reason": override_reason_clean,
                        }
                        # Çökme kurtarması için pending_override bilgisini yalnızca oturum hâlâ awaiting_approval ise kaydet
                        pending_ov_data = {
                            **override_info,
                            "approver_user_id": session["user_id"],
                            "approver_name": ctx.user_name,
                        }
                        if not runtime.repo.set_pending_override_if_awaiting(
                            tenant_id=ctx.tenant_id,
                            thread_id=thread_id,
                            pending_override=pending_ov_data,
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail="Bu talep artık onay beklemiyor; sipariş oluşturulmadı.",
                            )
                        pending_override_saved = True
                    else:
                        sel_sup_id = orig_sup_id
                        quoted_unit_price = float(rec_data["cost_breakdown"]["unit_price"])
                        quoted_currency = str(rec_data["cost_breakdown"]["currency"]).strip().upper()
                        quoted_discount = float(rec_data["cost_breakdown"]["discount_rate"])
                        quoted_lead_time = int(rec_data["expected_delivery_days"])

                        prev_comp = next(
                            (
                                c for c in (rec_data.get("compared_suppliers") or [])
                                if c.get("supplier_id") == sel_sup_id
                            ),
                            None,
                        )
                        quoted_moq = int(prev_comp["moq"]) if prev_comp and prev_comp.get("moq") is not None else None

                        stale_reasons: list[str] = []
                        if product_now is None:
                            stale_reasons.append(f"Ürün ('{prod_id}') artık envanterde bulunmuyor.")
                        else:
                            open_qty_now = runtime.repo.get_open_order_quantity(ctx.tenant_id, prod_id)
                            required_qty_now = max(0, product_now.target_stock - (product_now.current_stock + open_qty_now))
                            if required_qty_now < rec_qty:
                                stale_reasons.append(
                                    f"Gerekli sipariş miktarı onaylanan miktarın altına düşmüş "
                                    f"(onaylanan: {rec_qty} adet, güncel ihtiyaç: {required_qty_now} adet; "
                                    f"stok={product_now.current_stock}, açık sipariş={open_qty_now})."
                                )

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

                        if stale_reasons:
                            _cancel_stale_workflow(" ".join(stale_reasons))

                        current_grand_total = float(rec_data["cost_breakdown"]["grand_total"])
                        # Faz 6A: Bağımsız doğrulayıcıyla (run_procurement_agent çağırmadan) yeniden kontrol et
                        max_lt_check = int(
                            rec_data.get("max_lead_time_days")
                            or (10 + int(existing.get("retry_count") or 0) * 10)
                        )
                        try:
                            independent_check = verify_recommendation_independently(
                                repo=runtime.repo,
                                store=runtime.store,
                                tenant_id=ctx.tenant_id,
                                product_id=prod_id,
                                recommendation=rec_data,
                                max_lead_time_days=max_lt_check,
                            )
                        except Exception as exc:
                            logging.getLogger(__name__).error(
                                "Onay anı bağımsız kontrol başarısız (thread=%s): %s: %s",
                                thread_id,
                                type(exc).__name__,
                                _sanitize_error_message(exc),
                            )
                            raise HTTPException(
                                status_code=503,
                                detail=(
                                    "Teklif ve sözleşme kontrolü şu anda yapılamadığı için onay işlemi "
                                    "tamamlanamadı. Talep iptal edilmedi; lütfen daha sonra tekrar deneyin."
                                ),
                            ) from exc
                        if independent_check["status"] != "verified":
                            _cancel_stale_workflow(independent_check["message"])
                        if (
                            payload.expected_grand_total is not None
                            and abs(current_grand_total - payload.expected_grand_total) > 0.01
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "Ekrandaki toplam tutar güncel tutarla uyuşmuyor; "
                                    "sipariş oluşturulmadı. Lütfen sayfayı yenileyip tekrar kontrol edin."
                                ),
                            )
                        # Override olmayan onayda da graf recommendation değerini ekrandakiyle birebir eşitle
                        approved_rec_obj = PurchaseRecommendation(**rec_data)
                        approved_sup_id_for_check = approved_rec_obj.selected_supplier_id
                        approved_total_for_check = approved_rec_obj.cost_breakdown.grand_total

                # Reddetme kararında önce DB transaction'ı kazanmalıdır (PO yok + hâlâ awaiting_approval).
                # Kaybederse 409 döner; graf güncellenmez ve hiçbir denetim olayı yazılmaz.
                if payload.decision == "rejected":
                    rejected_payload = runtime.repo.reject_workflow_session(
                        tenant_id=ctx.tenant_id,
                        thread_id=thread_id,
                        approved_by_user_id=session["user_id"],
                        approver_name=ctx.user_name,
                        comment=(payload.comment or "").strip(),
                    )
                    try:
                        final_state = resume_procurement_approval(
                            graph=graph,
                            thread_id=thread_id,
                            tenant_id=ctx.tenant_id,
                            decision="rejected",
                            approver_name=ctx.user_name,
                            comment=payload.comment,
                            context=ctx,
                            approver_user_id=session["user_id"],
                            allow_logistics_retry=True,
                        )
                    except ValueError:
                        runtime.repo.append_audit_event(
                            tenant_id=ctx.tenant_id,
                            actor_user_id=session["user_id"],
                            action="workflow_rejected",
                            resource_type="workflow",
                            resource_id=thread_id,
                            reason=payload.comment or "",
                            details={
                                "product_id": rejected_payload.get("product_id"),
                                "order_id": None,
                                "comparison_snapshot": _extract_comparison_snapshot(rejected_payload),
                            },
                        )
                        runtime.sessions[thread_id] = rejected_payload
                        return rejected_payload
                else:
                    # Önceki kesintiye uğramış override'dan pending_override kalmışsa güvenli şekilde temizle
                    if not pending_override_saved and existing is not None and "pending_override" in existing:
                        runtime.repo.clear_pending_override_if_awaiting(ctx.tenant_id, thread_id)

                    try:
                        final_state = resume_procurement_approval(
                            graph=graph,
                            thread_id=thread_id,
                            tenant_id=ctx.tenant_id,
                            decision=payload.decision,
                            approver_name=ctx.user_name,
                            comment=payload.comment,
                            context=ctx,
                            approver_user_id=session["user_id"],
                            approved_recommendation=approved_rec_obj,
                            approved_supplier_id=approved_sup_id_for_check,
                            approved_grand_total=approved_total_for_check,
                            override_reason=override_reason_for_resume,
                            allow_logistics_retry=True,
                        )
                    except Exception:
                        # Yalnızca oturum hâlâ awaiting_approval ve PO yoksa pending_override temizle
                        if pending_override_saved and existing is not None:
                            if runtime.repo.get_purchase_order_by_thread(ctx.tenant_id, thread_id) is None:
                                runtime.repo.clear_pending_override_if_awaiting(ctx.tenant_id, thread_id)
                        raise
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=str(exc) or "Bu talep üzerinde işlem yapılamadı.",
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
            if original_recommendation_snapshot is not None:
                serialized["original_recommendation"] = original_recommendation_snapshot
            serialized["updated_at"] = datetime.now(timezone.utc).isoformat()
            final_rec = serialized.get("recommendation") or {}
            final_cost = final_rec.get("cost_breakdown") or {}
            if payload.decision == "approved" and serialized["status"] == "completed":
                history_snapshot = _extract_comparison_snapshot(
                    {**serialized, "recommendation": original_recommendation_snapshot or final_rec}
                )
                events_to_write: list[dict] = []
                if override_info is not None:
                    events_to_write.append(
                        {
                            "actor_user_id": session["user_id"],
                            "action": "supplier_changed",
                            "resource_type": "workflow",
                            "resource_id": thread_id,
                            "reason": override_info["reason"],
                            "details": {
                                "product_id": override_info["product_id"],
                                "original_supplier_id": override_info["original_supplier_id"],
                                "original_supplier_name": override_info["original_supplier_name"],
                                "original_grand_total": override_info["original_grand_total"],
                                "selected_supplier_id": override_info["selected_supplier_id"],
                                "selected_supplier_name": override_info["selected_supplier_name"],
                                "new_grand_total": override_info["new_grand_total"],
                                "comparison_snapshot": history_snapshot,
                            },
                        }
                    )
                events_to_write.append(
                    {
                        "actor_user_id": session["user_id"],
                        "action": "workflow_approved",
                        "resource_type": "workflow",
                        "resource_id": thread_id,
                        "reason": payload.comment or "",
                        "details": {
                            "product_id": serialized["product_id"],
                            "order_id": (serialized.get("logistics_order") or {}).get("order_id"),
                            "supplier_name": final_rec.get("selected_supplier_name"),
                            "grand_total": final_cost.get("grand_total"),
                            "currency": final_cost.get("currency", "TRY"),
                            "comparison_snapshot": history_snapshot,
                        },
                    }
                )
                won = runtime.repo.complete_workflow_session_and_audit(
                    tenant_id=ctx.tenant_id,
                    thread_id=thread_id,
                    product_id=serialized["product_id"],
                    mode=mode,
                    initiated_by_user_id=initiator_uid,
                    approved_by_user_id=session["user_id"],
                    payload=serialized,
                    audit_events=events_to_write,
                )
                if not won:
                    latest = runtime.repo.get_workflow_session(thread_id)
                    if latest is not None:
                        runtime.sessions[thread_id] = latest
                        return latest
            else:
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
                    action="workflow_rejected",
                    resource_type="workflow",
                    resource_id=thread_id,
                    reason=payload.comment or "",
                    details={
                        "product_id": serialized["product_id"],
                        "order_id": None,
                        "supplier_name": final_rec.get("selected_supplier_name"),
                        "grand_total": final_cost.get("grand_total"),
                        "currency": final_cost.get("currency", "TRY"),
                        "comparison_snapshot": _extract_comparison_snapshot(serialized),
                    },
                )
            runtime.sessions[thread_id] = serialized
            return serialized

    @app.get("/api/tenants/{tenant_id}/history")
    def get_tenant_history(
        tenant_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> dict:
        """
        Şirkete ait karar geçmişini (audit_events) sade Türkçe etiketlerle döndürür.
        Yalnızca 'approver' ve 'admin' rolleri kendi şirketinin geçmişini görebilir.
        """
        runtime.get_tenant_or_404(tenant_id)
        try:
            ctx = runtime.resolve_context(authorization, requested_tenant_id=tenant_id)
            authorize_tenant_action(
                context=ctx,
                action="view",
                resource_tenant_id=tenant_id,
                resource_label="karar geçmişi",
            )
            if ctx.role not in ("approver", "admin"):
                raise PermissionError(
                    f"Rol yetki ihlali (RBAC): '{ctx.user_name}' (rol='{ctx.role}') "
                    "karar geçmişini görüntüleme yetkisine sahip değil!"
                )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        action_labels = {
            "workflow_started": "Talep oluşturuldu",
            "workflow_approved": "Onaylandı",
            "workflow_rejected": "Reddedildi",
            "supplier_changed": "Tedarikçi değiştirildi",
            "order_received": "Teslim alındı",
            "workflow_stale_cancelled": "Güncelliğini yitirdiği için kapatıldı",
            "workflow_failed": "Teklif alınamadı",
            "workflow_recovered_completed": "Sipariş kurtarıldı",
            "user_created": "Kullanıcı eklendi",
            "user_updated": "Kullanıcı güncellendi",
            "user_password_reset": "Şifre sıfırlandı",
            "password_changed": "Şifre değiştirildi",
        }
        admin_only_actions = {"user_created", "user_updated", "user_password_reset", "password_changed"}

        users_map = {
            u["user_id"]: u["display_name"]
            for u in runtime.repo.list_users(tenant_id, include_demo=True)
        }
        product_name_map = {
            p.product_id: p.name
            for p in runtime.repo.list_products(tenant_id)
        }
        session_product_map = {
            s["thread_id"]: s["product_id"]
            for s in runtime.repo.list_workflow_sessions(tenant_id)
        }
        order_product_map = {
            o.order_id: o.product_id
            for o in runtime.repo.list_purchase_orders(tenant_id)
        }

        raw_events = runtime.repo.list_audit_events(tenant_id, limit=200)
        events = []
        for ev in raw_events:
            action = ev["action"]
            if action in admin_only_actions and ctx.role != "admin":
                continue
            actor_uid = ev.get("actor_user_id")
            actor_name = users_map.get(actor_uid, "Sistem" if not actor_uid else "Bilinmeyen Kullanıcı")
            details = dict(ev.get("details") or {})
            res_id = ev.get("resource_id") or ""
            prod_id = details.get("product_id") or session_product_map.get(res_id) or order_product_map.get(res_id)
            prod_name = product_name_map.get(prod_id, "—") if prod_id else "—"

            # Kullanıcıya gösterilen yanıtta çıplak usr_ / thread_id değerleri yer almaz
            clean_details = {
                k: v for k, v in details.items()
                if k not in ("actor_user_id", "user_id", "initiated_by_user_id", "approved_by_user_id", "thread_id")
            }
            if prod_name != "—":
                clean_details["product_name"] = prod_name

            if ctx.role != "admin" and clean_details.get("comparison_snapshot"):
                clean_details["comparison_snapshot"] = _sanitize_comparison_snapshot_for_role(
                    clean_details["comparison_snapshot"], ctx.role
                )
            events.append(
                {
                    "id": ev["id"],
                    "action": action,
                    "action_label": action_labels.get(action, action),
                    "actor_name": actor_name,
                    "resource_type": ev["resource_type"],
                    "product_name": prod_name,
                    "reason": str(ev.get("reason") or ""),
                    "details": clean_details,
                    "created_at": ev["created_at"],
                }
            )
        return {"tenant_id": tenant_id, "events": events}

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
            for d in runtime.get_contract_dirs()
            for c in load_all_contract_chunks(d)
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
            **runtime.get_embedding_status(),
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
            for d in runtime.get_contract_dirs()
            for c in load_all_contract_chunks(d)
            if c.tenant_id == tenant_id and c.contract_id == contract_id
        ]
        if not chunks:
            raise HTTPException(
                status_code=404,
                detail=f"'{tenant_id}' şirketi için '{contract_id}' sözleşmesi bulunamadı.",
            )

        source_file = chunks[0].source_file
        raw_path: Optional[Path] = None
        for d in runtime.get_contract_dirs():
            candidate = (d / source_file).resolve()
            if candidate.parent == d.resolve() and candidate.is_file():
                raw_path = candidate
                break
        full_text = raw_path.read_text(encoding="utf-8") if raw_path is not None else "\n\n".join(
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
        supplier_names = runtime.repo.list_supplier_names(tenant_id)
        supplier_name = supplier_names.get(order.supplier_id, order.supplier_id)
        tenant_name = tenant_info["name"]

        esc_order_id = html.escape(order.order_id)
        esc_tenant_name = html.escape(tenant_name)
        esc_tenant_id = html.escape(order.tenant_id)
        esc_supplier_id = html.escape(order.supplier_id)
        esc_supplier_name = html.escape(supplier_name)
        esc_product_id = html.escape(order.product_id)
        esc_product_name = html.escape(product_name)
        esc_total_tr = html.escape(_format_money_tr(order.grand_total, order.currency))
        esc_delivery = html.escape(_format_date_tr(order.estimated_delivery_date))
        esc_created = html.escape(_format_istanbul_datetime_tr(order.created_at))
        status_tr = {"created": "Sipariş Oluşturuldu", "delivered": "Teslim Alındı", "cancelled": "İptal Edildi"}.get(
            order.status.lower(), order.status.upper()
        )
        esc_status = html.escape(status_tr)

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
      <h3>Alıcı Şirket</h3>
      <div><strong>{esc_tenant_name}</strong></div>
      <div>Kod: {esc_tenant_id}</div>
    </div>
    <div class="box">
      <h3>Tedarikçi Firma</h3>
      <div><strong>{esc_supplier_name}</strong></div>
      <div>Tedarikçi Kodu: {esc_supplier_id}</div>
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
        <td><strong>{esc_total_tr}</strong></td>
      </tr>
    </tbody>
  </table>
  <div class="total-box">GENEL TOPLAM: {esc_total_tr}</div>
  <p style="font-size:12px; color:#64748b;">
    Bu belge ProcureAI platformu tarafından yetkili onayı sonrası otomatik oluşturulmuştur.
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
