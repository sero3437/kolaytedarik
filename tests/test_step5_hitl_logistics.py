# ==============================================================================
# ADIM 5 DOĞRULAMA TESTLERİ — HUMAN-IN-THE-LOOP (HITL) VE LOGISTICS AGENT
# (test_step5_hitl_logistics.py)
#
# Bu dosya 6 gerçek senaryo üzerinden onay kapısı (interrupt / resume),
# Checkpointer (MemorySaver + thread_id), Cross-Tenant güvenlik ve 5. ajan
# Logistics Agent davranışını doğrular:
#   1. Onay öncesi interrupt() duraklaması ve veritabanına henüz sipariş yazılmaması
#   2. Yetkili onayı sonrası Command(resume=...) ile devam ve LogisticsOrder kaydı (+ çift onay engeli)
#   3. Yetkili reddi sonrası sipariş iptali ve veritabanına yazılmaması
#   4. Cross-Tenant onay saldırısı (Beta şirketinin Alpha oturumunu onaylama girişimi -> PermissionError)
#   5. Aynı Checkpointer üzerinde paralel çoklu oturum (thread_id) izolasyonu
#   6. Logistics Agent'ın onaysız State'i doğrudan reddetmesi (Defense-in-Depth)
#
# Kısa Python Rehberi:
# - @pytest.fixture(): Her test için temiz veritabanı/vektör deposu hazırlayan yardımcı kurucu.
# - with pytest.raises(HataTuru): Kodun beklenen hatayı fırlatmasını zorunlu kılar; fırlatmazsa test kalır!
# - assert kosul: Koşul doğruysa test geçer, yanlışsa test başarısız olur.
# ==============================================================================

import pytest

from src.agents import run_logistics_agent
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.graph import (
    build_procurement_graph,
    resume_procurement_approval,
    start_procurement_workflow,
)
from src.rag import ChromaHybridContractStore, LocalDeterministicEmbeddingProvider, ingest_contracts
from src.schemas import ApprovalDecision, create_initial_state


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
# 1. DURAKLATMA (INTERRUPT): ONAY GELMEDEN SİPARİŞ KESİNLİKLE OLUŞTURULMAMALI
# ------------------------------------------------------------------------------
def test_hitl_pauses_at_interrupt_and_creates_no_order_before_approval(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    thread_id, paused_state = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )

    assert paused_state["status"] == "awaiting_approval"
    assert paused_state["approval"] is not None
    assert paused_state["approval"].status == "pending"
    assert "__interrupt__" in paused_state
    assert len(paused_state["__interrupt__"]) == 1

    # Checkpointer (MemorySaver) üzerindeki bir sonraki düğüm "human_approval" olmalı
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert snapshot.next == ("human_approval",)

    # Yetkili henüz onaylamadığı için ne State'te ne DB'de sipariş kaydı olmamalı
    assert paused_state["logistics_order"] is None
    assert repo.list_purchase_orders("tenant_alpha") == []


# ------------------------------------------------------------------------------
# 2. ONAY SONRASI DEVAM (RESUME): LOGISTICS AGENT SİPARİŞİ OLUŞTURMALI
# ------------------------------------------------------------------------------
def test_hitl_approval_resumes_and_logistics_agent_creates_order(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    thread_id, _ = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )

    final_state = resume_procurement_approval(
        graph=graph,
        thread_id=thread_id,
        tenant_id="tenant_alpha",
        decision="approved",
        approver_name="Ahmet Yılmaz",
        comment="Bütçe ve sözleşme koşulları uygun.",
    )

    assert final_state["status"] == "completed"
    assert final_state["approval"] is not None
    assert final_state["approval"].status == "approved"
    assert final_state["approval"].approver_name == "Ahmet Yılmaz"

    order = final_state["logistics_order"]
    assert order is not None
    assert order.order_id.startswith("PO-")
    assert order.tenant_id == "tenant_alpha"
    assert order.supplier_id == "SUP-A1"
    assert order.quantity == 182
    assert order.grand_total == 23587.2
    assert order.status == "created"

    # Veritabanı doğrulaması ve Multi-Tenant okuma izolasyonu
    saved_alpha = repo.get_purchase_order(tenant_id="tenant_alpha", order_id=order.order_id)
    assert saved_alpha is not None
    assert saved_alpha.order_id == order.order_id
    assert repo.get_purchase_order(tenant_id="tenant_beta", order_id=order.order_id) is None

    # Graf tamamen sonlandığı için sırada bekleyen düğüm kalmamalı
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert snapshot.next == ()

    # Çift onay engeli: Aynı tamamlanmış thread_id tekrar onaylanmaya çalışılırsa ValueError vermeli
    with pytest.raises(ValueError, match="beklemiyor"):
        resume_procurement_approval(
            graph=graph,
            thread_id=thread_id,
            tenant_id="tenant_alpha",
            decision="approved",
            approver_name="Ahmet Yılmaz",
        )
    assert len(repo.list_purchase_orders("tenant_alpha")) == 1


