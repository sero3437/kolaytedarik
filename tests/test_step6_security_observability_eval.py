# ==============================================================================
# ADIM 6 DOĞRULAMA TESTLERİ — GÜVENLİK (RBAC), İZLENEBİLİRLİK (OBSERVABILITY)
# VE DEĞERLENDİRME (EVAL) (test_step6_security_observability_eval.py)
#
# Bu dosya 6 kapsamlı senaryo ile Adım 6 katmanlarını doğrular:
#   1. RBAC rol matrisi (viewer, operator, approver, admin) + Cross-Tenant engel
#   2. Workflow içinde viewer başlatma engeli, operator onay engeli ve approver onayı
#   3. WorkflowTracer: tüm düğüm span kayıtları (interrupt dahil) ve JSONL yazımı
#   4. WorkflowTracer: tenant_id bazlı iz izolasyonu
#   5. 4 katmanlı Multi-Tenant izolasyon matrisi (SQLite + RAG + HITL + Logistics)
#   6. Eval motoru: 8 altın senaryoda %100 başarı, %0 sızıntı, %0 halüsinasyon ve JSON rapor
#
# Kısa Python Rehberi:
# - tmp_path: pytest'in her test için otomatik oluşturup temizlediği geçici klasör (Path nesnesi).
# - json.loads(satir): JSON formatındaki metin satırını Python sözlüğüne (dict) çevirir.
# - with pytest.raises(PermissionError): Kodun yetkisiz erişim hatası fırlattığını doğrular.
# ==============================================================================

import json
from pathlib import Path

import pytest

from src.agents import run_logistics_agent
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.eval import format_eval_report, run_evaluation_suite
from src.graph import (
    build_procurement_graph,
    resume_procurement_approval,
    start_procurement_workflow,
)
from src.observability import WorkflowTracer
from src.rag import ChromaHybridContractStore, LocalDeterministicEmbeddingProvider, ingest_contracts
from src.schemas import (
    ApprovalDecision,
    CostBreakdown,
    PurchaseRecommendation,
    create_initial_state,
)
from src.security import (
    TenantContext,
    authorize_approval,
    authorize_tenant_action,
)


@pytest.fixture()
def env_setup() -> tuple[SQLiteRepository, ChromaHybridContractStore]:
    """Her test için temiz bellek içi SQLite + bellek içi ChromaDB hazırlar."""
    repo = SQLiteRepository(db_path=":memory:")
    seed_database(repo)
    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )
    return repo, store


# ------------------------------------------------------------------------------
# 1. RBAC ROL MATRİSİ VE ŞİRKETLER ARASI (CROSS-TENANT) YETKİ TESTİ
# ------------------------------------------------------------------------------
def test_rbac_enforces_roles_and_cross_tenant_boundaries() -> None:
    viewer = TenantContext(tenant_id="tenant_alpha", user_name="Ali İzleyici", role="viewer")
    operator = TenantContext(tenant_id="tenant_alpha", user_name="Ece Operatör", role="operator")
    approver = TenantContext(tenant_id="tenant_alpha", user_name="Ahmet Müdür", role="approver")
    admin = TenantContext(tenant_id="tenant_alpha", user_name="Selin Admin", role="admin")

    # Geçerli izinler hata fırlatmamalı
    authorize_tenant_action(viewer, "view", resource_tenant_id="tenant_alpha")
    authorize_tenant_action(operator, "start_workflow", resource_tenant_id="tenant_alpha")
    authorize_approval(approver, resource_tenant_id="tenant_alpha")
    authorize_tenant_action(admin, "manage_tenant", resource_tenant_id="tenant_alpha")

    # Yetersiz rol izinleri PermissionError fırlatmalı
    with pytest.raises(PermissionError, match="RBAC"):
        authorize_tenant_action(viewer, "start_workflow", resource_tenant_id="tenant_alpha")
    with pytest.raises(PermissionError, match="RBAC"):
        authorize_approval(viewer, resource_tenant_id="tenant_alpha")
    with pytest.raises(PermissionError, match="RBAC"):
        authorize_approval(operator, resource_tenant_id="tenant_alpha")
    with pytest.raises(PermissionError, match="RBAC"):
        authorize_tenant_action(approver, "manage_tenant", resource_tenant_id="tenant_alpha")

    # Admin bile başka şirketin verisine erişememeli!
    with pytest.raises(PermissionError, match="Cross-Tenant"):
        authorize_approval(admin, resource_tenant_id="tenant_beta")


