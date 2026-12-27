# ==============================================================================
# ADIM 7 DOĞRULAMA TESTLERİ — FASTAPI WEB API VE GÜVENLİK TESTLERİ
# (test_step7_web_api.py)
#
# Tüm korumalı uç noktalar Bearer token oturumu gerektirir.
# ==============================================================================

import pytest
from fastapi.testclient import TestClient

from src.api import create_app


@pytest.fixture()
def client() -> TestClient:
    """Her test için diski kirletmeyen temiz bellek içi FastAPI TestClient (demo_mode=True) üretir."""
    app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=True)
    return TestClient(app)


_DEMO_EMAIL_MAP = {
    "alpha_admin": "alpha.admin@example.com",
    "alpha_approver": "alpha.approver@example.com",
    "alpha_operator": "alpha.operator@example.com",
    "alpha_viewer": "alpha.viewer@example.com",
    "beta_admin": "beta.admin@example.com",
    "beta_approver": "beta.approver@example.com",
    "beta_operator": "beta.operator@example.com",
}


def login_headers(client: TestClient, username: str, password: str = "1234") -> dict[str, str]:
    """Belirtilen demo kullanıcıyla e-posta üzerinden giriş yapıp Bearer header sözlüğü döndürür."""
    email = _DEMO_EMAIL_MAP.get(username, username)
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_web_root_and_health_endpoints(client: TestClient) -> None:
    for path in ("/", "/orders", "/contracts", "/eval"):
        res = client.get(path)
        assert res.status_code == 200
        assert "ProcureAI" in res.text

    health_res = client.get("/api/health")
    assert health_res.status_code == 200
    body = health_res.json()
    assert body["status"] == "ok"
    assert body["demo_mode"] is True
    assert "tenants" not in body


def test_tenant_dashboards_are_isolated(client: TestClient) -> None:
    alpha_h = login_headers(client, "alpha_viewer")
    beta_h = login_headers(client, "beta_operator")

    alpha_res = client.get("/api/tenants/tenant_alpha/dashboard", headers=alpha_h)
    beta_res = client.get("/api/tenants/tenant_beta/dashboard", headers=beta_h)

    assert alpha_res.status_code == 200
    assert beta_res.status_code == 200

    alpha_names = {p["name"] for p in alpha_res.json()["products"]}
    beta_names = {p["name"] for p in beta_res.json()["products"]}

    assert "Endüstriyel Mikrodenetleyici MCU-32" in alpha_names
    assert "Medikal Sensör Kartı" not in alpha_names
    assert "Medikal Sensör Kartı" in beta_names


def test_rbac_blocks_viewer_start_and_operator_approval_with_403(client: TestClient) -> None:
    viewer_h = login_headers(client, "alpha_viewer")
    op_h = login_headers(client, "alpha_operator")

    # 1) Viewer süreç başlatmaya çalışırsa HTTP 403 almalı
    viewer_res = client.post(
        "/api/workflows/start",
        headers=viewer_h,
        json={"product_id": "PRD-001"},
    )
    assert viewer_res.status_code == 403
    assert "RBAC" in viewer_res.json()["detail"]

    # 2) Operator süreci başlatabilmeli (awaiting_approval)
    op_res = client.post(
        "/api/workflows/start",
        headers=op_h,
        json={"product_id": "PRD-001"},
    )
    assert op_res.status_code == 200
    thread_id = op_res.json()["thread_id"]
    assert op_res.json()["status"] == "awaiting_approval"

    # 3) Operator onay vermeye çalışırsa HTTP 403 almalı
    op_approve_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=op_h,
        json={"decision": "approved"},
    )
    assert op_approve_res.status_code == 403
    assert "RBAC" in op_approve_res.json()["detail"]


def test_cross_tenant_approval_and_trace_access_blocked_with_403(client: TestClient) -> None:
    op_h = login_headers(client, "alpha_operator")
    beta_approver_h = login_headers(client, "beta_approver")

    start_res = client.post(
        "/api/workflows/start",
        headers=op_h,
        json={"product_id": "PRD-001"},
    )
    assert start_res.status_code == 200
    thread_id = start_res.json()["thread_id"]

    # Beta şirketinin approver'ı Alpha oturumunu onaylayamaz -> HTTP 403
    cross_decision = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=beta_approver_h,
        json={"decision": "approved"},
    )
    assert cross_decision.status_code == 403
    assert "Cross-Tenant" in cross_decision.json()["detail"]

    # Beta şirketi Alpha'nın trace (süre) kayıtlarını okuyamaz -> HTTP 403
    cross_trace = client.get(f"/api/traces/{thread_id}", headers=beta_approver_h)
    assert cross_trace.status_code == 403


