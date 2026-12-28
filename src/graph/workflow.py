# ==============================================================================
# ÇOKLU AJAN ORKESTRASYONU — HİBRİT STATE-GRAPH + HITL (workflow.py)
# Amacı: Tüm 5 uzman ajanı ve İnsan Onayı (Human-in-the-Loop) kapısını tek bir
# LangGraph iş akışında birleştirmek:
#   1) Inventory Agent (Tekil stok analizi)
#   2) Fan-Out / Fan-In: Supplier Research + Contract Agent (PARALEL!)
#   3) Procurement Agent (Sözleşme indirimi + Python KDV/Bütçe hesabı)
#   4) Koşullu Geçiş (Router):
#      - Uygun öneri varsa -> Onay Hazırlığı (prepare_approval) -> İnsan Onayı (human_approval)
#      - Uygun teklif yoksa ve hak varsa -> Kriter esnetip geri dön (prepare_retry)
#      - Deneme hakkı bittiyse -> SONSUZ DÖNGÜ KORUMASI (escalate_failure)
#   5) Human-in-the-Loop (HITL):
#      - MemorySaver checkpointer + thread_id ile süreç duraklatılır (interrupt).
#      - Cross-Tenant güvenlik kontrolünden geçen yetkili Command(resume=...) ile devam ettirir.
#      - Onay ("approved") -> Logistics Agent resmi siparişi oluşturur!
#      - Red ("rejected") -> reject_order düğümü siparişi iptal eder (DB'ye yazılmaz).
#
# Kısa Python Rehberi:
# - Literal["a", "b"]: Fonksiyonun yalnızca bu sabit metinlerden birini döndürebileceğini belirtir.
# - tuple[str, ProcurementState]: Birden fazla değeri sıralı paketleyen değiştirilemez liste (demet).
# - raise HataTuru("mesaj"): Kural ihlali veya güvenlik hatası oluştuğunda işlemi durdurur.
#   * PermissionError: Yetkisiz erişim (ör. başka şirketin sürecini onaylama girişimi) hatasıdır.
#   * ValueError: Geçersiz parametre veya uygun olmayan durum değeri hatasıdır.
# ==============================================================================

import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from src.agents import (
    run_contract_agent,
    run_inventory_agent,
    run_logistics_agent,
    run_procurement_agent,
    run_supplier_agent,
)
from src.config.settings import get_settings
from src.db.repository import ProcurementRepository, SQLiteRepository
from src.db.seed import seed_database
from src.observability.tracer import WorkflowTracer
from src.rag.embeddings import LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts
from src.rag.store import ContractSearchStore
from src.schemas import ApprovalDecision, ProcurementState, PurchaseRecommendation, create_initial_state
from src.security.tenant_context import (
    TenantContext,
    authorize_approval,
    authorize_tenant_action,
)
from src.tools import find_critical_stock_triggers


def make_thread_id(
    tenant_id: str,
    product_id: str,
    run_id: Optional[str] = None,
) -> str:
    """
    Her satın alma oturumu için benzersiz bir checkpoint kimliği (thread_id) üretir.
    Örnek çıktı: 'tenant_alpha:PRD-001:a1b2c3d4'
    """
    # uuid.uuid4().hex[:8]: Rastgele 8 karakterlik benzersiz kısa kimlik üretir
    suffix = run_id or uuid.uuid4().hex[:8]
    return f"{tenant_id}:{product_id}:{suffix}"


def route_after_inventory(
    state: ProcurementState,
) -> Literal["start_parallel_research", "no_order_needed", "escalate_failure"]:
    """
    ROUTER 1 (Düz Python kuralı):
    Inventory Agent ürünü bulamadıysa paralel ajanları hiç çalıştırmadan
    doğrudan hata/eskalasyon düğümüne yönlendirir.
    Açık siparişler hedef stoğu zaten karşılıyorsa 'no_order_needed' ile sonlandırır.
    """
    analysis = state.get("inventory_analysis")
    if analysis is None:
        return "escalate_failure"
    if analysis.recommended_quantity <= 0:
        return "no_order_needed"
    return "start_parallel_research"