# ------------------------------------------------------------------------------
# 2. WORKFLOW ÜZERİNDE RBAC ENGELİ: VIEWER / OPERATOR / APPROVER
# ------------------------------------------------------------------------------
def test_workflow_rbac_blocks_viewer_and_operator_but_allows_approver(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    viewer = TenantContext(tenant_id="tenant_alpha", user_name="Ali Stajyer", role="viewer")
    operator = TenantContext(tenant_id="tenant_alpha", user_name="Ece Operatör", role="operator")
    beta_approver = TenantContext(tenant_id="tenant_beta", user_name="Beta Müdür", role="approver")
    alpha_approver = TenantContext(tenant_id="tenant_alpha", user_name="Ahmet Müdür", role="approver")

    # viewer rolü süreç başlatamamalı
    with pytest.raises(PermissionError, match="RBAC"):
        start_procurement_workflow(
            graph=graph,
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            context=viewer,
        )

    # operator rolü süreç başlatabilmeli ama onaylayamamalı!
    thread_id, paused_state = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        context=operator,
    )
    assert paused_state["status"] == "awaiting_approval"

    with pytest.raises(PermissionError, match="RBAC"):
        resume_procurement_approval(
            graph=graph,
            thread_id=thread_id,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name=operator.user_name,
            context=operator,
        )

    # Farklı şirketin approver'ı onaylayamamalı
    with pytest.raises(PermissionError, match="Cross-Tenant"):
        resume_procurement_approval(
            graph=graph,
            thread_id=thread_id,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name=beta_approver.user_name,
            context=beta_approver,
        )

    # Hâlâ human_approval noktasında bekliyor ve DB boş olmalı
    assert repo.list_purchase_orders("tenant_alpha") == []
    assert graph.get_state({"configurable": {"thread_id": thread_id}}).next == ("human_approval",)

    # Doğru şirketin approver'ı onaylayınca sipariş oluşmalı
    final_state = resume_procurement_approval(
        graph=graph,
        thread_id=thread_id,
        tenant_id="tenant_alpha",
        decision="approved",
        approver_name=alpha_approver.user_name,
        context=alpha_approver,
    )
    assert final_state["status"] == "completed"
    assert final_state["logistics_order"] is not None
    assert final_state["logistics_order"].order_id.startswith("PO-")


# ------------------------------------------------------------------------------
# 3. WORKFLOW TRACER: TÜM DÜĞÜMLER + INTERRUPT/RESUME + JSONL ARŞİVİ
# ------------------------------------------------------------------------------
def test_workflow_tracer_records_all_spans_including_interrupt_and_resume(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
    tmp_path: Path,
) -> None:
    repo, store = env_setup
    trace_file = tmp_path / "traces.jsonl"
    tracer = WorkflowTracer(jsonl_path=str(trace_file))
    graph = build_procurement_graph(repo=repo, store=store, llm=None, tracer=tracer)

    thread_id, _ = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )
    resume_procurement_approval(
        graph=graph,
        thread_id=thread_id,
        tenant_id="tenant_alpha",
        decision="approved",
        approver_name="Ahmet Müdür",
    )

    spans = tracer.get_spans(thread_id=thread_id)
    node_names = [s.node_name for s in spans]

    # Beklenen tüm aşamalar aynı trace_id altında kaydedilmiş olmalı
    for expected in (
        "inventory",
        "supplier_research",
        "contract_rag",
        "procurement",
        "prepare_approval",
        "human_approval",
        "logistics",
    ):
        assert expected in node_names

    assert len({s.trace_id for s in spans}) == 1
    assert all(s.duration_ms >= 0.0 for s in spans)

    human_spans = [s for s in spans if s.node_name == "human_approval"]
    assert any(s.status == "interrupted" for s in human_spans)
    assert any(s.status == "ok" for s in human_spans)

    summary = tracer.get_trace_summary(thread_id=thread_id)
    assert summary.span_count == len(spans)
    assert summary.error_count == 0
    assert summary.interrupted_count >= 1
    assert summary.slowest_node is not None
    assert summary.total_duration_ms >= summary.slowest_duration_ms

    # JSONL dosyasına yazılan her satır geçerli JSON olmalı
    assert trace_file.exists()
    raw_lines = [line for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_lines) == len(spans)
    parsed = json.loads(raw_lines[0])
    assert parsed["tenant_id"] == "tenant_alpha"


