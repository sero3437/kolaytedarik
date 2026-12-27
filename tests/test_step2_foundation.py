# ==============================================================================
# ADIM 2 DOĞRULAMA TESTLERİ (test_step2_foundation.py)
# Bu dosya kurduğumuz temelin tüm kritik kurallara uyduğunu otomatik test eder:
#   1. Pydantic v2 şema doğrulaması (hatalı veriyi reddetme)
#   2. LangGraph Shared State + Reducer (paralel dalların birbirini ezmemesi)
#   3. Multi-Tenant izolasyonu (Alpha şirketinin Beta verisini asla görememesi)
#   4. tenant_id güvenliği (LLM'in gördüğü tool parametrelerinde tenant_id olmaması)
#   5. Deterministik Python hesaplamaları (maliyet, bütçe, tüketim, sıralama)
#   6. LLMFactory hata kontrolü (eksik API key için anlaşılır uyarı)
# ==============================================================================

from datetime import datetime, timedelta, timezone

import pytest
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from src.config.llm_factory import get_llm
from src.config.settings import Settings
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.schemas import (
    ContractClause,
    InventoryAnalysis,
    ProcurementState,
    SupplierQuote,
    create_initial_state,
)
from src.tools import (
    create_inventory_tools,
    create_logistics_tools,
    create_procurement_tools,
    create_supplier_tools,
    find_critical_stock_triggers,
)


# Pytest fixture: Her test fonksiyonu için temiz bir bellek içi (":memory:") veritabanı hazırlar.
@pytest.fixture()
def seeded_repo() -> SQLiteRepository:
    repo = SQLiteRepository(db_path=":memory:")
    seed_database(repo)
    return repo


# ------------------------------------------------------------------------------
# 1. PYDANTIC v2 VERİ DOĞRULAMA TESTLERİ
# ------------------------------------------------------------------------------
def test_pydantic_validation_accepts_valid_and_rejects_invalid_data() -> None:
    # Geçerli bir envanter analizi sorunsuz oluşmalı
    valid = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="Endüstriyel Mikrodenetleyici MCU-32",
        current_stock=18,
        reorder_point=50,
        daily_burn_rate=7.0,
        days_until_stockout=2.6,
        recommended_quantity=182,
        urgency="critical",
        reasoning="Mevcut stok kritik seviyenin altında.",
    )
    assert valid.recommended_quantity == 182

    # Negatif stok reddedilmeli (ge=0 kuralı)
    with pytest.raises(ValidationError):
        InventoryAnalysis(
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            product_name="MCU",
            current_stock=-5,
            reorder_point=50,
            daily_burn_rate=7.0,
            recommended_quantity=100,
            urgency="critical",
            reasoning="Test",
        )

    # Sipariş miktarı 0 olamaz (gt=0 kuralı) ve geçersiz urgency reddedilmeli
    with pytest.raises(ValidationError):
        InventoryAnalysis(
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            product_name="MCU",
            current_stock=10,
            reorder_point=50,
            daily_burn_rate=7.0,
            recommended_quantity=0,
            urgency="acil_durum",  # type: ignore[arg-type]
            reasoning="Test",
        )

    # Sözleşme maddesinde kaynak (citation) boş bırakılamaz
    with pytest.raises(ValidationError):
        ContractClause(
            tenant_id="tenant_alpha",
            contract_id="CNT-001",
            supplier_id="SUP-A1",
            clause_number="Madde 4.2",
            title="İndirim",
            summary="100+ adetlerde %10 indirim.",
            discount_rate=10.0,
            citation="",
        )