def route_after_procurement(
    state: ProcurementState,
) -> Literal["prepare_approval", "prepare_retry", "escalate_failure"]:
    """
    ROUTER 2 (Düz Python kuralı + Sonsuz Döngü Koruması):
    1) Satın alma önerisi hazırsa -> 'prepare_approval' (Onay kapısı)
    2) Öneri yoksa ve retry_count < max_retries ise -> 'prepare_retry' (Geri döngü)
    3) Deneme hakkı dolduysa -> 'escalate_failure' (Güvenli duruş / sigorta)
    """
    if state.get("recommendation") is not None:
        return "prepare_approval"

    retry_count = state.get("retry_count", 0)
    max_retries = state.get("max_retries", 2)
    if retry_count < max_retries:
        return "prepare_retry"
    return "escalate_failure"


def route_after_approval(
    state: ProcurementState,
) -> Literal["logistics", "reject_order"]:
    """
    ROUTER 3 (Human-in-the-Loop Sonrası Karar Yönlendirici):
    Yetkili 'approved' verdiyse Logistics Agent'a, aksi halde red düğümüne yönlendirir.
    """
    approval = state.get("approval")
    if approval is not None and approval.status == "approved":
        return "logistics"
    return "reject_order"


def build_procurement_graph(
    repo: ProcurementRepository,
    store: ContractSearchStore,
    llm: Optional[BaseChatModel] = None,
    initial_max_lead_time_days: int = 10,
    retry_lead_time_step_days: int = 10,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    tracer: Optional[WorkflowTracer] = None,
):
    """
    Hibrit State-Graph iş akışını HITL Checkpointer ve opsiyonel WorkflowTracer ile kurar.
    checkpointer verilmezse varsayılan olarak bellek içi MemorySaver() kullanılır.
    tracer verilirse her düğümün çalışma süresi (ms) ve durumu otomatik kaydedilir.
    """
    # MemorySaver(): Duraklatılan (interrupt) süreçlerin State'ini thread_id ile saklayan sınıf
    active_checkpointer = checkpointer if checkpointer is not None else MemorySaver()

    # --- Düğüm (Node) Fonksiyonları ---
    def inventory_node(state: ProcurementState) -> dict:
        return run_inventory_agent(state=state, repo=repo, llm=llm)

    def start_parallel_research_node(state: ProcurementState) -> dict:
        tur = state.get("retry_count", 0) + 1
        return {
            "current_step": "parallel_research",
            "audit_log": [f"Orkestrasyon: Paralel araştırma başlatıldı (Tur {tur})."],
        }

    def supplier_research_node(state: ProcurementState) -> dict:
        return run_supplier_agent(
            state=state,
            repo=repo,
            initial_max_lead_time_days=initial_max_lead_time_days,
            retry_lead_time_step_days=retry_lead_time_step_days,
        )

    def contract_rag_node(state: ProcurementState) -> dict:
        return run_contract_agent(state=state, store=store, llm=llm, repo=repo)

    def procurement_node(state: ProcurementState) -> dict:
        return run_procurement_agent(
            state=state,
            repo=repo,
            llm=llm,
            store=store,
            initial_max_lead_time_days=initial_max_lead_time_days,
            retry_lead_time_step_days=retry_lead_time_step_days,
        )

    def prepare_retry_node(state: ProcurementState) -> dict:
        next_retry = state.get("retry_count", 0) + 1
        return {
            "retry_count": next_retry,
            "supplier_quotes": [],
            "current_step": "retrying_search",
            "audit_log": [
                f"Orkestrasyon: Uygun öneri çıkmadı; kriter esnetilerek geri dönülüyor (retry={next_retry})."
            ],
        }

    def prepare_approval_node(state: ProcurementState) -> dict:
        # Graf interrupt() ile dondurulmadan önce State'i "awaiting_approval" olarak işaretler.
        return {
            "status": "awaiting_approval",
            "current_step": "awaiting_approval",
            "approval": ApprovalDecision(status="pending"),
            "audit_log": ["Orkestrasyon: Öneri hazır, yetkili onayı bekleniyor (awaiting_approval)."],
        }

    def human_approval_node(state: ProcurementState) -> dict:
        """
        HUMAN-IN-THE-LOOP (HITL) DURAKLATMA DÜĞÜMÜ:
        Önemli Kural: interrupt() çağrısından ÖNCE asla veritabanı yazımı yapılmaz;
        çünkü süreç devam ettirildiğinde (resume) LangGraph bu düğümü baştan çalıştırır.
        """
        rec = state.get("recommendation")
        # Yetkili onay ekranında gösterilecek okunabilir özet yükü (payload)
        approval_payload = {
            "tenant_id": state["tenant_id"],
            "product_id": state["product_id"],
            "selected_supplier_id": rec.selected_supplier_id if rec else None,
            "selected_supplier_name": rec.selected_supplier_name if rec else None,
            "quantity": rec.quantity if rec else None,
            "grand_total": rec.cost_breakdown.grand_total if rec else None,
            "currency": rec.cost_breakdown.currency if rec else "TRY",
            "expected_delivery_days": rec.expected_delivery_days if rec else None,
            "applied_contract_citations": rec.applied_contract_citations if rec else [],
            "justification": rec.justification if rec else "",
            "risk_notes": rec.risk_notes if rec else [],
            "prompt": "Satın alma önerisini onaylıyor musunuz? ('approved' / 'rejected')",
        }

        # interrupt(): Çalışmayı tam burada dondurur ve kontrolü insan/arayüz tarafına verir.
        # Kullanıcı Command(resume=...) gönderdiğinde bu satır insan kararını döndürerek devam eder.
        human_response = interrupt(approval_payload)

        approved_recommendation = None
        override_reason = None
        approved_supplier_id = None
        approved_grand_total = None
        if isinstance(human_response, ApprovalDecision):
            decision = human_response.status
            approver_name = (human_response.approver_name or "Yetkili").strip()
            approver_user_id = human_response.approver_user_id
            comment = human_response.comment
            override_reason = human_response.override_reason
            approved_supplier_id = human_response.approved_supplier_id
            approved_grand_total = human_response.approved_grand_total
            decided_at = human_response.decided_at or datetime.now(timezone.utc).isoformat()
        elif isinstance(human_response, dict):
            raw_decision = human_response.get("decision") or human_response.get("status")
            if raw_decision not in ("approved", "rejected"):
                raise ValueError(
                    f"Geçersiz yetkili kararı: '{raw_decision}'. "
                    "Yalnızca 'approved' veya 'rejected' kabul edilir."
                )
            decision = raw_decision
            approver_name = str(human_response.get("approver_name") or "Yetkili").strip()
            approver_user_id = human_response.get("approver_user_id")
            comment = human_response.get("comment")
            override_reason = human_response.get("override_reason")
            approved_supplier_id = human_response.get("approved_supplier_id")
            approved_grand_total = human_response.get("approved_grand_total")
            raw_rec = human_response.get("approved_recommendation")
            if isinstance(raw_rec, PurchaseRecommendation):
                approved_recommendation = raw_rec
            elif isinstance(raw_rec, dict):
                approved_recommendation = PurchaseRecommendation(**raw_rec)
            decided_at = human_response.get("decided_at") or datetime.now(timezone.utc).isoformat()
        else:
            raise ValueError("Yetkili yanıtı geçerli bir sözlük (dict) veya ApprovalDecision olmalıdır.")

        approval_obj = ApprovalDecision(
            status=decision,
            approver_name=approver_name,
            approver_user_id=approver_user_id,
            comment=comment,
            override_reason=override_reason,
            approved_supplier_id=approved_supplier_id,
            approved_grand_total=approved_grand_total,
            decided_at=decided_at,
        )
        decision_label = "ONAYLANDI" if decision == "approved" else "REDDEDİLDİ"
        comment_note = f" Not: {comment}" if comment else ""

        update_payload = {
            "approval": approval_obj,
            "current_step": f"human_{decision}",
            "audit_log": [
                f"İnsan Onayı ({decision_label}): Yetkili='{approver_name}'.{comment_note}"
            ],
        }
        # Onaylanan recommendation atomik olarak state'e yazılır; başarısız çağrılar checkpoint'i kirletmez
        if decision == "approved" and approved_recommendation is not None:
            update_payload["recommendation"] = approved_recommendation
        return update_payload

    def logistics_node(state: ProcurementState) -> dict:
        return run_logistics_agent(state=state, repo=repo, llm=llm)

    def reject_order_node(state: ProcurementState) -> dict:
        return {
            "status": "rejected",
            "current_step": "rejected",
            "logistics_order": None,
            "audit_log": [
                "Orkestrasyon: Yetkili reddi nedeniyle sipariş iptal edildi; veritabanına kayıt oluşturulmadı."
            ],
        }

    def escalate_failure_node(state: ProcurementState) -> dict:
        reason = (
            "Maksimum deneme sınırına ulaşıldığı için süreç güvenli şekilde durduruldu; "
            "insan müdahalesi gerekiyor."
            if state.get("inventory_analysis") is not None
            else "Ürün envanterde bulunamadığı için süreç durduruldu."
        )
        return {
            "status": "failed",
            "current_step": "failed",
            "errors": [f"Eskalasyon: {reason}"],
            "audit_log": [f"Orkestrasyon Durduruldu: {reason}"],
        }

    def no_order_needed_node(state: ProcurementState) -> dict:
        return {
            "status": "completed",
            "current_step": "no_order_needed",
            "recommendation": None,
            "audit_log": [
                "Orkestrasyon: Açık siparişler hedef stoğu zaten karşıladığı için yeni sipariş oluşturulmadı."
            ],
        }

    # --- Graf Kurulumu ---
    builder = StateGraph(ProcurementState)

    # Yardımcı fonksiyon: tracer aktifse düğümü kronometre sarmalayıcısı (wrap_node) ile ekler
    def _register(name: str, fn) -> None:
        node_fn = tracer.wrap_node(name, fn) if tracer is not None else fn
        builder.add_node(name, node_fn)

    _register("inventory", inventory_node)
    _register("start_parallel_research", start_parallel_research_node)
    _register("supplier_research", supplier_research_node)
    _register("contract_rag", contract_rag_node)
    _register("procurement", procurement_node)
    _register("prepare_retry", prepare_retry_node)
    _register("prepare_approval", prepare_approval_node)
    _register("human_approval", human_approval_node)
    _register("logistics", logistics_node)
    _register("reject_order", reject_order_node)
    _register("no_order_needed", no_order_needed_node)
    _register("escalate_failure", escalate_failure_node)

    # 1) Giriş: Envanter Analizi
    builder.add_edge(START, "inventory")
    builder.add_conditional_edges(
        "inventory",
        route_after_inventory,
        {
            "start_parallel_research": "start_parallel_research",
            "no_order_needed": "no_order_needed",
            "escalate_failure": "escalate_failure",
        },
    )

    # 2) Fan-Out / Fan-In: Tedarikçi + Sözleşme RAG paralel çalışır, Procurement'ta birleşir
    builder.add_edge("start_parallel_research", "supplier_research")
    builder.add_edge("start_parallel_research", "contract_rag")
    builder.add_edge(["supplier_research", "contract_rag"], "procurement")

    # 3) Koşullu Geçiş & Geri Döngü (Cycle)
    builder.add_conditional_edges(
        "procurement",
        route_after_procurement,
        {
            "prepare_approval": "prepare_approval",
            "prepare_retry": "prepare_retry",
            "escalate_failure": "escalate_failure",
        },
    )
    builder.add_edge("prepare_retry", "start_parallel_research")

    # 4) Human-in-the-Loop Onay Kapısı -> Logistics veya Red
    builder.add_edge("prepare_approval", "human_approval")
    builder.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {
            "logistics": "logistics",
            "reject_order": "reject_order",
        },
    )

    # 5) Çıkış noktaları
    builder.add_edge("logistics", END)
    builder.add_edge("reject_order", END)
    builder.add_edge("no_order_needed", END)
    builder.add_edge("escalate_failure", END)

    return builder.compile(checkpointer=active_checkpointer)


