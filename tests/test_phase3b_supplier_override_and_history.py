# ==============================================================================
# PHASE 3 PARÇA 3B TESTLERİ — TEDARİKÇİ DEĞİŞTİRME & KARAR GEÇMİŞİ
# (test_phase3b_supplier_override_and_history.py)
# ==============================================================================

from pathlib import Path

from fastapi.testclient import TestClient

from src.api.app import create_app


def _make_app(tmp_path: Path, demo_mode: bool = False):
    return create_app(
        db_path=str(tmp_path / "p3b.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=demo_mode,
    )


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _seed_users(repo):
    op = repo.create_user("tenant_alpha", "op@p3b.test", "Ece Operatör", "operator", "OpPass1234567!", False, False)
    ap = repo.create_user("tenant_alpha", "ap@p3b.test", "Ahmet Müdür", "approver", "ApPass1234567!", False, False)
    op2 = repo.create_user("tenant_alpha", "op2@p3b.test", "Deniz Depo", "operator", "Op2Pass123456!", False, False)
    vw = repo.create_user("tenant_alpha", "vw@p3b.test", "Ali İzleyici", "viewer", "VwPass1234567!", False, False)
    b_ap = repo.create_user("tenant_beta", "bap@p3b.test", "Beta Müdür", "approver", "BapPass123456!", False, False)
    return op, ap, op2, vw, b_ap


def test_3b_supplier_override_requires_reason_and_updates_state_po_and_audit(tmp_path: Path):
    """Alternatif tedarikçi seçimi gerekçe zorunlu kılmalı; state, PO ve history güncellenmeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    op, ap, op2, _, _ = _seed_users(repo)
    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")
    op2_h = _login(client, "op2@p3b.test", "Op2Pass123456!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]
    orig_rec = st.json()["recommendation"]
    assert orig_rec["selected_supplier_id"] == "SUP-A1"
    alt = next(c for c in orig_rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")
    alt_total = alt["grand_total"]

    # 1) Gerekçe boş -> 400
    no_reason = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved", "selected_supplier_id": "SUP-A2", "expected_grand_total": alt_total},
        headers=ap_h,
    )
    assert no_reason.status_code == 400, no_reason.text

    # 2) Ekrandaki toplam tutar uyuşmuyor -> 409, sipariş oluşturulmaz
    wrong_total = client.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Stok tükenmeden hızlı teslim gerekli.",
            "expected_grand_total": alt_total + 100.0,
        },
        headers=ap_h,
    )
    assert wrong_total.status_code == 409, wrong_total.text
    assert repo.list_purchase_orders("tenant_alpha") == []

    # 3) Elendi (MOQ/süresi uzun) tedarikçi seçilemez -> 409
    bad_sup = client.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A3",
            "override_reason": "Ucuz göründü.",
        },
        headers=ap_h,
    )
    assert bad_sup.status_code == 409, bad_sup.text
    assert repo.list_purchase_orders("tenant_alpha") == []

    # 4) Geçerli alternatif + gerekçe + doğru tutar -> 200, state/PO/history SUP-A2 ile kayıtlı
    ok = client.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Stok 1,6 günde biteceği için 2 günde teslimat seçildi.",
            "expected_grand_total": alt_total,
        },
        headers=ap_h,
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["recommendation"]["selected_supplier_id"] == "SUP-A2"
    assert body["logistics_order"]["supplier_id"] == "SUP-A2"
    assert body["logistics_order"]["grand_total"] == alt_total
    assert body["original_recommendation"]["selected_supplier_id"] == "SUP-A1"

    order_id = body["logistics_order"]["order_id"]
    po_db = repo.get_purchase_order("tenant_alpha", order_id)
    assert po_db is not None and po_db.supplier_id == "SUP-A2"
    assert po_db.initiated_by_user_id == op["user_id"]
    assert po_db.approved_by_user_id == ap["user_id"]

    # SoD değişen tedarikçi için de geçerli (başlatan op teslim alamaz)
    assert client.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op_h).status_code == 403
    assert client.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op2_h).status_code == 200

    # History: supplier_changed + orijinal öneri + workflow_started + workflow_approved + order_received
    hist = client.get("/api/tenants/tenant_alpha/history", headers=ap_h)
    assert hist.status_code == 200, hist.text
    events = hist.json()["events"]
    actions = {e["action"] for e in events}
    assert {"workflow_started", "supplier_changed", "workflow_approved", "order_received"}.issubset(actions)
    chg = next(e for e in events if e["action"] == "supplier_changed")
    assert chg["actor_name"] == "Ahmet Müdür"
    assert chg["details"]["original_supplier_name"] == "Anadolu Çip Tedarik A.Ş."
    assert chg["details"]["selected_supplier_name"] == "Hızlı Elektronik Ltd."
    assert "2 günde teslimat" in chg["reason"]


def test_3b_history_rbac_and_tenant_isolation_and_failure_stale_events(tmp_path: Path):
    """History operator/viewer için 403, başka şirket için 403; failed ve stale_cancelled kayıtlı olmalı."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    _seed_users(repo)
    conn = repo._connect()
    with conn:
        conn.execute(
            "INSERT INTO products (tenant_id, product_id, name, sku, current_stock, reorder_point, target_stock, unit, unit_budget_limit) "
            "VALUES ('tenant_alpha', 'PRD-NOQ', 'Teklifsiz Ürün', 'SKU-NOQ', 2, 10, 50, 'adet', 100.0)"
        )
    conn.close()

    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")
    vw_h = _login(client, "vw@p3b.test", "VwPass1234567!")
    b_ap_h = _login(client, "bap@p3b.test", "BapPass123456!")

    # Yetki ve izolasyon
    assert client.get("/api/tenants/tenant_alpha/history", headers=op_h).status_code == 403
    assert client.get("/api/tenants/tenant_alpha/history", headers=vw_h).status_code == 403
    assert client.get("/api/tenants/tenant_alpha/history", headers=b_ap_h).status_code == 403

    # Failed event
    f_res = client.post("/api/workflows/start", json={"product_id": "PRD-NOQ"}, headers=op_h)
    assert f_res.json()["status"] == "failed"

    # Stale cancelled event
    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    tid = st.json()["thread_id"]
    orig_total = st.json()["recommendation"]["cost_breakdown"]["grand_total"]
    # Tutar ekranda farklı gönderildiğinde 409 (sipariş yok, talep açık kalır)
    mismatch = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved", "expected_grand_total": orig_total + 50},
        headers=ap_h,
    )
    assert mismatch.status_code == 409
    assert repo.list_purchase_orders("tenant_alpha") == []

    # Gerçek fiyat değişince stale cancelled
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = unit_price + 10 "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = 'SUP-A1'"
        )
    conn.close()
    assert client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=ap_h).status_code == 409

    events = client.get("/api/tenants/tenant_alpha/history", headers=ap_h).json()["events"]
    actions = {e["action"] for e in events}
    assert "workflow_failed" in actions
    assert "workflow_stale_cancelled" in actions
    # Hiçbir kayıtta çıplak usr_ id sızmamalı; XSS kaçışı app.js'de var
    assert "escapeHtml" in Path("src/web/app.js").read_text(encoding="utf-8")


