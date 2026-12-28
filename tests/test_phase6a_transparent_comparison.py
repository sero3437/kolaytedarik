# ==============================================================================
# FAZ 6A TESTLERİ: ŞEFFAF TEKLİF KARŞILAŞTIRMA, CANLI YENİDEN KONTROL VE GEÇMİŞ
# Amaç: Kod değişikliklerinden önce beklenen davranışı doğrulayan testleri yazıp
# önce başarısız olduklarını görmek (TDD — Test Odaklı Geliştirme).
#
# Kapsam:
# 1) Elenen tekliflerde seçilen tedarikçinin değil, GERÇEK teslim süresinin
#    (ör. "Teslim süresi 18 gün, sınır 10 gün") yazılması ve daha ucuz elenen
#    tekliflerin açıkça işaretlenmesi.
# 2) Tüm teklifler elendiğinde (ör. AB-PRD-036 Kadro Boyası) karşılaştırma
#    tablosunun ve eleme gerekçelerinin kaybolmadan saklanması.
# 3) "En ucuz", "En hızlı", "En güvenilir" bayraklarının metin olarak üretilmesi,
#    yabancı para biriminin (USD) "En ucuz" seçilmemesi.
# 4) "Hesabı göster" maliyet dökümü ve sözleşme indirimi / indirimsizlik nedeni
#    (eşik sağlanmadı, yalnızca vade maddesi, sözleşme süresi doldu vb.).
# 5) Dashboard açılışında ve onay anında canlı yeniden hesaplama:
#    değişmediyse "Kontrol edildi", rakip daha ucuza indiyse uyarı + 409 engeli.
# 6) Alternatif tedarikçi seçiminin (override) çalışmaya devam etmesi ve
#    karar geçmişinde (history) karşılaştırma tablosunun saklanması.
# ==============================================================================

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from src.agents.procurement_agent import run_procurement_agent
from src.api.app import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.rag.embeddings import LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts
from src.rag.store import ChromaHybridContractStore
from src.schemas.models import (
    ContractClause,
    InventoryAnalysis,
    SupplierQuote,
)
from src.schemas.state import create_initial_state


def _future_date(days: int = 30) -> str:
    """Bugünden `days` gün sonrasını YYYY-MM-DD biçiminde döndürür."""
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _past_date(days: int = 30) -> str:
    """Bugünden `days` gün öncesini YYYY-MM-DD biçiminde döndürür."""
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def _login(client: TestClient, email: str, password: str = "1234") -> dict[str, str]:
    """Demo hesabıyla giriş yapıp Bearer token başlığını (header) döndürür."""
    resp = client.post(
        "/api/auth/login",
        json={"email": email, "password": password, "quick_login": False},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _make_client_and_runtime(tmp_path):
    """Her test için izole geçici SQLite ve ChromaDB kullanan FastAPI uygulaması üretir."""
    db_path = str(tmp_path / "phase6a.db")
    chroma_dir = str(tmp_path / "chroma6a")
    app = create_app(
        db_path=db_path,
        chroma_persist_dir=chroma_dir,
        demo_mode=True,
    )
    return TestClient(app), app.state.runtime


def test_6a_lead_time_elimination_uses_real_limit_and_flags_cheaper_eliminated():
    """Elenen teklifte seçilenin süresi (5 gün) değil, gerçek sınır (10 gün) yazılmalı."""
    repo = SQLiteRepository(":memory:")
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 150)
    product = repo.get_product("tenant_alpha", "PRD-001")
    all_quotes = repo.get_supplier_quotes("tenant_alpha", "PRD-001")
    eligible_quotes = [q for q in all_quotes if q.lead_time_days <= 10 and q.moq <= 150]

    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name=product.name,
        current_stock=product.current_stock,
        reorder_point=product.reorder_point,
        daily_burn_rate=10.0,
        days_until_stockout=5.0,
        recommended_quantity=150,
        urgency="critical",
        reasoning="Kritik stok.",
    )
    state["supplier_quotes"] = eligible_quotes
    state["contract_clauses"] = []
    state["retry_count"] = 0

    out = run_procurement_agent(state=state, repo=repo, llm=None)
    rec = out["recommendation"]
    assert rec is not None
    assert rec.max_lead_time_days == 10
    assert rec.unit_budget_limit == product.unit_budget_limit
    assert rec.max_total_budget == round(product.unit_budget_limit * 150 * 1.20, 2)
    assert rec.selection_rule and "en düşük toplam tutar" in rec.selection_rule.lower()
    assert "güvenilirlik" in rec.selection_rule.lower()

    sup_a3 = next(c for c in rec.compared_suppliers if c.supplier_id == "SUP-A3")
    assert sup_a3.status == "filtered_out"
    assert "Teslim süresi 18 gün, sınır 10 gün" in sup_a3.reason
    assert "en az 500 adet" in sup_a3.reason.lower()
    assert sup_a3.cheaper_than_selected is True
    assert "daha ucuz" in sup_a3.reason.lower()
    assert sup_a3.is_cheapest is True

    sup_a1 = next(c for c in rec.compared_suppliers if c.supplier_id == "SUP-A1")
    sup_a2 = next(c for c in rec.compared_suppliers if c.supplier_id == "SUP-A2")
    assert sup_a2.is_fastest is True
    # 5.0 gün stok tükenme süresine göre SUP-A1 (5 gün) yetişir, SUP-A3 (18 gün) yetişmez
    assert sup_a1.stock_arrives_in_time is True
    assert sup_a3.stock_arrives_in_time is False
    assert sup_a1.tax_rate == 20.0
    assert sup_a1.subtotal == round(sup_a1.unit_price * 150, 2)
    assert sup_a1.grand_total == round(sup_a1.net_total + sup_a1.tax_amount, 2)