def start_procurement_workflow(
    graph,
    tenant_id: str,
    product_id: str,
    thread_id: Optional[str] = None,
    trigger_reason: str = "critical_stock",
    max_retries: int = 2,
    context: Optional[TenantContext] = None,
    trace_id: Optional[str] = None,
    initiated_by_user_id: Optional[str] = None,
) -> tuple[str, ProcurementState]:
    """
    Belirli bir şirket ve ürün için yeni bir thread_id ile iş akışını başlatır.
    context verilirse önce şirket + RBAC ('start_workflow') yetki kontrolü yapar.
    Süreç onay kapısına ulaşırsa interrupt() nedeniyle duraklar ve (thread_id, state) döndürür.
    """
    if context is not None:
        # viewer rolü veya başka şirket adına süreç başlatma girişimi burada PermissionError ile durdurulur
        authorize_tenant_action(
            context=context,
            action="start_workflow",
            resource_tenant_id=tenant_id,
            resource_label="satın alma iş akışı",
        )

    resolved_thread_id = thread_id or make_thread_id(tenant_id=tenant_id, product_id=product_id)
    resolved_trace_id = trace_id or f"trace-{resolved_thread_id}"
    initial_state = create_initial_state(
        tenant_id=tenant_id,
        product_id=product_id,
        trigger_reason=trigger_reason,
        max_retries=max_retries,
        thread_id=resolved_thread_id,
        initiated_by_user_id=initiated_by_user_id,
    )
    # config: LangGraph Checkpointer'a thread_id'yi, WorkflowTracer'a trace_id'yi iletir
    config = {"configurable": {"thread_id": resolved_thread_id, "trace_id": resolved_trace_id}}
    result = graph.invoke(initial_state, config=config)
    return resolved_thread_id, result