# ------------------------------------------------------------------------------
# 4. WORKFLOW TRACER: ŞİRKET (TENANT_ID) BAZLI İZ İZOLASYONU
# ------------------------------------------------------------------------------
def test_workflow_tracer_isolates_traces_by_tenant(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    tracer = WorkflowTracer()
    graph = build_procurement_graph(repo=repo, store=store, llm=None, tracer=tracer)

    start_procurement_workflow(graph=graph, tenant_id="tenant_alpha", product_id="PRD-001")
    start_procurement_workflow(graph=graph, tenant_id="tenant_beta", product_id="PRD-001")

    alpha_spans = tracer.get_spans(tenant_id="tenant_alpha")
    beta_spans = tracer.get_spans(tenant_id="tenant_beta")

    assert len(alpha_spans) > 0 and len(beta_spans) > 0
    assert all(s.tenant_id == "tenant_alpha" for s in alpha_spans)
    assert all(s.tenant_id == "tenant_beta" for s in beta_spans)


# ------------------------------------------------------------------------------
# 5. 4 KATMANLI MULTI-TENANT İZOLASYON MATRİSİ
# ------------------------------------------------------------------------------
def test_four_layer_multi_tenant_isolation_matrix(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup

    # Katman 1 — SQLite Veritabanı: Aynı ürün kodu (PRD-001), tamamen farklı ürün/fiyat
    alpha_product = repo.get_product("tenant_alpha", "PRD-001")
    beta_product = repo.get_product("tenant_beta", "PRD-001")
    assert alpha_product is not None and beta_product is not None
    assert alpha_product.name != beta_product.name

    # Katman 2 — ChromaDB Hybrid RAG: Alpha aramasında Beta sözleşmesi asla görünmez
    alpha_hits = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="%35 özel indirim Medikal",
        active_only=True,
        top_k=5,
    )
    assert all(h.chunk.tenant_id == "tenant_alpha" for h in alpha_hits)

    # Katman 3 — HITL Checkpointer: Beta approver Alpha oturumunu onaylayamaz
    graph = build_procurement_graph(repo=repo, store=store, llm=None)
    alpha_thread, _ = start_procurement_workflow(graph=graph, tenant_id="tenant_alpha", product_id="PRD-001")
    with pytest.raises(PermissionError):
        resume_procurement_approval(
            graph=graph,
            thread_id=alpha_thread,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name="Beta Yetkilisi",
            context=TenantContext(tenant_id="tenant_beta", user_name="Beta Yetkilisi", role="approver"),
        )

    # Katman 4 — Logistics Agent: Öneri tenant_beta'ya aitken tenant_alpha State'iyle sipariş açılamaz
    bad_state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    bad_state["approval"] = ApprovalDecision(status="approved", approver_name="Test")
    bad_state["recommendation"] = PurchaseRecommendation(
        tenant_id="tenant_beta",
        product_id="PRD-001",
        selected_supplier_id="SUP-B1",
        selected_supplier_name="Gizli Medikal",
        quantity=10,
        cost_breakdown=CostBreakdown(
            unit_price=100.0,
            quantity=10,
            subtotal=1000.0,
            discount_rate=0.0,
            discount_amount=0.0,
            net_total=1000.0,
            tax_rate=20.0,
            tax_amount=200.0,
            grand_total=1200.0,
        ),
        expected_delivery_days=3,
        justification="Çapraz şirket testi.",
    )
    blocked = run_logistics_agent(state=bad_state, repo=repo, llm=None)
    assert blocked["status"] == "failed"
    assert blocked["current_step"] == "logistics_blocked"
    assert blocked["logistics_order"] is None
    assert repo.list_purchase_orders("tenant_alpha") == []
    assert repo.list_purchase_orders("tenant_beta") == []


# ------------------------------------------------------------------------------
# 6. DEĞERLENDİRME (EVAL) PAKETİ: %100 BAŞARI VE JSON RAPOR ÇIKTISI
# ------------------------------------------------------------------------------
def test_evaluation_suite_achieves_100_percent_and_writes_report(tmp_path: Path) -> None:
    report_path = tmp_path / "eval_report.json"
    report = run_evaluation_suite(json_report_path=str(report_path))

    assert report.total_cases == 8
    assert report.passed_cases == 8
    assert report.overall_pass_rate == 100.0
    assert report.rag_precision_score == 100.0
    assert report.expired_contract_leak_rate == 0.0
    assert report.citation_hallucination_rate == 0.0
    assert report.financial_math_accuracy == 100.0
    assert report.multi_tenant_isolation_score == 100.0
    assert report.workflow_success_rate == 100.0
    assert report.avg_workflow_duration_ms >= 0.0

    # JSON rapor dosyası oluşmuş ve okunabilir olmalı
    assert report_path.exists()
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["overall_pass_rate"] == 100.0

    # Okunabilir Türkçe özet tablosu tüm kritik başlıkları içermeli
    formatted = format_eval_report(report)
    assert "DEĞERLENDİRME (EVAL) KARNESİ" in formatted
    assert "EVAL-SEC-01" in formatted
    assert "PASS" in formatted