def test_6a_usd_quote_never_marked_cheapest_and_all_badges_deterministic():
    """USD teklif TRY ile kıyaslanıp 'En ucuz' işaretlenmemelidir."""
    repo = SQLiteRepository(":memory:")
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    q_try = SupplierQuote(
        tenant_id="tenant_alpha",
        supplier_id="SUP-A1",
        supplier_name="Anadolu Çip",
        product_id="PRD-001",
        unit_price=120.0,
        currency="TRY",
        lead_time_days=5,
        moq=50,
        reliability_score=4.5,
        valid_until=_future_date(30),
    )
    q_usd = SupplierQuote(
        tenant_id="tenant_alpha",
        supplier_id="SUP-A2",
        supplier_name="Global Chip",
        product_id="PRD-001",
        unit_price=3.0,
        currency="USD",
        lead_time_days=2,
        moq=20,
        reliability_score=4.9,
        valid_until=_future_date(30),
    )
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=50,
        reorder_point=50,
        daily_burn_rate=10.0,
        days_until_stockout=5.0,
        recommended_quantity=150,
        urgency="critical",
        reasoning="Kritik.",
    )
    state["supplier_quotes"] = [q_try, q_usd]
    state["contract_clauses"] = []

    out = run_procurement_agent(state=state, repo=repo, llm=None)
    rec = out["recommendation"]
    by_id = {c.supplier_id: c for c in rec.compared_suppliers}
    # Repo içinde TRY 98 TL'lik SUP-A3 de kıyas tablosuna eklenir; USD teklif (SUP-A2) asla "En ucuz" olamaz.
    assert by_id["SUP-A3"].is_cheapest is True
    assert by_id["SUP-A1"].is_cheapest is False
    assert by_id["SUP-A2"].is_cheapest is False
    assert by_id["SUP-A2"].currency == "USD"
    assert by_id["SUP-A2"].is_fastest is True
    assert by_id["SUP-A2"].is_most_reliable is True