def test_end_to_end_http_approval_trace_and_demo_reset(client: TestClient) -> None:
    op_h = login_headers(client, "alpha_operator")
    app_h = login_headers(client, "alpha_approver")
    admin_h = login_headers(client, "alpha_admin")

    start_res = client.post(
        "/api/workflows/start",
        headers=op_h,
        json={"product_id": "PRD-001"},
    )
    assert start_res.status_code == 200
    start_body = start_res.json()
    thread_id = start_body["thread_id"]
    assert start_body["recommendation"]["cost_breakdown"]["grand_total"] == 23587.2
    compared = {item["supplier_id"]: item for item in start_body["recommendation"]["compared_suppliers"]}
    assert compared["SUP-A1"]["status"] == "selected"
    assert compared["SUP-A2"]["status"] == "alternative"
    assert compared["SUP-A3"]["status"] == "filtered_out"

    # Approver onaylar -> Logistics Agent siparişi açar
    approve_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_h,
        json={"decision": "approved", "comment": "Fiyat ve sözleşme uygun."},
    )
    assert approve_res.status_code == 200
    approve_body = approve_res.json()
    assert approve_body["status"] == "completed"
    assert approve_body["logistics_order"]["order_id"].startswith("PO-")

    # Trace uç noktası yalnızca admin rolüne açıktır (approver 403 almalı)
    assert client.get(f"/api/traces/{thread_id}", headers=app_h).status_code == 403
    trace_res = client.get(f"/api/traces/{thread_id}", headers=admin_h)
    assert trace_res.status_code == 200
    trace_body = trace_res.json()
    assert trace_body["summary"]["span_count"] >= 7
    assert "logistics" in trace_body["summary"]["nodes_executed"]

    # Demo sıfırlama yalnızca admin rolüyle çalışmalı; sonrasında siparişler temizlenmeli
    assert client.post("/api/demo/reset", headers=op_h).status_code == 403
    reset_res = client.post("/api/demo/reset", headers=admin_h)
    assert reset_res.status_code == 200

    dash_res = client.get("/api/tenants/tenant_alpha/dashboard", headers=admin_h)
    assert dash_res.status_code == 200
    assert dash_res.json()["sessions"] == []
    assert dash_res.json()["orders"] == []


def test_contracts_rag_endpoint_enforces_active_and_tenant_isolation(client: TestClient) -> None:
    alpha_h = login_headers(client, "alpha_viewer")
    res = client.get(
        "/api/tenants/tenant_alpha/contracts",
        headers=alpha_h,
        params={"query": "50 adet üzeri %25 kampanya indirimi", "active_only": "true"},
    )
    assert res.status_code == 200
    body = res.json()
    contract_ids = {c["contract_id"] for c in body["contracts"]}
    assert "CNT-ALPHA-A1-2026" in contract_ids
    assert "CNT-BETA-B1-2026" not in contract_ids
    assert all(hit["contract_id"] != "CNT-ALPHA-A1-2024" for hit in body["search_results"])


def test_eval_endpoint_returns_100_percent_and_rbac_matrix(client: TestClient) -> None:
    viewer_h = login_headers(client, "alpha_viewer")
    assert client.post("/api/eval/run", headers=viewer_h).status_code == 403
    admin_h = login_headers(client, "alpha_admin")
    res = client.post("/api/eval/run", headers=admin_h)
    assert res.status_code == 200
    body = res.json()
    assert body["report"]["overall_pass_rate"] == 100.0
    assert body["report"]["expired_contract_leak_rate"] == 0.0
    assert "approver" in body["rbac_matrix"]
    assert "approve_order" in body["rbac_matrix"]["approver"]
    assert "approve_order" not in body["rbac_matrix"]["operator"]