# ------------------------------------------------------------------------------
# 3. YETKİLİ REDDİ: SÜREÇ GÜVENLE SONLANMALI, VERİTABANINA YAZILMAMALI
# ------------------------------------------------------------------------------
def test_hitl_rejection_stops_workflow_without_creating_order(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    thread_id, _ = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )

    final_state = resume_procurement_approval(
        graph=graph,
        thread_id=thread_id,
        tenant_id="tenant_alpha",
        decision="rejected",
        approver_name="Zeynep Kaya",
        comment="Bu dönem bütçesi donduruldu.",
    )

    assert final_state["status"] == "rejected"
    assert final_state["approval"] is not None
    assert final_state["approval"].status == "rejected"
    assert final_state["approval"].approver_name == "Zeynep Kaya"
    assert final_state["logistics_order"] is None
    assert repo.list_purchase_orders("tenant_alpha") == []


# ------------------------------------------------------------------------------
# 4. CROSS-TENANT ONAY GÜVENLİĞİ: BAŞKA ŞİRKETİN OTURUMUNU ONAYLAMA ENGELİ
# ------------------------------------------------------------------------------
def test_cross_tenant_approval_raises_permission_error_and_keeps_thread_paused(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    thread_id, _ = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )

    # Saldırı / karışıklık senaryosu: tenant_beta yetkilisi, tenant_alpha'nın thread_id'sini onaylamaya çalışıyor!
    with pytest.raises(PermissionError, match="Cross-Tenant"):
        resume_procurement_approval(
            graph=graph,
            thread_id=thread_id,
            tenant_id="tenant_beta",
            decision="approved",
            approver_name="Yetkisiz Beta Kullanıcısı",
        )

    # Hata sonrası veritabanına hiçbir sipariş yazılmamış ve thread hâlâ bekliyor olmalı
    assert repo.list_purchase_orders("tenant_alpha") == []
    assert repo.list_purchase_orders("tenant_beta") == []
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert snapshot.next == ("human_approval",)

    # Gerçek sahip (tenant_alpha) kendi oturumunu sorunsuz şekilde onaylayabilmeli
    completed_state = resume_procurement_approval(
        graph=graph,
        thread_id=thread_id,
        tenant_id="tenant_alpha",
        decision="approved",
        approver_name="Alpha Yetkilisi",
    )
    assert completed_state["status"] == "completed"
    assert len(repo.list_purchase_orders("tenant_alpha")) == 1


# ------------------------------------------------------------------------------
# 5. EŞZAMANLI OTURUM İZOLASYONU: TEK CHECKPOINTER'DA İKİ FARKLI ŞİRKET THREAD'İ
# ------------------------------------------------------------------------------
def test_multiple_concurrent_threads_remain_isolated_in_checkpointer(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    graph = build_procurement_graph(repo=repo, store=store, llm=None)

    # Her iki şirkette de "PRD-001" kodu mevcut; aynı anda iki bağımsız oturum başlatıyoruz
    alpha_thread, alpha_paused = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )
    beta_thread, beta_paused = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_beta",
        product_id="PRD-001",
    )

    assert alpha_thread != beta_thread
    assert alpha_paused["status"] == "awaiting_approval"
    assert beta_paused["status"] == "awaiting_approval"

    # Alpha'yı reddet, Beta'yı onayla -> birbirini asla etkilememeli
    alpha_final = resume_procurement_approval(
        graph=graph,
        thread_id=alpha_thread,
        tenant_id="tenant_alpha",
        decision="rejected",
        approver_name="Alpha Müdürü",
    )
    beta_final = resume_procurement_approval(
        graph=graph,
        thread_id=beta_thread,
        tenant_id="tenant_beta",
        decision="approved",
        approver_name="Beta Müdürü",
    )

    assert alpha_final["status"] == "rejected"
    assert alpha_final["logistics_order"] is None
    assert repo.list_purchase_orders("tenant_alpha") == []

    assert beta_final["status"] == "completed"
    assert beta_final["logistics_order"] is not None
    assert beta_final["logistics_order"].supplier_id == "SUP-B1"
    beta_orders = repo.list_purchase_orders("tenant_beta")
    assert len(beta_orders) == 1
    assert beta_orders[0].tenant_id == "tenant_beta"


# ------------------------------------------------------------------------------
# 6. DERİNLEMESİNE SAVUNMA: LOGISTICS AGENT ONAYSIZ STATE'İ DOĞRUDAN REDDETMELİ
# ------------------------------------------------------------------------------
def test_logistics_agent_direct_call_refuses_unapproved_state(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, _ = env_setup
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["approval"] = ApprovalDecision(status="pending")

    result = run_logistics_agent(state=state, repo=repo, llm=None)

    assert result["logistics_order"] is None
    assert result["status"] == "failed"
    assert result["current_step"] == "logistics_blocked"
    assert len(result["errors"]) >= 1
    assert repo.list_purchase_orders("tenant_alpha") == []