def test_6a_discount_note_explains_applied_threshold_payment_and_expired(tmp_path):
    """'Hesabı göster' için indirim uygulandı/eşik yetersiz/sadece vade/süresi doldu nedeni yazılmalı."""
    repo = SQLiteRepository(":memory:")
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=str(tmp_path / "chroma_disc"),
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )

    quotes = repo.get_supplier_quotes("tenant_alpha", "PRD-001")
    sup_a1 = next(q for q in quotes if q.supplier_id == "SUP-A1")
    sup_a2 = next(q for q in quotes if q.supplier_id == "SUP-A2")

    # SUP-A1: aktif indirim uygulanmalı (%10), SUP-A2: ödeme vadesi var ama indirim yok
    clauses = [
        ContractClause(
            tenant_id="tenant_alpha",
            contract_id="CNT-ALPHA-A1-2026",
            supplier_id="SUP-A1",
            clause_number="2",
            title="Toplu Alım İndirimi",
            summary="100 adet ve üzeri alımlarda %10 indirim uygulanır.",
            discount_rate=10.0,
            payment_terms_days=None,
            citation="alpha_anadolu_cip_2026.md#Madde-2",
            product_scope=["PRD-001"],
        ),
        ContractClause(
            tenant_id="tenant_alpha",
            contract_id="CNT-ALPHA-A2-2026",
            supplier_id="SUP-A2",
            clause_number="3",
            title="Ödeme Vadesi",
            summary="Fatura tarihinden itibaren 45 gün vadeli ödeme yapılır.",
            discount_rate=None,
            payment_terms_days=45,
            citation="alpha_hizli_elektronik_2026.md#Madde-3",
            product_scope=["all"],
        ),
    ]

    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=50,
        reorder_point=50,
        daily_burn_rate=10.0,
        days_until_stockout=5.0,
        recommended_quantity=150,
        urgency="critical",
        reasoning="Kritik.",
    )
    state["supplier_quotes"] = [sup_a1, sup_a2]
    state["contract_clauses"] = clauses

    out = run_procurement_agent(state=state, repo=repo, llm=None, store=store)
    by_id = {c.supplier_id: c for c in out["recommendation"].compared_suppliers}
    assert by_id["SUP-A1"].discount_rate == 10.0
    assert "alpha_anadolu_cip_2026.md#Madde-2" in by_id["SUP-A1"].contract_citations
    assert "alpha_anadolu_cip_2026.md#Madde-2" in (by_id["SUP-A1"].discount_note or "")
    assert "vade" in (by_id["SUP-A2"].discount_note or "").lower()
    assert "indirim" in (by_id["SUP-A2"].discount_note or "").lower()

    # Şimdi SUP-A1 için aktif indirim yok ama geçmiş (süresi dolmuş) sözleşme varken test edelim:
    # İndirim KESİNLİKLE %0 olmalı ve açıklamada "süresi doldu" bilgisi yer almalı.
    state["contract_clauses"] = []
    out_exp = run_procurement_agent(state=state, repo=repo, llm=None, store=store)
    by_id_exp = {c.supplier_id: c for c in out_exp["recommendation"].compared_suppliers}
    assert by_id_exp["SUP-A1"].discount_rate == 0.0
    assert "süresi dol" in (by_id_exp["SUP-A1"].discount_note or "").lower()


def test_6a_all_quotes_eliminated_keeps_comparison_snapshot_and_reasons(tmp_path):
    """Tüm teklifler elendiğinde (teslim süresi veya bütçe) karşılaştırma tablosu korunmalıdır."""
    repo = SQLiteRepository(":memory:")
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    # Round 1: supplier_quotes boş (ikisi de teslim süresi/MOQ nedeniyle elenmiş)
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=50,
        reorder_point=50,
        daily_burn_rate=10.0,
        days_until_stockout=5.0,
        recommended_quantity=150,
        urgency="critical",
        reasoning="Kritik.",
    )
    state["supplier_quotes"] = []
    state["retry_count"] = 0

    out_empty = run_procurement_agent(state=state, repo=repo, llm=None)
    assert out_empty["recommendation"] is None
    snap_empty = out_empty.get("comparison_snapshot")
    assert snap_empty is not None
    assert snap_empty["max_lead_time_days"] == 10
    assert len(snap_empty["compared_suppliers"]) == 3
    sup_a3 = next(c for c in snap_empty["compared_suppliers"] if c["supplier_id"] == "SUP-A3")
    assert "Teslim süresi 18 gün, sınır 10 gün" in sup_a3["reason"]

    # Round 3: bütçe aşımı senaryosu — unit_price 200 TL > bütçe 150 TL
    expensive_quotes = [
        SupplierQuote(
            tenant_id="tenant_alpha",
            supplier_id="SUP-A1",
            supplier_name="Anadolu Çip",
            product_id="PRD-001",
            unit_price=200.0,
            currency="TRY",
            lead_time_days=5,
            moq=20,
            reliability_score=4.5,
            valid_until=_future_date(30),
        ),
        SupplierQuote(
            tenant_id="tenant_alpha",
            supplier_id="SUP-A2",
            supplier_name="Hızlı Elektronik",
            product_id="PRD-001",
            unit_price=215.0,
            currency="TRY",
            lead_time_days=16,
            moq=20,
            reliability_score=4.8,
            valid_until=_future_date(30),
        ),
    ]
    state["supplier_quotes"] = expensive_quotes
    state["retry_count"] = 2
    out_budget = run_procurement_agent(state=state, repo=repo, llm=None)
    assert out_budget["recommendation"] is None
    snap_budget = out_budget.get("comparison_snapshot")
    assert snap_budget is not None
    assert snap_budget["max_lead_time_days"] == 30
    assert snap_budget["max_total_budget"] == round(150.0 * 150 * 1.20, 2)
    assert all(c["status"] == "over_budget" for c in snap_budget["compared_suppliers"][:2])