def resume_procurement_approval(
    graph,
    thread_id: str,
    tenant_id: str,
    decision: Literal["approved", "rejected"],
    approver_name: str,
    comment: Optional[str] = None,
    context: Optional[TenantContext] = None,
    trace_id: Optional[str] = None,
    approver_user_id: Optional[str] = None,
    approved_recommendation: Optional[PurchaseRecommendation] = None,
    approved_supplier_id: Optional[str] = None,
    approved_grand_total: Optional[float] = None,
    override_reason: Optional[str] = None,
    allow_logistics_retry: bool = False,
) -> ProcurementState:
    """
    Duraklatılmış bir satın alma oturumunu (thread_id) Cross-Tenant ve opsiyonel
    RBAC (TenantContext) güvenlik kontrollerinden geçirerek Command(resume=...) ile devam ettirir.
    """
    resolved_trace_id = trace_id or f"trace-{thread_id}"
    config = {"configurable": {"thread_id": thread_id, "trace_id": resolved_trace_id}}
    snapshot = graph.get_state(config)

    # 1. KONTROL: İstenen thread_id gerçekten Checkpointer içinde kayıtlı mı?
    if not snapshot.values:
        raise ValueError(f"'{thread_id}' kimlikli bir iş akışı bulunamadı.")

    # 2. KONTROL (CROSS-TENANT & RBAC ONAY GÜVENLİĞİ):
    # Alpha şirketinin sürecini Beta şirketinin yetkilisi veya 'viewer'/'operator' rolü onaylayamaz!
    saved_tenant_id = snapshot.values.get("tenant_id")
    if context is not None:
        authorize_approval(context=context, resource_tenant_id=saved_tenant_id)
        if context.tenant_id != tenant_id:
            raise PermissionError(
                f"Cross-Tenant parametre uyuşmazlığı: context='{context.tenant_id}', "
                f"istenen tenant_id='{tenant_id}'."
            )
    elif saved_tenant_id != tenant_id:
        raise PermissionError(
            f"Cross-Tenant yetki ihlali: '{thread_id}' süreci '{saved_tenant_id}' "
            f"şirketine ait; '{tenant_id}' yetkilisi onay/red veremez!"
        )

    # 3. KONTROL: Süreç gerçekten 'human_approval' duraklatma noktasında mı?
    # İstisna: Oturum DB'de hâlâ 'awaiting_approval' ve PO yoksa (allow_logistics_retry=True),
    # snapshot.next hangi değerde olursa olsun ('logistics', (), vb.) henüz sipariş yazılmadığı
    # için yeni karar human_approval çıktısı olarak üzerine yazılır ve yeniden yürütülür.
    next_nodes = snapshot.next or ()
    in_human_approval = "human_approval" in next_nodes
    can_reapply_decision = (
        allow_logistics_retry
        and not in_human_approval
        and snapshot.values.get("logistics_order") is None
    )
    if not in_human_approval and not can_reapply_decision:
        raise ValueError(
            f"'{thread_id}' süreci şu anda yetkili onayı beklemiyor "
            f"(mevcut durum: {snapshot.values.get('status')})."
        )

    # 4. KONTROL: Karar ve yetkili adı geçerliliği
    if decision not in ("approved", "rejected"):
        raise ValueError(
            f"Geçersiz karar: '{decision}'. Yalnızca 'approved' veya 'rejected' olabilir."
        )
    if not approver_name or not approver_name.strip():
        raise ValueError("Yetkili adı (approver_name) boş olamaz.")

    if can_reapply_decision:
        approval_obj = ApprovalDecision(
            status=decision,
            approver_name=approver_name.strip(),
            approver_user_id=approver_user_id,
            comment=comment,
            override_reason=override_reason,
            approved_supplier_id=approved_supplier_id,
            approved_grand_total=approved_grand_total,
            decided_at=datetime.now(timezone.utc).isoformat(),
        )
        decision_label = "ONAYLANDI" if decision == "approved" else "REDDEDİLDİ"
        comment_note = f" Not: {comment}" if comment else ""
        state_update: dict = {
            "approval": approval_obj,
            "current_step": f"human_{decision}",
            "audit_log": [
                f"İnsan Onayı ({decision_label}): Yetkili='{approver_name.strip()}'.{comment_note}"
            ],
        }
        if decision == "approved" and approved_recommendation is not None:
            state_update["recommendation"] = (
                approved_recommendation
                if isinstance(approved_recommendation, PurchaseRecommendation)
                else PurchaseRecommendation(**approved_recommendation)
            )
        # as_node="human_approval": onay -> logistics (yeni kararla), red -> reject_order (sipariş yok)
        graph.update_state(config, state_update, as_node="human_approval")
        return graph.invoke(None, config=config)

    # Command(resume=...): interrupt() ile durdurulan grafı verilen yetkili kararıyla uyandırır
    resume_payload: dict = {
        "decision": decision,
        "approver_name": approver_name.strip(),
        "approver_user_id": approver_user_id,
        "comment": comment,
    }
    if override_reason is not None:
        resume_payload["override_reason"] = override_reason
    if approved_supplier_id is not None:
        resume_payload["approved_supplier_id"] = approved_supplier_id
    if approved_grand_total is not None:
        resume_payload["approved_grand_total"] = approved_grand_total
    if approved_recommendation is not None:
        resume_payload["approved_recommendation"] = (
            approved_recommendation.model_dump()
            if isinstance(approved_recommendation, PurchaseRecommendation)
            else approved_recommendation
        )
    return graph.invoke(
        Command(resume=resume_payload),
        config=config,
    )