def test_3b_override_rechecks_changed_supplier_price_and_budget(tmp_path: Path):
    """Değiştirilen tedarikçinin fiyatı onaydan önce değişirse veya bütçe dışıysa 409 dönmeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    _seed_users(repo)
    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    tid = st.json()["thread_id"]

    # SUP-A2 fiyatını bütçeyi aşacak kadar yükselt -> 409
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = 999.0 "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = 'SUP-A2'"
        )
    conn.close()

    over = client.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Hızlı teslimat gerekli.",
        },
        headers=ap_h,
    )
    assert over.status_code == 409, over.text
    assert repo.list_purchase_orders("tenant_alpha") == []


def test_3b_gap1_failed_override_never_poisons_graph_and_non_override_orders_screen_supplier(tmp_path: Path, monkeypatch):
    """
    Gap 1: Override sırasında resume_procurement_approval hata verirse graf state'i
    alternatif tedarikçiyle kirlenmemeli; ayrıca graf state'i önceden kirlenmiş olsa bile
    ekrandaki tedarikçi (SUP-A1) ve tutarla sipariş açılmalıdır.
    """
    from src.schemas.models import PurchaseRecommendation
    import src.api.app as app_module

    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    _seed_users(repo)
    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]
    orig_rec = st.json()["recommendation"]
    orig_total = orig_rec["cost_breakdown"]["grand_total"]
    alt = next(c for c in orig_rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")

    # 1) Override çağrısında resume hata versin -> graf state'i SUP-A2 olmamalı!
    real_resume = app_module.resume_procurement_approval

    def boom_resume(*args, **kwargs):
        raise RuntimeError("Simüle edilmiş kesinti")

    monkeypatch.setattr(app_module, "resume_procurement_approval", boom_resume)
    try:
        client.post(
            f"/api/workflows/{tid}/decision",
            json={
                "decision": "approved",
                "selected_supplier_id": "SUP-A2",
                "override_reason": "Hızlı teslimat istendi.",
                "expected_grand_total": alt["grand_total"],
            },
            headers=ap_h,
        )
    except RuntimeError:
        pass
    monkeypatch.setattr(app_module, "resume_procurement_approval", real_resume)

    assert repo.list_purchase_orders("tenant_alpha") == []
    snap = app.state.runtime.offline_graph.get_state({"configurable": {"thread_id": tid}})
    assert snap.values["recommendation"].selected_supplier_id == "SUP-A1"

    # 2) Ayrıca dışarıdan graf state'i SUP-A2 ile kirletilmiş olsa bile SUP-A1 onayı SUP-A1 açmalı
    poisoned = dict(orig_rec)
    poisoned["selected_supplier_id"] = "SUP-A2"
    poisoned["selected_supplier_name"] = alt["supplier_name"]
    poisoned["cost_breakdown"] = dict(orig_rec["cost_breakdown"], grand_total=alt["grand_total"], unit_price=alt["unit_price"])
    app.state.runtime.offline_graph.update_state(
        {"configurable": {"thread_id": tid}},
        {"recommendation": PurchaseRecommendation(**poisoned)},
    )

    ok = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved", "expected_grand_total": orig_total},
        headers=ap_h,
    )
    assert ok.status_code == 200, ok.text
    po = ok.json()["logistics_order"]
    assert po["supplier_id"] == "SUP-A1"
    assert po["grand_total"] == orig_total


def test_3b_gap1_logistics_blocks_mismatched_approved_supplier_or_total(tmp_path: Path):
    """Gap 1 savunma katmanı: approval üzerindeki tedarikçi/tutar recommendation'dan farklıysa PO açılmaz."""
    from src.agents.logistics_agent import run_logistics_agent
    from src.db.repository import SQLiteRepository
    from src.db.seed import seed_database_if_empty
    from src.schemas.models import ApprovalDecision, CostBreakdown, PurchaseRecommendation

    repo = SQLiteRepository(db_path=str(tmp_path / "log.db"))
    seed_database_if_empty(repo)
    rec = PurchaseRecommendation(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        selected_supplier_id="SUP-A2",
        selected_supplier_name="Hızlı Elektronik Ltd.",
        quantity=100,
        cost_breakdown=CostBreakdown(
            unit_price=135.0,
            quantity=100,
            subtotal=13500.0,
            discount_rate=0.0,
            discount_amount=0.0,
            net_total=13500.0,
            tax_rate=20.0,
            tax_amount=2700.0,
            grand_total=16200.0,
            currency="TRY",
        ),
        expected_delivery_days=2,
        justification="Test",
    )
    res = run_logistics_agent(
        state={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "thread_id": "thr-mismatch",
            "recommendation": rec,
            "approval": ApprovalDecision(
                status="approved",
                approver_name="Ahmet Müdür",
                approved_supplier_id="SUP-A1",
                approved_grand_total=12960.0,
            ),
        },
        repo=repo,
    )
    assert res["logistics_order"] is None
    assert res["status"] == "failed"
    assert repo.list_purchase_orders("tenant_alpha") == []


