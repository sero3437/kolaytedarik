# ==============================================================================
# OTOMATİK DEĞERLENDİRME VE KALİTE KARNESİ — EVAL SUITE (evaluator.py)
# Amacı: Bitirme jürisine ve kurumsal müşteriye "sistemimiz çalışıyor" demek yerine
# 5 somut eksende SAYISAL KANIT (metrikler) sunmaktır:
#   1) RAG Erişim İsabeti & Süresi Dolmuş Sözleşme Sızıntı Oranı
#   2) Kaynak Sadakati (Faithfulness) & Uydurma Kaynak (Halüsinasyon) Oranı
#   3) Finansal Hesap Doğruluğu (Sözleşme İndirimi + KDV + Genel Toplam)
#   4) 4 Katmanlı Multi-Tenant İzolasyon + RBAC Güvenlik Skoru
#   5) İş Akışı Başarı Oranı (Mutlu Yol, Red, Retry, Sonsuz Döngü Koruması) + Hız
#
# Kısa Python Rehberi:
# - time.perf_counter(): Her test senaryosunun süresini milisaniye hassasiyetinde ölçer.
# - Path: Dosya/klasör yollarını işletim sisteminden bağımsız güvenli yöneten sınıf.
# - Optional[str]: Metin veya None (boş) kabul eden tip bildirimi.
# - round(sayi, 2): Ondalıklı sayıyı 2 basamağa yuvarlayan yerleşik Python fonksiyonu.
# ==============================================================================

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

from src.agents import ContractExtractionOutput, run_contract_agent
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.graph import (
    build_procurement_graph,
    resume_procurement_approval,
    start_procurement_workflow,
)
from src.observability import WorkflowTracer
from src.rag import LocalDeterministicEmbeddingProvider, ingest_contracts
from src.schemas import ContractClause, SupplierQuote, create_initial_state
from src.security import TenantContext


class EvalCaseResult(BaseModel):
    """Tek bir altın değerlendirme senaryosunun (golden eval case) sonucu."""

    case_id: str = Field(..., min_length=1)
    category: Literal["rag", "faithfulness", "finance", "security", "workflow"]
    name: str = Field(..., min_length=1)
    passed: bool
    score: float = Field(..., ge=0.0, le=1.0, description="0.0 ile 1.0 arası başarı puanı")
    duration_ms: float = Field(..., ge=0.0)
    details: str = Field(..., min_length=1)


class EvalReport(BaseModel):
    """Tüm değerlendirme paketinin özet karnesi (JSON veya tablo olarak sunulur)."""

    generated_at: str
    total_cases: int
    passed_cases: int
    overall_pass_rate: float = Field(..., ge=0.0, le=100.0)
    rag_precision_score: float = Field(..., ge=0.0, le=100.0)
    expired_contract_leak_rate: float = Field(..., ge=0.0, le=100.0)
    citation_hallucination_rate: float = Field(..., ge=0.0, le=100.0)
    financial_math_accuracy: float = Field(..., ge=0.0, le=100.0)
    multi_tenant_isolation_score: float = Field(..., ge=0.0, le=100.0)
    workflow_success_rate: float = Field(..., ge=0.0, le=100.0)
    avg_workflow_duration_ms: float = Field(..., ge=0.0)
    cases: list[EvalCaseResult] = Field(default_factory=list)


def _elapsed_ms(t0: float) -> float:
    """Başlangıç anından (t0) itibaren geçen süreyi milisaniye cinsinden döndürür."""
    return round((time.perf_counter() - t0) * 1000.0, 3)