def test_contract_full_text_download_and_isolation(client: TestClient) -> None:
    alpha_h = login_headers(client, "alpha_viewer")
    res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-ALPHA-A1-2026",
        headers=alpha_h,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["contract_id"] == "CNT-ALPHA-A1-2026"
    assert len(body["clauses"]) >= 3
    assert "%10 iskonto" in body["full_text"]

    dl_res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-ALPHA-A1-2026",
        headers=alpha_h,
        params={"download": "true"},
    )
    assert dl_res.status_code == 200
    assert "attachment;" in dl_res.headers.get("content-disposition", "")

    cross_res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-BETA-B1-2026",
        headers=alpha_h,
    )
    assert cross_res.status_code == 404


def test_stock_consume_simulation_and_po_document_generation(client: TestClient) -> None:
    viewer_h = login_headers(client, "alpha_viewer")
    op_h = login_headers(client, "alpha_operator")
    app_h = login_headers(client, "alpha_approver")
    beta_h = login_headers(client, "beta_operator")

    # Viewer rolü stok düşüremez -> 403
    viewer_res = client.post(
        "/api/tenants/tenant_alpha/products/PRD-002/consume",
        headers=viewer_h,
        json={"quantity": 50},
    )
    assert viewer_res.status_code == 403

    # Operator PRD-002 (140 adet) stoğunu 110 adet düşürünce kritik seviyeye (30 <= 40) iner
    op_res = client.post(
        "/api/tenants/tenant_alpha/products/PRD-002/consume",
        headers=op_h,
        json={"quantity": 110},
    )
    assert op_res.status_code == 200
    assert op_res.json()["current_stock"] == 30
    assert op_res.json()["is_critical"] is True

    # Sipariş oluşturup PO belgesi üretelim
    start_res = client.post("/api/workflows/start", headers=op_h, json={"product_id": "PRD-001"})
    thread_id = start_res.json()["thread_id"]
    app_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_h,
        json={"decision": "approved"},
    )
    order_id = app_res.json()["logistics_order"]["order_id"]

    doc_res = client.get(
        f"/api/tenants/tenant_alpha/orders/{order_id}/document",
        headers=app_h,
    )
    assert doc_res.status_code == 200
    assert "RESMİ SATIN ALMA EMRİ" in doc_res.text
    assert order_id in doc_res.text

    # Beta şirketi Alpha'nın PO belgesine erişemez -> 403 (Cross-Tenant)
    cross_doc = client.get(
        f"/api/tenants/tenant_alpha/orders/{order_id}/document",
        headers=beta_h,
    )
    assert cross_doc.status_code == 403


def test_auth_blocks_non_admin_impersonation_and_role_spoofing(client: TestClient) -> None:
    op_h = login_headers(client, "alpha_operator")

    # Operator başka bir role geçmeye çalışırsa HTTP 403 almalı
    spoof_impersonate = client.post(
        "/api/auth/impersonate",
        headers=op_h,
        json={"target_role": "approver"},
    )
    assert spoof_impersonate.status_code == 403

    # Operator süreci başlatabilir
    start_res = client.post("/api/workflows/start", headers=op_h, json={"product_id": "PRD-001"})
    assert start_res.status_code == 200
    thread_id = start_res.json()["thread_id"]

    # Operator token'ı ile onay denemesi 403 ile engellenir
    spoof_approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=op_h,
        json={"decision": "approved"},
    )
    assert spoof_approve.status_code == 403

    # Admin olarak giriş yap -> demo modunda roller arası geçiş yapabilmeli
    admin_res = client.post(
        "/api/auth/login",
        json={"email": "alpha.admin@example.com", "quick_login": True},
    )
    assert admin_res.status_code == 200
    admin_h = {"Authorization": f"Bearer {admin_res.json()['token']}"}

    imp_approver = client.post(
        "/api/auth/impersonate",
        headers=admin_h,
        json={"target_role": "approver"},
    )
    assert imp_approver.status_code == 200
    assert imp_approver.json()["active_role"] == "approver"

    ok_approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=admin_h,
        json={"decision": "approved"},
    )
    assert ok_approve.status_code == 200
    assert ok_approve.json()["status"] == "completed"

    back_admin = client.post(
        "/api/auth/impersonate",
        headers=admin_h,
        json={"target_role": "admin"},
    )
    assert back_admin.status_code == 200
    assert back_admin.json()["active_role"] == "admin"