def run_procurement_for_product(
    tenant_id: str,
    product_id: str,
    repo: ProcurementRepository,
    store: ContractSearchStore,
    llm: Optional[BaseChatModel] = None,
    max_retries: int = 2,
    initial_max_lead_time_days: int = 10,
    retry_lead_time_step_days: int = 10,
    thread_id: Optional[str] = None,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    tracer: Optional[WorkflowTracer] = None,
    context: Optional[TenantContext] = None,
) -> ProcurementState:
    """
    Belirli bir şirket ve ürün için iş akışını başlatır.
    Onay kapısına ulaşırsa HITL interrupt() noktasında 'awaiting_approval' olarak duraklar.
    """
    graph = build_procurement_graph(
        repo=repo,
        store=store,
        llm=llm,
        initial_max_lead_time_days=initial_max_lead_time_days,
        retry_lead_time_step_days=retry_lead_time_step_days,
        checkpointer=checkpointer,
        tracer=tracer,
    )
    _, result = start_procurement_workflow(
        graph=graph,
        tenant_id=tenant_id,
        product_id=product_id,
        thread_id=thread_id,
        max_retries=max_retries,
        context=context,
    )
    return result


if __name__ == "__main__":
    settings = get_settings()
    repo = SQLiteRepository(db_path=settings.database_path)
    seed_database(repo)

    store, _ = ingest_contracts(
        contracts_dir=settings.contracts_dir,
        persist_directory=settings.chroma_persist_dir,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )

    # HITL ve thread takibi için tek bir derlenmiş graf (tek ortak MemorySaver) kuruyoruz
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    critical_products = find_critical_stock_triggers(repo=repo, tenant_id="tenant_alpha")
    for product in critical_products:
        thread_id, paused_state = start_procurement_workflow(
            graph=graph,
            tenant_id="tenant_alpha",
            product_id=product.product_id,
            max_retries=settings.max_procurement_retries,
        )
        rec = paused_state["recommendation"]
        print("=" * 72)
        print(
            f"ADIM 1 — DURAKLATMA (HITL) | Şirket: {paused_state['tenant_id']} | "
            f"Ürün: {product.product_id} | thread_id: {thread_id}"
        )
        print(f"Durum: {paused_state['status']} | Tekrar Sayısı: {paused_state['retry_count']}")
        if rec is not None:
            print(f"Seçilen Tedarikçi : {rec.selected_supplier_name} ({rec.selected_supplier_id})")
            print(f"Miktar            : {rec.quantity} adet (Tahmini Teslim: {rec.expected_delivery_days} gün)")
            print(
                f"Maliyet Dökümü    : Ara Toplam={rec.cost_breakdown.subtotal} | "
                f"İndirim=%{rec.cost_breakdown.discount_rate} (-{rec.cost_breakdown.discount_amount}) | "
                f"Net={rec.cost_breakdown.net_total} | KDV=%{rec.cost_breakdown.tax_rate} ({rec.cost_breakdown.tax_amount}) | "
                f"GENEL TOPLAM={rec.cost_breakdown.grand_total} {rec.cost_breakdown.currency}"
            )
            print(f"Kaynaklar (RAG)   : {rec.applied_contract_citations}")
            print(f"Gerekçe           : {rec.justification}")
            if rec.risk_notes:
                print(f"Risk Notları      : {rec.risk_notes}")

        # Demo akışı: Yetkili öneriyi onaylayıp kaldığı thread_id üzerinden devam ettiriyor
        if "__interrupt__" in paused_state:
            interrupt_info = paused_state["__interrupt__"][0].value
            print(f"Yetkiliye Sorulan : {interrupt_info.get('prompt')}")

            final_state = resume_procurement_approval(
                graph=graph,
                thread_id=thread_id,
                tenant_id="tenant_alpha",
                decision="approved",
                approver_name="Ahmet Yılmaz (Satın Alma Müdürü)",
                comment="Sözleşme indirimi ve bütçe uygun, sipariş verilebilir.",
            )
            order = final_state.get("logistics_order")
            print("-" * 72)
            print(f"ADIM 2 — YETKİLİ ONAYI SONRASI | Durum: {final_state['status']}")
            if order is not None:
                print(
                    f"Oluşturulan Sipariş: {order.order_id} | Tedarikçi: {order.supplier_id} | "
                    f"Miktar: {order.quantity} | Tutar: {order.grand_total} {order.currency} | "
                    f"Tahmini Teslim: {order.estimated_delivery_date}"
                )
            print("Denetim Kaydı (Audit Log):")
            for entry in final_state["audit_log"]:
                print(f"  * {entry}")