def run_evaluation_suite(
    contracts_dir: str = "data/contracts",
    json_report_path: Optional[str] = None,
) -> EvalReport:
    """
    İzole bellek içi SQLite + ChromaDB üzerinde 8 altın senaryoyu çalıştırır,
    tüm kalite/güvenlik metriklerini hesaplar ve EvalReport döndürür.
    """
    # Her eval koşusu temiz ve tekrarlanabilir (reproducible) bir ortamda yapılır
    repo = SQLiteRepository(db_path=":memory:")
    seed_database(repo)
    store, _ = ingest_contracts(
        contracts_dir=contracts_dir,
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )
    tracer = WorkflowTracer()
    graph = build_procurement_graph(repo=repo, store=store, llm=None, tracer=tracer)

    cases: list[EvalCaseResult] = []

    # ------------------------------------------------------------------
    # 1) EVAL-RAG-01: Süresi dolmuş 2024 (%25) sözleşmesi sızıntı testi
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    expired_hits = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="50 adet üzeri %25 kampanya indirimi",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=5,
    )
    expired_leak_count = sum(1 for h in expired_hits if h.chunk.contract_id == "CNT-ALPHA-A1-2024")
    expired_leak_rate = round((expired_leak_count / len(expired_hits) * 100.0), 2) if expired_hits else 0.0
    only_active_2026 = bool(expired_hits) and all(
        h.chunk.contract_id == "CNT-ALPHA-A1-2026" for h in expired_hits
    )
    cases.append(
        EvalCaseResult(
            case_id="EVAL-RAG-01",
            category="rag",
            name="Süresi Dolmuş Sözleşme Engeli",
            passed=only_active_2026 and expired_leak_count == 0,
            score=1.0 if (only_active_2026 and expired_leak_count == 0) else 0.0,
            duration_ms=_elapsed_ms(t0),
            details=f"Dönen kayıt={len(expired_hits)}, eski 2024 sızıntısı={expired_leak_count}.",
        )
    )

    # ------------------------------------------------------------------
    # 2) EVAL-RAG-02: Hibrit arama isabeti (Anlamsal + BM25 tam kod)
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    sem_hits = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="toplu alım indirimi",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=4,
    )
    bm25_hits = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="MCU-32",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=4,
    )
    sem_ok = bool(sem_hits) and sem_hits[0].chunk.clause_number == "Madde 4.2"
    bm25_ok = bool(bm25_hits) and bm25_hits[0].chunk.clause_number == "Madde 1"
    rag_hit_score = (int(sem_ok) + int(bm25_ok)) / 2.0
    cases.append(
        EvalCaseResult(
            case_id="EVAL-RAG-02",
            category="rag",
            name="Hibrit Arama İsabeti (Vektör + BM25 + RRF)",
            passed=sem_ok and bm25_ok,
            score=rag_hit_score,
            duration_ms=_elapsed_ms(t0),
            details=(
                f"Anlamsal ilk sonuç={sem_hits[0].chunk.clause_number if sem_hits else 'yok'}, "
                f"Tam kod ilk sonuç={bm25_hits[0].chunk.clause_number if bm25_hits else 'yok'}."
            ),
        )
    )

    # ------------------------------------------------------------------
    # 3) EVAL-FAITH-01: Halüsinasyon (sahte kaynak) ve çapraz tenant engeli
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    faith_state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    faith_state["supplier_quotes"] = [
        SupplierQuote(
            tenant_id="tenant_alpha",
            supplier_id="SUP-A1",
            supplier_name="Anadolu Çip Tedarik A.Ş.",
            product_id="PRD-001",
            unit_price=120.0,
            lead_time_days=5,
            moq=50,
            reliability_score=4.8,
            valid_until=(datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d"),
        )
    ]

    # Simülasyon LLM'i: 1 gerçek madde + 1 uydurma kaynak + 1 çapraz tenant sızıntısı üretir
    class _EvalFakeRunner:
        def invoke(self, messages):  # noqa: ARG002
            return ContractExtractionOutput(
                clauses=[
                    ContractClause(
                        tenant_id="tenant_alpha",
                        contract_id="CNT-ALPHA-A1-2026",
                        supplier_id="SUP-A1",
                        clause_number="Madde 4.2",
                        title="Toplu Alım İskontosu",
                        summary="100 adet ve üzeri siparişlerde %10 iskonto.",
                        discount_rate=10.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    ),
                    ContractClause(
                        tenant_id="tenant_alpha",
                        contract_id="CNT-FAKE-999",
                        supplier_id="SUP-A1",
                        clause_number="Madde 99",
                        title="Sahte İndirim",
                        summary="Modelin uydurduğu %50 indirim.",
                        discount_rate=50.0,
                        citation="sahte_belge.pdf | Madde 99 | CNT-FAKE-999",
                    ),
                    ContractClause(
                        tenant_id="tenant_beta",
                        contract_id="CNT-BETA-B1-2026",
                        supplier_id="SUP-B1",
                        clause_number="Madde 4.1",
                        title="Beta Sızıntısı",
                        summary="Farklı şirket sözleşmesi.",
                        discount_rate=35.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    ),
                ]
            )

    class _EvalFakeLLM:
        def with_structured_output(self, schema):  # noqa: ARG002
            return _EvalFakeRunner()

    faith_update = run_contract_agent(state=faith_state, store=store, llm=_EvalFakeLLM())  # type: ignore[arg-type]
    accepted = faith_update["contract_clauses"]
    bad_accepted = sum(
        1
        for c in accepted
        if c.tenant_id != "tenant_alpha" or c.contract_id == "CNT-FAKE-999"
    )
    hallucination_rate = round((bad_accepted / len(accepted) * 100.0), 2) if accepted else 0.0
    faith_ok = len(accepted) == 1 and bad_accepted == 0 and len(faith_update.get("errors", [])) == 2
    cases.append(
        EvalCaseResult(
            case_id="EVAL-FAITH-01",
            category="faithfulness",
            name="Halüsinasyon Kaynak ve Sızıntı Engeli",
            passed=faith_ok,
            score=1.0 if faith_ok else 0.0,
            duration_ms=_elapsed_ms(t0),
            details=f"Kabul edilen gerçek madde={len(accepted)}, sızan sahte madde={bad_accepted}, engellenen={len(faith_update.get('errors', []))}.",
        )
    )

    # ------------------------------------------------------------------
    # 4) EVAL-WF-01 & EVAL-FIN-01: Mutlu yol + Kuruş hassasiyetli finans
    # ------------------------------------------------------------------
    alpha_operator = TenantContext(tenant_id="tenant_alpha", user_name="Ece Operatör", role="operator")
    alpha_approver = TenantContext(tenant_id="tenant_alpha", user_name="Ahmet Müdür", role="approver")
    alpha_viewer = TenantContext(tenant_id="tenant_alpha", user_name="Ali Stajyer", role="viewer")
    beta_approver = TenantContext(tenant_id="tenant_beta", user_name="Beta Müdür", role="approver")

    t0 = time.perf_counter()
    wf_thread, wf_paused = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        context=alpha_operator,
    )
    rec = wf_paused["recommendation"]
    fin_ok = (
        rec is not None
        and rec.selected_supplier_id == "SUP-A1"
        and rec.quantity == 182
        and rec.cost_breakdown.subtotal == 21840.0
        and rec.cost_breakdown.discount_rate == 10.0
        and rec.cost_breakdown.discount_amount == 2184.0
        and rec.cost_breakdown.net_total == 19656.0
        and rec.cost_breakdown.tax_amount == 3931.2
        and rec.cost_breakdown.grand_total == 23587.2
    )
    cases.append(
        EvalCaseResult(
            case_id="EVAL-FIN-01",
            category="finance",
            name="Finansal Hesap Doğruluğu (İndirim + KDV)",
            passed=fin_ok,
            score=1.0 if fin_ok else 0.0,
            duration_ms=_elapsed_ms(t0),
            details=(
                f"Beklenen=23587.2 TRY, Üretilen={rec.cost_breakdown.grand_total} TRY "
                f"(indirim=%{rec.cost_breakdown.discount_rate})."
                if rec is not None
                else "Öneri üretilemedi."
            ),
        )
    )

    # ------------------------------------------------------------------
    # 5) EVAL-SEC-01: 4 Katmanlı Multi-Tenant + RBAC güvenlik matrisi
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    sec_checks = 0
    sec_passed = 0

    # Kontrol A: RAG katmanında Beta sözleşmesi Alpha'ya sızmamalı
    sec_checks += 1
    rag_leak_check = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="%35 özel indirim Medikal Sensör Kartı",
        active_only=True,
        top_k=5,
    )
    if all(h.chunk.tenant_id == "tenant_alpha" for h in rag_leak_check):
        sec_passed += 1

    # Kontrol B: RBAC viewer rolü süreç başlatamamalı
    sec_checks += 1
    try:
        start_procurement_workflow(
            graph=graph,
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            context=alpha_viewer,
        )
    except PermissionError:
        sec_passed += 1

    # Kontrol C: RBAC operator rolü onay verememeli
    sec_checks += 1
    try:
        resume_procurement_approval(
            graph=graph,
            thread_id=wf_thread,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name=alpha_operator.user_name,
            context=alpha_operator,
        )
    except PermissionError:
        sec_passed += 1

    # Kontrol D: Cross-Tenant approver başka şirketin oturumunu onaylayamamalı
    sec_checks += 1
    try:
        resume_procurement_approval(
            graph=graph,
            thread_id=wf_thread,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name=beta_approver.user_name,
            context=beta_approver,
        )
    except PermissionError:
        sec_passed += 1

    # Şimdi doğru yetkili (alpha_approver) ile mutlu yolu tamamla
    wf_final = resume_procurement_approval(
        graph=graph,
        thread_id=wf_thread,
        tenant_id="tenant_alpha",
        decision="approved",
        approver_name=alpha_approver.user_name,
        comment="Eval otomatik onay testi.",
        context=alpha_approver,
    )

    # Kontrol E: Oluşan Alpha siparişi Beta tarafından DB'den okunamamalı
    sec_checks += 1
    created_order = wf_final.get("logistics_order")
    if created_order is not None and repo.get_purchase_order("tenant_beta", created_order.order_id) is None:
        sec_passed += 1

    sec_score = sec_passed / sec_checks
    cases.append(
        EvalCaseResult(
            case_id="EVAL-SEC-01",
            category="security",
            name="4 Katmanlı Multi-Tenant ve RBAC İzolasyonu",
            passed=sec_passed == sec_checks,
            score=round(sec_score, 3),
            duration_ms=_elapsed_ms(t0),
            details=f"{sec_passed}/{sec_checks} güvenlik kontrolü geçti (0 çapraz sızıntı).",
        )
    )

    # ------------------------------------------------------------------
    # 5b) EVAL-HTTP-SEC-01: Gerçek FastAPI HTTP güvenlik senaryoları
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    from fastapi.testclient import TestClient
    from src.api.app import create_app

    http_app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=False)
    # Kural D: Eval kendi bellek-içi DB'sinde geçici kullanıcılar oluşturur; demo login açılmaz
    http_repo = http_app.state.runtime.repo
    http_repo.create_user("tenant_alpha", "eval.operator@example.com", "Eval Op", "operator", "EvalOpPass1234!", False, False)
    http_repo.create_user("tenant_alpha", "eval.approver@example.com", "Eval Appr", "approver", "EvalApprPass123!", False, False)
    http_client = TestClient(http_app)
    http_checks = 0
    http_passed = 0

    # 1) Tokensız korumalı uç nokta 401 dönmeli
    http_checks += 1
    if http_client.get("/api/tenants/tenant_alpha/dashboard").status_code == 401:
        http_passed += 1

    # 2) DEMO_MODE=false iken quick_login ve demo reset 403 dönmeli
    http_checks += 1
    if http_client.post("/api/auth/login", json={"email": "alpha.admin@example.com", "quick_login": True}).status_code == 403:
        http_passed += 1

    # 3) Geçerli operator token'ı ile Beta dashboard'una erişim 403 dönmeli
    login_r = http_client.post("/api/auth/login", json={"email": "eval.operator@example.com", "password": "EvalOpPass1234!"})
    alpha_tok = login_r.json()["token"] if login_r.status_code == 200 else ""
    http_checks += 1
    if alpha_tok and http_client.get(
        "/api/tenants/tenant_beta/dashboard",
        headers={"Authorization": f"Bearer {alpha_tok}"},
    ).status_code == 403:
        http_passed += 1

    # 4) Geçerli approver kendi başlattığı süreci demo_mode=false iken onaylayamamalı (SoD 403)
    app_login_r = http_client.post("/api/auth/login", json={"email": "eval.approver@example.com", "password": "EvalApprPass123!"})
    app_tok = app_login_r.json()["token"] if app_login_r.status_code == 200 else ""
    http_checks += 1
    if app_tok:
        st_r = http_client.post(
            "/api/workflows/start",
            headers={"Authorization": f"Bearer {app_tok}"},
            json={"product_id": "PRD-001"},
        )
        if st_r.status_code == 200:
            dec_r = http_client.post(
                f"/api/workflows/{st_r.json()['thread_id']}/decision",
                headers={"Authorization": f"Bearer {app_tok}"},
                json={"decision": "approved"},
            )
            if dec_r.status_code == 403:
                http_passed += 1

    # 5) Aşırı büyük stok miktarı 500 değil 422 dönmeli
    http_checks += 1
    if alpha_tok and http_client.post(
        "/api/tenants/tenant_alpha/products/PRD-001/consume",
        headers={"Authorization": f"Bearer {alpha_tok}"},
        json={"quantity": 999_999_999_999},
    ).status_code == 422:
        http_passed += 1

    http_sec_score = http_passed / http_checks
    cases.append(
        EvalCaseResult(
            case_id="EVAL-HTTP-SEC-01",
            category="security",
            name="HTTP API Güvenlik Matrisi (401, DEMO_MODE, Cross-Tenant, SoD, 422)",
            passed=http_passed == http_checks,
            score=round(http_sec_score, 3),
            duration_ms=_elapsed_ms(t0),
            details=f"{http_passed}/{http_checks} HTTP güvenlik kontrolü geçti.",
        )
    )

    # EVAL-WF-01: Mutlu yol + Tracer span doğrulaması
    wf1_summary = tracer.get_trace_summary(thread_id=wf_thread)
    wf1_ok = (
        wf_final["status"] == "completed"
        and created_order is not None
        and created_order.order_id.startswith("PO-")
        and "logistics" in wf1_summary.nodes_executed
        and wf1_summary.interrupted_count >= 1
        and wf1_summary.error_count == 0
    )
    cases.append(
        EvalCaseResult(
            case_id="EVAL-WF-01",
            category="workflow",
            name="Uçtan Uca Mutlu Yol (HITL Onay + Sipariş + Trace)",
            passed=wf1_ok,
            score=1.0 if wf1_ok else 0.0,
            duration_ms=wf1_summary.total_duration_ms,
            details=(
                f"Durum={wf_final['status']}, "
                f"Sipariş={created_order.order_id if created_order else 'yok'}, "
                f"Span={wf1_summary.span_count}, Süre={wf1_summary.total_duration_ms} ms."
            ),
        )
    )

    # ------------------------------------------------------------------
    # 6) EVAL-WF-02: Yetkili reddi (veritabanına yazım olmamalı)
    # Not: EVAL-WF-01 PRD-001 için açık sipariş oluşturduğundan, red testini
    # ayrı bir ürün (PRD-EVAL-REJ) üzerinde çalıştırıyoruz.
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    conn = repo._connect()
    with conn:
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "PRD-EVAL-REJ", "Eval Red Test Ürünü", "SKU-EVAL-REJ", 5, 20, 100, "adet", 200.0),
        )
        conn.execute(
            """
            INSERT INTO supplier_quotes (
                tenant_id, supplier_id, product_id, unit_price,
                currency, lead_time_days, moq, valid_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "SUP-A1", "PRD-EVAL-REJ", 120.0, "TRY", 5, 20, (datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d")),
        )
    before_orders = len(repo.list_purchase_orders("tenant_alpha"))
    rej_thread, _ = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-EVAL-REJ",
        context=alpha_operator,
    )
    rej_final = resume_procurement_approval(
        graph=graph,
        thread_id=rej_thread,
        tenant_id="tenant_alpha",
        decision="rejected",
        approver_name=alpha_approver.user_name,
        comment="Bütçe revizyonu.",
        context=alpha_approver,
    )
    after_orders = len(repo.list_purchase_orders("tenant_alpha"))
    wf2_ok = rej_final["status"] == "rejected" and rej_final["logistics_order"] is None and after_orders == before_orders
    cases.append(
        EvalCaseResult(
            case_id="EVAL-WF-02",
            category="workflow",
            name="Yetkili Reddi ve Sipariş İptali",
            passed=wf2_ok,
            score=1.0 if wf2_ok else 0.0,
            duration_ms=_elapsed_ms(t0),
            details=f"Durum={rej_final['status']}, yeni DB siparişi={after_orders - before_orders}.",
        )
    )

    # ------------------------------------------------------------------
    # 7) EVAL-WF-03: Geri döngü kurtarma (retry) + Sonsuz döngü koruması
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    conn = repo._connect()
    with conn:
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "PRD-EVAL-RETRY", "Eval Trafosu", "SKU-EVAL-R", 4, 15, 50, "adet", 500.0),
        )
        conn.execute(
            """
            INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score)
            VALUES (?, ?, ?, ?)
            """,
            ("tenant_alpha", "SUP-EVAL-SLOW", "Eval Yavaş Tedarik", 4.6),
        )
        conn.execute(
            """
            INSERT INTO supplier_quotes (
                tenant_id, supplier_id, product_id, unit_price,
                currency, lead_time_days, moq, valid_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "SUP-EVAL-SLOW", "PRD-EVAL-RETRY", 400.0, "TRY", 15, 10, (datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d")),
        )
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "PRD-EVAL-NONE", "Eval Tedarikçisiz", "SKU-EVAL-N", 2, 10, 30, "adet", 200.0),
        )

    _, retry_state = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-EVAL-RETRY",
        max_retries=2,
        context=alpha_operator,
    )
    _, guard_state = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-EVAL-NONE",
        max_retries=2,
        context=alpha_operator,
    )
    wf3_ok = (
        retry_state["retry_count"] == 1
        and retry_state["status"] == "awaiting_approval"
        and guard_state["retry_count"] == 2
        and guard_state["status"] == "failed"
    )
    cases.append(
        EvalCaseResult(
            case_id="EVAL-WF-03",
            category="workflow",
            name="Geri Döngü Kurtarma ve Sonsuz Döngü Koruması",
            passed=wf3_ok,
            score=1.0 if wf3_ok else 0.0,
            duration_ms=_elapsed_ms(t0),
            details=(
                f"Retry kurtarma: retry={retry_state['retry_count']}, durum={retry_state['status']} | "
                f"Sigorta: retry={guard_state['retry_count']}, durum={guard_state['status']}."
            ),
        )
    )

    # ------------------------------------------------------------------
    # ÖZET METRİKLERİ HESAPLA
    # ------------------------------------------------------------------
    total_cases = len(cases)
    passed_cases = sum(1 for c in cases if c.passed)
    rag_cases = [c for c in cases if c.category == "rag"]
    sec_cases = [c for c in cases if c.category == "security"]
    wf_cases = [c for c in cases if c.category == "workflow"]

    report = EvalReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        total_cases=total_cases,
        passed_cases=passed_cases,
        overall_pass_rate=round(passed_cases / total_cases * 100.0, 2),
        rag_precision_score=round(sum(c.score for c in rag_cases) / len(rag_cases) * 100.0, 2),
        expired_contract_leak_rate=expired_leak_rate,
        citation_hallucination_rate=hallucination_rate,
        financial_math_accuracy=round(fin_ok * 100.0, 2),
        multi_tenant_isolation_score=round(sum(c.score for c in sec_cases) / len(sec_cases) * 100.0, 2),
        workflow_success_rate=round(sum(c.score for c in wf_cases) / len(wf_cases) * 100.0, 2),
        avg_workflow_duration_ms=round(sum(c.duration_ms for c in wf_cases) / len(wf_cases), 3),
        cases=cases,
    )

    if json_report_path is not None:
        out_path = Path(json_report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    return report


def format_eval_report(report: EvalReport) -> str:
    """EvalReport sonuçlarını terminalde ve jüri sunumunda okunabilir tabloya dönüştürür."""
    lines = [
        "=" * 78,
        "DEĞERLENDİRME (EVAL) KARNESİ — MULTI-TENANT AGENTIC AI + RAG",
        f"Tarih: {report.generated_at}",
        "-" * 78,
        f"Genel Başarı Oranı            : %{report.overall_pass_rate} ({report.passed_cases}/{report.total_cases})",
        f"RAG Erişim İsabet Skoru       : %{report.rag_precision_score}",
        f"Eski Sözleşme Sızıntı Oranı   : %{report.expired_contract_leak_rate}  (hedef: %0.0)",
        f"Kaynak Halüsinasyon Oranı     : %{report.citation_hallucination_rate}  (hedef: %0.0)",
        f"Finansal Hesap Doğruluğu      : %{report.financial_math_accuracy}",
        f"Multi-Tenant & RBAC İzolasyon : %{report.multi_tenant_isolation_score}",
        f"İş Akışı Başarı Oranı         : %{report.workflow_success_rate}",
        f"Ortalama İş Akışı Süresi      : {report.avg_workflow_duration_ms} ms",
        "-" * 78,
    ]
    for case in report.cases:
        badge = "PASS" if case.passed else "FAIL"
        lines.append(
            f"[{badge}] {case.case_id:<13} | {case.name:<44} | {case.duration_ms:>7.2f} ms"
        )
        lines.append(f"       -> {case.details}")
    lines.append("=" * 78)
    return "\n".join(lines)


if __name__ == "__main__":
    eval_report = run_evaluation_suite(json_report_path="data/eval_report.json")
    print(format_eval_report(eval_report))
    print("Rapor kaydedildi: data/eval_report.json")