def test_6a_dashboard_live_recheck_and_approval_blocks_when_competitor_improves(tmp_path):
    """Dashboard açılışında 'Kontrol edildi' görünmeli; rakip teklif iyileşirse uyarı + 409 engeli gelmeli."""
    client, runtime = _make_client_and_runtime(tmp_path)
    op_hdr = _login(client, "alpha.operator@example.com")
    app_hdr = _login(client, "alpha.approver@example.com")

    runtime.repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    start_resp = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "PRD-001", "use_live_llm": False},
    )
    assert start_resp.status_code == 200, start_resp.text
    thread_id = start_resp.json()["thread_id"]
    orig_rec = start_resp.json()["recommendation"]
    assert orig_rec["selected_supplier_id"] == "SUP-A1"

    # 1) Değişiklik yokken dashboard "Kontrol edildi" döndürmeli
    dash_ok = client.get("/api/tenants/tenant_alpha/dashboard", headers=app_hdr)
    assert dash_ok.status_code == 200, dash_ok.text
    sess_ok = next(s for s in dash_ok.json()["sessions"] if s["thread_id"] == thread_id)
    assert sess_ok["verification_status"] == "verified"
    assert "Kontrol edildi" in sess_ok["verification_message"]

    # 2) Rakip SUP-A2 fiyatını 80 TL'ye düşürsün -> artık en iyi uygun teklif SUP-A1 değil!
    with runtime.repo._lock:
        conn = runtime.repo._connect()
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = ? WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = 'SUP-A2'",
            (80.0,),
        )
        conn.commit()
        conn.close()

    dash_stale = client.get("/api/tenants/tenant_alpha/dashboard", headers=app_hdr)
    assert dash_stale.status_code == 200, dash_stale.text
    sess_stale = next(s for s in dash_stale.json()["sessions"] if s["thread_id"] == thread_id)
    assert sess_stale["verification_status"] == "outdated"
    assert "SUP-A2" in sess_stale["verification_message"] or "Hızlı" in sess_stale["verification_message"]

    # 3) Eski öneriyle normal onay denemesi 409 dönmeli, sipariş oluşturmamalı, talebi kapatmalı
    approve_resp = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A1",
            "expected_grand_total": orig_rec["cost_breakdown"]["grand_total"],
        },
    )
    assert approve_resp.status_code == 409, approve_resp.text
    assert runtime.repo.get_purchase_order_by_thread("tenant_alpha", thread_id) is None
    closed = runtime.repo.get_workflow_session(thread_id)
    assert closed["status"] == "cancelled"


def test_6a_override_works_and_history_keeps_comparison_snapshot(tmp_path):
    """Alternatif tedarikçi seçimi çalışmalı ve karar geçmişinde karşılaştırma tablosu saklanmalı."""
    client, runtime = _make_client_and_runtime(tmp_path)
    op_hdr = _login(client, "alpha.operator@example.com")
    app_hdr = _login(client, "alpha.approver@example.com")

    runtime.repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    start_resp = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "PRD-001", "use_live_llm": False},
    )
    assert start_resp.status_code == 200, start_resp.text
    thread_id = start_resp.json()["thread_id"]
    orig_rec = start_resp.json()["recommendation"]
    alt = next(c for c in orig_rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")

    approve_resp = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Stok yetişsin diye hızlı tedarikçi seçildi.",
            "comment": "Stok yetişsin diye hızlı tedarikçi seçildi.",
            "expected_grand_total": alt["grand_total"],
        },
    )
    assert approve_resp.status_code == 200, approve_resp.text

    hist_resp = client.get("/api/tenants/tenant_alpha/history", headers=app_hdr)
    assert hist_resp.status_code == 200, hist_resp.text
    events = hist_resp.json()["events"]
    approved_ev = next(e for e in events if e["action"] == "workflow_approved")
    changed_ev = next(e for e in events if e["action"] == "supplier_changed")

    for ev in (approved_ev, changed_ev):
        snap = ev["details"].get("comparison_snapshot")
        assert snap is not None
        assert snap["quantity"] == orig_rec["quantity"]
        assert snap["max_lead_time_days"] == 10
        assert len(snap["compared_suppliers"]) == 3