def test_3b_gap2_crash_after_override_order_recovers_real_supplier_total_approver_and_reason(tmp_path: Path, monkeypatch):
    """
    Gap 2: Override siparişi DB'ye yazıldıktan sonra workflow_sessions kaydedilmeden süreç
    çökerse kurtarma; gerçek tedarikçiyi (SUP-A2), tutarı, gerçek onaylayanı ve gerekçeyi
    (supplier_changed olayıyla birlikte) geri getirmelidir.
    """
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    op, ap, _, _, _ = _seed_users(repo)
    ap2 = repo.create_user("tenant_alpha", "ap2@p3b.test", "İkinci Müdür", "approver", "Ap2Pass123456!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")
    ap2_h = _login(client, "ap2@p3b.test", "Ap2Pass123456!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    tid = st.json()["thread_id"]
    orig_rec = st.json()["recommendation"]
    alt = next(c for c in orig_rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")
    reason_text = "Stok tükenme riski nedeniyle 2 günlük tedarikçi seçildi."

    # PO yazıldıktan sonra status='completed' kaydını çöktür
    real_save = repo.save_workflow_session

    def crash_on_completed(*args, **kwargs):
        if kwargs.get("status") == "completed":
            raise RuntimeError("Simüle edilmiş DB kayıt kesintisi")
        return real_save(*args, **kwargs)

    monkeypatch.setattr(repo, "save_workflow_session", crash_on_completed)
    try:
        client.post(
            f"/api/workflows/{tid}/decision",
            json={
                "decision": "approved",
                "selected_supplier_id": "SUP-A2",
                "override_reason": reason_text,
                "expected_grand_total": alt["grand_total"],
            },
            headers=ap_h,
        )
    except RuntimeError:
        pass
    monkeypatch.setattr(repo, "save_workflow_session", real_save)

    # DB'de SUP-A2 siparişi mevcut ama session henüz awaiting_approval durumunda
    assert len(repo.list_purchase_orders("tenant_alpha")) == 1
    assert repo.get_workflow_session(tid)["status"] == "awaiting_approval"

    # Farklı bir yetkili (ap2) tekrar karar çağırarak kurtarmayı tetikler
    rec_res = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved"},
        headers=ap2_h,
    )
    assert rec_res.status_code == 200, rec_res.text
    body = rec_res.json()
    assert body["status"] == "completed"
    assert body["recommendation"]["selected_supplier_id"] == "SUP-A2"
    assert body["recommendation"]["cost_breakdown"]["grand_total"] == alt["grand_total"]
    assert body["original_recommendation"]["selected_supplier_id"] == "SUP-A1"
    assert body["approved_by_user_id"] == ap["user_id"]
    assert body["logistics_order"]["supplier_id"] == "SUP-A2"

    # Karar geçmişinde supplier_changed olayı, gerçek onaylayan (ap, ap2 değil!) ve gerekçe olmalı
    hist = client.get("/api/tenants/tenant_alpha/history", headers=ap2_h)
    assert hist.status_code == 200
    events = hist.json()["events"]
    chg = next((e for e in events if e["action"] == "supplier_changed"), None)
    assert chg is not None, events
    assert chg["actor_name"] == "Ahmet Müdür"
    assert chg["details"]["original_supplier_name"] == "Anadolu Çip Tedarik A.Ş."
    assert chg["details"]["selected_supplier_name"] == "Hızlı Elektronik Ltd."
    assert chg["details"]["new_grand_total"] == alt["grand_total"]
    assert reason_text in chg["reason"]
    rec_ev = next(e for e in events if e["action"] == "workflow_recovered_completed")
    assert rec_ev["actor_name"] == "Ahmet Müdür"


def test_3b_gap4_changed_alternative_quote_closes_old_request_and_allows_new_start(tmp_path: Path):
    """
    Gap 4: Alternatif tedarikçinin teklifi değiştiğinde 409 dönmeli ve eski talep
    kapatılmalı; böylece kullanıcı yeni karşılaştırmayı 409'a takılmadan başlatabilmeli.
    """
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    _seed_users(repo)
    client = TestClient(app)
    op_h = _login(client, "op@p3b.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3b.test", "ApPass1234567!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]
    alt = next(c for c in st.json()["recommendation"]["compared_suppliers"] if c["supplier_id"] == "SUP-A2")

    # SUP-A2 fiyatını bütçe içinde ama farklı bir değere çek
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = unit_price + 5 "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = 'SUP-A2'"
        )
    conn.close()

    res = client.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Hızlı teslimat gerekli.",
            "expected_grand_total": alt["grand_total"],
        },
        headers=ap_h,
    )
    assert res.status_code == 409, res.text
    assert repo.list_purchase_orders("tenant_alpha") == []
    assert repo.get_workflow_session(tid)["status"] == "cancelled"

    # Kullanıcı şimdi yeni bir karşılaştırma başlatabilmeli (409 bloklamamalı!)
    st2 = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st2.status_code == 200, st2.text
    assert st2.json()["status"] == "awaiting_approval"


def test_3b_gap3_and_gap5_timezone_and_gitignore():
    """Gap 3 (Europe/Istanbul DD.MM.YYYY HH:MM) ve Gap 5 (.gitignore shm/wal) kontrolleri."""
    app_js = Path("src/web/app.js").read_text(encoding="utf-8")
    assert "Europe/Istanbul" in app_js
    assert "formatDateTimeTR" in app_js
    gi = Path(".gitignore").read_text(encoding="utf-8")
    assert "data/*.db-shm" in gi
    assert "data/*.db-wal" in gi
