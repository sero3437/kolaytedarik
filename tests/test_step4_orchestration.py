# ==============================================================================
# ADIM 4 DOĞRULAMA TESTLERİ — ÇOKLU AJAN ORKESTRASYONU (test_step4_orchestration.py)
# Bu dosya 4 gerçek senaryo üzerinden LangGraph orkestrasyonunu test eder:
#   1. Mutlu yol: Paralel Fan-Out/Fan-In + Sözleşme (%10) indirimi + Python KDV hesabı
#   2. Geri döngü (Cycle): 1. turda teklif çıkmayınca kriter esnetip 2. turda kurtarma
#   3. Sonsuz döngü koruması (Loop Guardrail): Hiç teklif yoksa max_retries'te durma
#   4. Eksik ürün: Paralel ajanlara hiç girmeden doğrudan güvenli eskalasyona gitme
# ==============================================================================

from datetime import datetime, timedelta, timezone

import pytest

from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.graph import run_procurement_for_product
from src.rag import ChromaHybridContractStore, LocalDeterministicEmbeddingProvider, ingest_contracts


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
# 1. MUTLU YOL: PARALEL ÇALIŞMA + SÖZLEŞME İNDİRİMİ + KESİN PYTHON HESABI
# ------------------------------------------------------------------------------
def test_happy_path_parallel_workflow_applies_contract_discount_and_python_math(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup

    result = run_procurement_for_product(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        repo=repo,
        store=store,
        llm=None,
        max_retries=2,
    )

    assert result["status"] == "awaiting_approval"
    assert result["retry_count"] == 0
    assert result["approval"] is not None
    assert result["approval"].status == "pending"

    # Inventory Agent çıktısı
    assert result["inventory_analysis"] is not None
    assert result["inventory_analysis"].recommended_quantity == 182

    # Procurement Agent çıktısı (182 adet x 120 TRY = 21840; %10 indirim = 2184 -> 19656; %20 KDV = 3931.2 -> 23587.2)
    rec = result["recommendation"]
    assert rec is not None
    assert rec.selected_supplier_id == "SUP-A1"
    assert rec.quantity == 182
    assert rec.cost_breakdown.subtotal == 21840.0
    assert rec.cost_breakdown.discount_rate == 10.0
    assert rec.cost_breakdown.discount_amount == 2184.0
    assert rec.cost_breakdown.net_total == 19656.0
    assert rec.cost_breakdown.tax_amount == 3931.2
    assert rec.cost_breakdown.grand_total == 23587.2

    # Sözleşme kaynağı zorunlu olarak aktif 2026 belgesinden gelmeli; eski 2024 asla olmamalı
    assert "alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026" in rec.applied_contract_citations
    assert all("2024" not in cit for cit in rec.applied_contract_citations)

    # Paralel çalışan iki kolun da denetim kaydı (audit_log) korunmuş olmalı
    log_text = "\n".join(result["audit_log"])
    assert "Supplier Research" in log_text
    assert "Contract Agent" in log_text


# ------------------------------------------------------------------------------
# 2. AKILLI GERİ DÖNGÜ (CYCLE): KRİTER ESNETEREK 2. TURDA KURTARMA
# ------------------------------------------------------------------------------
def test_retry_loop_relaxes_criteria_and_recovers(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    conn = repo._connect()
    with conn:
        # Yalnızca 15 günde teslimat yapan tek bir tedarikçiye sahip ürün ekliyoruz
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "PRD-RETRY", "Özel Güç Trafosu", "SKU-TRF-1", 4, 15, 50, "adet", 500.0),
        )
        conn.execute(
            """
            INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score)
            VALUES (?, ?, ?, ?)
            """,
            ("tenant_alpha", "SUP-SLOW", "Yavaş Ama Güvenilir A.Ş.", 4.6),
        )
        conn.execute(
            """
            INSERT INTO supplier_quotes (
                tenant_id, supplier_id, product_id, unit_price,
                currency, lead_time_days, moq, valid_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "SUP-SLOW", "PRD-RETRY", 400.0, "TRY", 15, 10, (datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d")),
        )

    # Tur 1 (max 10 gün): Teklif bulunamaz -> Router geri döngüyü tetikler!
    # Tur 2 (max 20 gün): 15 günlük SUP-SLOW bulunur ve öneri hazırlanır!
    result = run_procurement_for_product(
        tenant_id="tenant_alpha",
        product_id="PRD-RETRY",
        repo=repo,
        store=store,
        llm=None,
        max_retries=2,
        initial_max_lead_time_days=10,
        retry_lead_time_step_days=10,
    )

    assert result["retry_count"] == 1
    assert result["status"] == "awaiting_approval"
    assert result["recommendation"] is not None
    assert result["recommendation"].selected_supplier_id == "SUP-SLOW"
    assert result["recommendation"].quantity == 46


# ------------------------------------------------------------------------------
# 3. SONSUZ DÖNGÜ KORUMASI (LOOP GUARDRAIL)
# ------------------------------------------------------------------------------
def test_loop_guardrail_stops_after_max_retries_when_no_suppliers_exist(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup
    conn = repo._connect()
    with conn:
        # Hiç tedarikçi teklifi olmayan bir ürün ekliyoruz
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("tenant_alpha", "PRD-NO-SUP", "Tedarikçisiz Parça", "SKU-NONE", 2, 10, 30, "adet", 200.0),
        )

    result = run_procurement_for_product(
        tenant_id="tenant_alpha",
        product_id="PRD-NO-SUP",
        repo=repo,
        store=store,
        llm=None,
        max_retries=2,
    )

    # Maksimum deneme sınırında (2) güvenle durmalı, sonsuz döngüye girmemeli!
    assert result["retry_count"] == 2
    assert result["status"] == "failed"
    assert result["recommendation"] is None
    assert len(result["errors"]) >= 1


# ------------------------------------------------------------------------------
# 4. EKSİK ÜRÜN: GEREKSİZ AJAN ÇAĞIRMADAN DOĞRUDAN GÜVENLİ ÇIKIŞ
# ------------------------------------------------------------------------------
def test_missing_product_routes_directly_to_failure_without_wasting_agents(
    env_setup: tuple[SQLiteRepository, ChromaHybridContractStore],
) -> None:
    repo, store = env_setup

    result = run_procurement_for_product(
        tenant_id="tenant_alpha",
        product_id="PRD-999-YOK",
        repo=repo,
        store=store,
        llm=None,
        max_retries=2,
    )

    assert result["status"] == "failed"
    assert result["inventory_analysis"] is None
    assert result["retry_count"] == 0
    # Paralel aşamaya hiç geçilmemiş olmalı
    assert not any("Paralel araştırma başlatıldı" in log for log in result["audit_log"])
