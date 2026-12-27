# ==============================================================================
# PHASE 3 PART 3A TESTLERİ — SADE TÜRKÇE SUNUCU KURALLARI VE RED GEREKÇESİ
# (test_phase3a_manager_ui_and_rules.py)
# ==============================================================================

from pathlib import Path

from fastapi.testclient import TestClient

from src.api.app import create_app


def _make_app(tmp_path: Path, demo_mode: bool = False):
    return create_app(
        db_path=str(tmp_path / "p3a.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=demo_mode,
    )


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_3a_reject_requires_non_empty_reason_on_server(tmp_path: Path):
    """Reddetme (rejected) işleminde boş/whitespace gerekçe sunucu tarafından 400 ile reddedilmeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op@p3a.test", "Op User", "operator", "OpPass1234567!", False, False)
    repo.create_user("tenant_alpha", "ap@p3a.test", "Ap User", "approver", "ApPass1234567!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@p3a.test", "OpPass1234567!")
    ap_h = _login(client, "ap@p3a.test", "ApPass1234567!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]

    # Gerekçesiz red -> 400
    r_none = client.post(f"/api/workflows/{tid}/decision", json={"decision": "rejected"}, headers=ap_h)
    assert r_none.status_code == 400, f"Gerekçesiz red 400 dönmeliydi: {r_none.status_code} ({r_none.text})"

    r_blank = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "rejected", "comment": "   "},
        headers=ap_h,
    )
    assert r_blank.status_code == 400

    # Kısa yazılı gerekçe ile red -> 200
    r_ok = client.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "rejected", "comment": "Bu hafta bütçe donduruldu."},
        headers=ap_h,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "rejected"


def test_3a_dashboard_marks_operator_own_requests_and_includes_product_name(tmp_path: Path):
    """Dashboard oturumları gerçek product_name ve is_mine (kendi talebim) alanını döndürmeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op1@p3a.test", "Op Bir", "operator", "OpBirPass1234!", False, False)
    repo.create_user("tenant_alpha", "op2@p3a.test", "Op İki", "operator", "OpIkiPass1234!", False, False)
    client = TestClient(app)
    op1_h = _login(client, "op1@p3a.test", "OpBirPass1234!")
    op2_h = _login(client, "op2@p3a.test", "OpIkiPass1234!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op1_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]

    d1 = client.get("/api/tenants/tenant_alpha/dashboard", headers=op1_h).json()
    d2 = client.get("/api/tenants/tenant_alpha/dashboard", headers=op2_h).json()
    s1 = next(s for s in d1["sessions"] if s["thread_id"] == tid)
    s2 = next(s for s in d2["sessions"] if s["thread_id"] == tid)

    assert s1["is_mine"] is True
    assert s2["is_mine"] is False
    assert s1["product_name"] == "Endüstriyel Mikrodenetleyici MCU-32"


def test_3a_server_messages_use_plain_turkish_without_technical_jargon(tmp_path: Path):
    """Sunucu hata/öneri mesajlarında RBAC, Cross-Tenant, SoD, HITL, RAG, thread_id gibi jargon olmamalı."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op@j.test", "J Op", "operator", "JOpPass123456!", False, False)
    repo.create_user("tenant_alpha", "ap@j.test", "J Ap", "approver", "JApPass123456!", False, False)
    repo.create_user("tenant_alpha", "vw@j.test", "J Vw", "viewer", "JVwPass123456!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@j.test", "JOpPass123456!")
    ap_h = _login(client, "ap@j.test", "JApPass123456!")
    vw_h = _login(client, "vw@j.test", "JVwPass123456!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    body = st.json()
    rec = body["recommendation"]

    forbidden_terms = ("RBAC", "Cross-Tenant", "SoD", "HITL", "thread_id", "Ajan Önerisi", "MOQ=")
    for term in forbidden_terms:
        assert term not in rec["justification"], f"Öneri gerekçesinde teknik terim bulundu: {term}"
        for item in rec["compared_suppliers"]:
            assert term not in item["reason"], f"Karşılaştırma gerekçesinde teknik terim bulundu: {term}"

    # Viewer yetki hatası 403 dönmeli (eski test_step6/7 'RBAC' metnini koruduğu için UI katmanında sadeleştirilir)
    err_vw = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=vw_h)
    assert err_vw.status_code == 403
    assert "humanizeErrorMessage" in Path("src/web/app.js").read_text(encoding="utf-8")

    # Onaylayan kendi talebini onaylamaya kalkınca sade Türkçe olmalı
    st_ap = client.post("/api/workflows/start", json={"product_id": "PRD-002"}, headers=ap_h)
    if st_ap.status_code == 200 and st_ap.json()["status"] == "awaiting_approval":
        err_sod = client.post(
            f"/api/workflows/{st_ap.json()['thread_id']}/decision",
            json={"decision": "approved"},
            headers=ap_h,
        )
        assert err_sod.status_code == 403
        assert "SoD" not in err_sod.json()["detail"]

    # Çift başlatma 409 mesajında thread_id olmamalı
    dup = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert dup.status_code == 409
    assert "thread_id" not in dup.json()["detail"]


def test_3a_ui_has_plain_turkish_manager_card_and_admin_only_tech_details():
    """HTML ve JS içinde onay kartı, onay penceresi, boş durum ve kapalı Teknik Detaylar bölümü bulunmalı."""
    html = Path("src/web/index.html").read_text(encoding="utf-8")
    js = Path("src/web/app.js").read_text(encoding="utf-8")

    assert "Onayınızı bekleyen siparişler" in html
    assert 'id="confirmDecisionModal"' in html
    assert 'id="adminTechDetails"' in html
    assert "formatMoneyTR" in js
    assert "Bilinmiyor" in js
    assert "Reddedilirse" in js
    assert "Tasarruf" in js


# ==============================================================================
# BAĞIMSIZ TARAYICI İNCELEMESİ EKSİKLERİ — GAP 1, 2, 3 TESTLERİ
# ==============================================================================
def test_3a_gap1_failed_request_includes_plain_turkish_reason(tmp_path: Path):
    """Tedarikçisiz, süresi dolmuş veya bütçe dışı ürünler sade Türkçe gerçek failure_reason döndürmeli."""
    from datetime import datetime, timedelta, timezone

    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op@g1p3.test", "G1 Op", "operator", "G1OpPass123456!", False, False)
    repo.create_user("tenant_alpha", "ap@g1p3.test", "G1 Ap", "approver", "G1ApPass123456!", False, False)

    past = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
    future = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
    conn = repo._connect()
    with conn:
        # 1) Teklif yok
        conn.execute(
            "INSERT INTO products (tenant_id, product_id, name, sku, current_stock, reorder_point, target_stock, unit, unit_budget_limit) "
            "VALUES ('tenant_alpha', 'PRD-NOQ', 'Teklifsiz Ürün', 'SKU-NOQ', 2, 10, 50, 'adet', 100.0)"
        )
        # 2) Tüm tekliflerin tarihi dolmuş
        conn.execute(
            "INSERT INTO products (tenant_id, product_id, name, sku, current_stock, reorder_point, target_stock, unit, unit_budget_limit) "
            "VALUES ('tenant_alpha', 'PRD-EXP', 'Süresi Dolmuş Teklifli Ürün', 'SKU-EXP', 2, 10, 50, 'adet', 100.0)"
        )
        conn.execute(
            "INSERT INTO supplier_quotes (tenant_id, supplier_id, product_id, unit_price, currency, lead_time_days, moq, valid_until) "
            "VALUES ('tenant_alpha', 'SUP-A1', 'PRD-EXP', 80.0, 'TRY', 5, 10, ?)",
            (past,),
        )
        # 3) Tüm teklifler bütçe dışı
        conn.execute(
            "INSERT INTO products (tenant_id, product_id, name, sku, current_stock, reorder_point, target_stock, unit, unit_budget_limit) "
            "VALUES ('tenant_alpha', 'PRD-OB', 'Bütçe Dışı Ürün', 'SKU-OB', 2, 10, 50, 'adet', 50.0)"
        )
        conn.execute(
            "INSERT INTO supplier_quotes (tenant_id, supplier_id, product_id, unit_price, currency, lead_time_days, moq, valid_until) "
            "VALUES ('tenant_alpha', 'SUP-A1', 'PRD-OB', 500.0, 'TRY', 5, 10, ?)",
            (future,),
        )
    conn.close()

    client = TestClient(app)
    op_h = _login(client, "op@g1p3.test", "G1OpPass123456!")
    ap_h = _login(client, "ap@g1p3.test", "G1ApPass123456!")

    r_noq = client.post("/api/workflows/start", json={"product_id": "PRD-NOQ"}, headers=op_h).json()
    assert r_noq["status"] == "failed"
    assert "teklif" in (r_noq.get("failure_reason") or "").lower()

    r_exp = client.post("/api/workflows/start", json={"product_id": "PRD-EXP"}, headers=op_h).json()
    assert r_exp["status"] == "failed"
    assert "süresi dolmuş" in (r_exp.get("failure_reason") or "").lower()

    r_ob = client.post("/api/workflows/start", json={"product_id": "PRD-OB"}, headers=op_h).json()
    assert r_ob["status"] == "failed"
    assert "bütçe" in (r_ob.get("failure_reason") or "").lower()

    # Onay yetkilisinin dashboard oturumlarında da gerçek neden görünür olmalı
    ap_dash = client.get("/api/tenants/tenant_alpha/dashboard", headers=ap_h).json()
    noq_sess = next(s for s in ap_dash["sessions"] if s["product_id"] == "PRD-NOQ")
    assert "teklif" in (noq_sess.get("failure_reason") or "").lower()


def test_3a_gap2_consume_blocked_when_demo_mode_false(tmp_path: Path):
    """DEMO_MODE=false iken consume ucu 403 dönmeli ve stok değişmemeli; demo modunda çalışmalı."""
    prod_app = _make_app(tmp_path / "prod", demo_mode=False)
    prod_app.state.runtime.repo.create_user(
        "tenant_alpha", "op@c.test", "Op", "operator", "OpConsumePass1!", False, False
    )
    prod_client = TestClient(prod_app)
    op_h = _login(prod_client, "op@c.test", "OpConsumePass1!")
    res = prod_client.post(
        "/api/tenants/tenant_alpha/products/PRD-001/consume",
        json={"quantity": 5},
        headers=op_h,
    )
    assert res.status_code == 403, f"DEMO_MODE=false iken consume 403 dönmeliydi: {res.status_code}"
    assert prod_app.state.runtime.repo.get_product("tenant_alpha", "PRD-001").current_stock == 18

    demo_app = _make_app(tmp_path / "demo", demo_mode=True)
    demo_client = TestClient(demo_app)
    tok = demo_client.post(
        "/api/auth/login", json={"email": "alpha.operator@example.com", "quick_login": True}
    ).json()["token"]
    ok = demo_client.post(
        "/api/tenants/tenant_alpha/products/PRD-001/consume",
        json={"quantity": 5},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert ok.status_code == 200
    assert ok.json()["current_stock"] == 13


def test_3a_gap3_dashboard_reports_has_pending_and_open_order_quantity(tmp_path: Path):
    """Dashboard ürünlerinde has_pending_request ve open_order_quantity gerçek değerle dönmeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op@g3p3.test", "Op", "operator", "OpG3Pass12345!", False, False)
    repo.create_user("tenant_alpha", "ap@g3p3.test", "Ap", "approver", "ApG3Pass12345!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@g3p3.test", "OpG3Pass12345!")
    ap_h = _login(client, "ap@g3p3.test", "ApG3Pass12345!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]

    d1 = client.get("/api/tenants/tenant_alpha/dashboard", headers=op_h).json()
    p1 = next(p for p in d1["products"] if p["product_id"] == "PRD-001")
    assert p1["has_pending_request"] is True
    assert p1["open_order_quantity"] == 0

    assert client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=ap_h).status_code == 200
    d2 = client.get("/api/tenants/tenant_alpha/dashboard", headers=op_h).json()
    p2 = next(p for p in d2["products"] if p["product_id"] == "PRD-001")
    assert p2["has_pending_request"] is False
    assert p2["open_order_quantity"] == 182