# ------------------------------------------------------------------------------
# 2. LANGGRAPH SHARED STATE & PARALEL REDUCER TESTİ
# ------------------------------------------------------------------------------
def test_langgraph_parallel_nodes_merge_audit_log_with_reducer() -> None:
    """
    Supplier ve Contract düğümleri paralel (START -> ikisi birden) çalışıp aynı anda
    'audit_log' alanına yazdığında, operator.add reducer'ı sayesinde hiçbir kayıt silinmemelidir.
    """

    def supplier_node(state: ProcurementState) -> dict:
        quote = SupplierQuote(
            tenant_id=state["tenant_id"],
            supplier_id="SUP-A1",
            supplier_name="Anadolu Çip",
            product_id=state["product_id"],
            unit_price=120.0,
            lead_time_days=5,
            moq=50,
            reliability_score=4.8,
            valid_until=(datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d"),
        )
        return {
            "supplier_quotes": [quote],
            "audit_log": ["Supplier Research: 1 teklif eklendi"],
        }

    def contract_node(state: ProcurementState) -> dict:
        clause = ContractClause(
            tenant_id=state["tenant_id"],
            contract_id="CNT-2026-01",
            supplier_id="SUP-A1",
            clause_number="Madde 5.1",
            title="Toplu Alım İndirimi",
            summary="100 adet üzeri alımlarda %10 indirim uygulanır.",
            discount_rate=10.0,
            payment_terms_days=30,
            citation="Anadolu_Cip_Sozlesme_2026.pdf | Sayfa 3 | Madde 5.1",
        )
        return {
            "contract_clauses": [clause],
            "audit_log": ["Contract RAG: 1 sözleşme maddesi bulundu"],
        }

    def join_node(state: ProcurementState) -> dict:
        return {"current_step": "ready_for_procurement"}

    builder = StateGraph(ProcurementState)
    builder.add_node("supplier_node", supplier_node)
    builder.add_node("contract_node", contract_node)
    builder.add_node("join_node", join_node)

    # Fan-out: START'tan iki düğüm aynı anda başlar
    builder.add_edge(START, "supplier_node")
    builder.add_edge(START, "contract_node")
    # Fan-in: İkisi de bitince join_node çalışır
    builder.add_edge(["supplier_node", "contract_node"], "join_node")
    builder.add_edge("join_node", END)

    graph = builder.compile()
    initial_state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    result = graph.invoke(initial_state)

    assert len(result["supplier_quotes"]) == 1
    assert len(result["contract_clauses"]) == 1
    assert result["current_step"] == "ready_for_procurement"
    # Başlangıç logu + 2 paralel düğüm logu = 3 log da korunmuş olmalı!
    assert len(result["audit_log"]) == 3
    assert "Supplier Research: 1 teklif eklendi" in result["audit_log"]
    assert "Contract RAG: 1 sözleşme maddesi bulundu" in result["audit_log"]


# ------------------------------------------------------------------------------
# 3. DETERMİNİSTİK TETİKLEYİCİ VE MULTI-TENANT İZOLASYON TESTLERİ
# ------------------------------------------------------------------------------
def test_deterministic_trigger_and_multi_tenant_isolation(seeded_repo: SQLiteRepository) -> None:
    # Alpha için sadece kritik olan PRD-001 tetiklenmeli, sağlıklı olan PRD-002 gelmemeli
    alpha_critical = find_critical_stock_triggers(seeded_repo, "tenant_alpha")
    assert [p.product_id for p in alpha_critical] == ["PRD-001"]

    # Aynı ürün kodu (PRD-001) Beta şirketinde farklı bir ürün adı döndürmeli
    beta_product = seeded_repo.get_product("tenant_beta", "PRD-001")
    assert beta_product is not None
    assert beta_product.name == "Medikal Sensör Kartı"

    # Alpha'nın tekliflerinde Beta'nın tedarikçisi (SUP-B1) kesinlikle olmamalı
    alpha_quotes = seeded_repo.get_supplier_quotes("tenant_alpha", "PRD-001")
    alpha_supplier_ids = {q.supplier_id for q in alpha_quotes}
    assert alpha_supplier_ids == {"SUP-A1", "SUP-A2", "SUP-A3"}
    assert "SUP-B1" not in alpha_supplier_ids

    # Beta'nın oluşturduğu siparişi Alpha okuyamamalı!
    beta_order = seeded_repo.create_purchase_order(
        tenant_id="tenant_beta",
        product_id="PRD-001",
        supplier_id="SUP-B1",
        quantity=20,
        grand_total=23976.0,
        currency="TRY",
        lead_time_days=3,
    )
    assert seeded_repo.get_purchase_order("tenant_beta", beta_order.order_id) is not None
    assert seeded_repo.get_purchase_order("tenant_alpha", beta_order.order_id) is None


# ------------------------------------------------------------------------------
# 4. GÜVENLİK TESTİ: tenant_id LLM TOOL ŞEMASINDAN GİZLİ Mİ?
# ------------------------------------------------------------------------------
def test_tools_never_expose_tenant_id_to_llm(seeded_repo: SQLiteRepository) -> None:
    all_tools = [
        *create_inventory_tools(seeded_repo, "tenant_alpha"),
        *create_supplier_tools(seeded_repo, "tenant_alpha"),
        *create_procurement_tools(),
        *create_logistics_tools(seeded_repo, "tenant_alpha"),
    ]

    for t in all_tools:
        # Tool'un LLM'e gönderilen parametre şemasında (t.args) "tenant_id" kesinlikle olmamalıdır!
        assert "tenant_id" not in t.args, f"{t.name} aracında tenant_id sızıntısı var!"


# ------------------------------------------------------------------------------
# 5. DETERMİNİSTİK TOOL MATEMATİĞİ TESTLERİ
# ------------------------------------------------------------------------------
def test_deterministic_tools_calculations(seeded_repo: SQLiteRepository) -> None:
    # A) Stok tüketim analizi (70 adet / 10 gün = günde 7.0 adet, önerilen = 200 - 18 = 182)
    inv_tools = {t.name: t for t in create_inventory_tools(seeded_repo, "tenant_alpha")}
    analysis = inv_tools["analyze_stock_consumption"].invoke({"product_id": "PRD-001", "days": 30})
    assert analysis["found"] is True
    assert analysis["daily_burn_rate"] == 7.0
    assert analysis["recommended_quantity"] == 182
    assert analysis["suggested_urgency"] == "critical"  # 18 / 7.0 = 2.6 gün <= 3 gün

    # B) Tedarikçi filtreleme ve sıralama (SUP-A3 MOQ=500 ve 18 gün olduğu için elenmeli!)
    sup_tools = {t.name: t for t in create_supplier_tools(seeded_repo, "tenant_alpha")}
    ranked = sup_tools["filter_and_rank_quotes"].invoke(
        {"product_id": "PRD-001", "required_quantity": 182, "max_lead_time_days": 14}
    )
    ranked_ids = [item["supplier_id"] for item in ranked]
    assert "SUP-A3" not in ranked_ids
    assert set(ranked_ids) == {"SUP-A1", "SUP-A2"}

    # C) Maliyet & KDV hesabı (100 adet x 120 TRY = 12000; %10 indirim -> 10800; %20 KDV -> 12960.0)
    proc_tools = {t.name: t for t in create_procurement_tools()}
    cost = proc_tools["calculate_order_cost"].invoke(
        {"unit_price": 120.0, "quantity": 100, "discount_rate": 10.0, "tax_rate": 20.0}
    )
    assert cost["subtotal"] == 12000.0
    assert cost["discount_amount"] == 1200.0
    assert cost["net_total"] == 10800.0
    assert cost["tax_amount"] == 2160.0
    assert cost["grand_total"] == 12960.0

    # D) Bütçe kontrolü
    budget_ok = proc_tools["check_budget_compliance"].invoke(
        {"grand_total": 12960.0, "max_budget": 15000.0}
    )
    assert budget_ok["within_budget"] is True
    assert budget_ok["remaining_budget"] == 2040.0

    # E) Sipariş oluşturma ve sorgulama
    log_tools = {t.name: t for t in create_logistics_tools(seeded_repo, "tenant_alpha")}
    created = log_tools["create_purchase_order_tool"].invoke(
        {
            "product_id": "PRD-001",
            "supplier_id": "SUP-A1",
            "quantity": 100,
            "grand_total": 12960.0,
            "lead_time_days": 5,
            "currency": "TRY",
        }
    )
    assert created["tenant_id"] == "tenant_alpha"
    fetched = log_tools["get_order_status_tool"].invoke({"order_id": created["order_id"]})
    assert fetched["found"] is True
    assert fetched["status"] == "created"


# ------------------------------------------------------------------------------
# 6. LLM FACTORY HATA KONTROLÜ TESTİ
# ------------------------------------------------------------------------------
def test_llm_factory_raises_clear_error_when_api_key_missing() -> None:
    cfg = Settings(_env_file=None, llm_provider="gemini", gemini_api_key="your_gemini_api_key_here")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        get_llm(settings=cfg)