def test_6a_failed_start_api_persists_comparison_snapshot_and_history(tmp_path):
    """API üzerinden tüm teklifler elendiğinde failed oturum ve history kaydı karşılaştırma tablosu tutmalı."""
    client, runtime = _make_client_and_runtime(tmp_path)
    op_hdr = _login(client, "alpha.operator@example.com")
    app_hdr = _login(client, "alpha.approver@example.com")

    runtime.repo.consume_product_stock("tenant_alpha", "PRD-001", 150)
    # Tüm tekliflerin fiyatını bütçenin (150 TL) üstüne çıkar
    with runtime.repo._lock:
        conn = runtime.repo._connect()
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = 500.0 WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001'",
        )
        conn.commit()
        conn.close()

    start_resp = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "PRD-001", "use_live_llm": False},
    )
    assert start_resp.status_code == 200, start_resp.text
    body = start_resp.json()
    assert body["status"] == "failed"
    assert body.get("comparison_snapshot") is not None
    assert len(body["comparison_snapshot"]["compared_suppliers"]) == 3

    hist_resp = client.get("/api/tenants/tenant_alpha/history", headers=app_hdr)
    assert hist_resp.status_code == 200, hist_resp.text
    failed_ev = next(e for e in hist_resp.json()["events"] if e["action"] == "workflow_failed")
    assert failed_ev["details"].get("comparison_snapshot") is not None


def test_6a_discount_threshold_not_met_note():
    """Aktif sözleşmede yüksek adet eşiği (250+) varsa 150 adetlik siparişte gerekçe açık yazılmalı."""
    repo = SQLiteRepository(":memory:")
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 150)
    sup_a1 = next(q for q in repo.get_supplier_quotes("tenant_alpha", "PRD-001") if q.supplier_id == "SUP-A1")

    clauses = [
        ContractClause(
            tenant_id="tenant_alpha",
            contract_id="CNT-ALPHA-A1-2026",
            supplier_id="SUP-A1",
            clause_number="2",
            title="Toplu Alım İndirimi",
            summary="250 adet ve üzeri alımlarda %12 indirim uygulanır.",
            discount_rate=0.0,
            payment_terms_days=None,
            citation="alpha_anadolu_cip_2026.md#Madde-2",
            product_scope=["PRD-001"],
        )
    ]
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=50,
        reorder_point=50,
        daily_burn_rate=10.0,
        days_until_stockout=5.0,
        recommended_quantity=150,
        urgency="critical",
        reasoning="Kritik.",
    )
    state["supplier_quotes"] = [sup_a1]
    state["contract_clauses"] = clauses

    out = run_procurement_agent(state=state, repo=repo, llm=None)
    item = next(c for c in out["recommendation"].compared_suppliers if c.supplier_id == "SUP-A1")
    assert item.discount_rate == 0.0
    assert "250" in (item.discount_note or "")
    assert "150" in (item.discount_note or "")


def test_6a_competitor_becomes_eligible_marks_outdated_and_blocks(tmp_path):
    """Ön elemede elenmiş ucuz rakip (SUP-A3) sonradan uygun hale gelirse uyarı + 409 engeli çalışmalı."""
    client, runtime = _make_client_and_runtime(tmp_path)
    op_hdr = _login(client, "alpha.operator@example.com")
    app_hdr = _login(client, "alpha.approver@example.com")
    runtime.repo.consume_product_stock("tenant_alpha", "PRD-001", 150)

    start_resp = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "PRD-001", "use_live_llm": False},
    )
    assert start_resp.status_code == 200, start_resp.text
    thread_id = start_resp.json()["thread_id"]
    orig_rec = start_resp.json()["recommendation"]
    assert orig_rec["selected_supplier_id"] == "SUP-A1"

    with runtime.repo._lock:
        conn = runtime.repo._connect()
        conn.execute(
            "UPDATE supplier_quotes SET moq = 50, lead_time_days = 5 WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = 'SUP-A3'",
        )
        conn.commit()
        conn.close()

    dash = client.get("/api/tenants/tenant_alpha/dashboard", headers=app_hdr)
    assert dash.status_code == 200, dash.text
    sess = next(s for s in dash.json()["sessions"] if s["thread_id"] == thread_id)
    assert sess["verification_status"] == "outdated"
    assert "UcuzParça İthalat" in sess["verification_message"]

    approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A1",
            "expected_grand_total": orig_rec["cost_breakdown"]["grand_total"],
        },
    )
    assert approve.status_code == 409, approve.text
    assert runtime.repo.get_purchase_order_by_thread("tenant_alpha", thread_id) is None

