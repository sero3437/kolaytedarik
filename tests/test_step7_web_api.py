# ==============================================================================
# ADIM 7 DOĞRULAMA TESTLERİ — FASTAPI WEB API VE ARAYÜZ TESTLERİ
# (test_step7_web_api.py)
#
# Bu dosya FastAPI web katmanını tarayıcı açmadan TestClient ile doğrular:
#   1. Kök sayfa (/) HTML web arayüzünü ve /api/health uç noktasını sunuyor mu?
#   2. Şirket dashboard'ları (tenant_alpha / tenant_beta) izole ürün verisi dönüyor mu?
#   3. RBAC HTTP 403 engeli: viewer süreç başlatamaz, operator onay veremez.
#   4. Cross-Tenant HTTP 403 engeli: Beta yetkilisi Alpha oturumunu onaylayamaz
#      ve Alpha'nın trace (iz) verisini okuyamaz.
#   5. Uçtan uca HTTP akışı: Start -> HITL Onay -> PO Siparişi -> Trace -> Demo Reset.
#
# Kısa Python Rehberi:
# - TestClient(app): FastAPI uygulamasını gerçek ağ portu açmadan bellek içinde test eden sınıf.
# - @pytest.fixture(): Her test için temiz, bellek içi veritabanlı bir TestClient hazırlar.
# - response.status_code: HTTP yanıt kodudur (200 = Başarılı, 403 = Yetkisiz Erişim).
# ==============================================================================

import pytest
from fastapi.testclient import TestClient

from src.api import create_app


@pytest.fixture()
def client() -> TestClient:
    """Her test için diski kirletmeyen temiz bellek içi FastAPI TestClient üretir."""
    app = create_app(db_path=":memory:", chroma_persist_dir=None)
    return TestClient(app)


def test_web_root_and_health_endpoints(client: TestClient) -> None:
    for path in ("/", "/orders", "/contracts", "/eval"):
        res = client.get(path)
        assert res.status_code == 200
        assert "ProcureAI" in res.text

    health_res = client.get("/api/health")
    assert health_res.status_code == 200
    body = health_res.json()
    assert body["status"] == "ok"
    assert len(body["tenants"]) == 2


def test_tenant_dashboards_are_isolated(client: TestClient) -> None:
    alpha_res = client.get(
        "/api/tenants/tenant_alpha/dashboard",
        params={"user_name": "Ali", "role": "viewer"},
    )
    beta_res = client.get(
        "/api/tenants/tenant_beta/dashboard",
        params={"user_name": "Veli", "role": "viewer"},
    )

    assert alpha_res.status_code == 200
    assert beta_res.status_code == 200

    alpha_names = {p["name"] for p in alpha_res.json()["products"]}
    beta_names = {p["name"] for p in beta_res.json()["products"]}

    assert "Endüstriyel Mikrodenetleyici MCU-32" in alpha_names
    assert "Medikal Sensör Kartı" not in alpha_names
    assert "Medikal Sensör Kartı" in beta_names


def test_rbac_blocks_viewer_start_and_operator_approval_with_403(client: TestClient) -> None:
    # 1) Viewer süreç başlatmaya çalışırsa HTTP 403 almalı
    viewer_res = client.post(
        "/api/workflows/start",
        json={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "user_name": "Ali Stajyer",
            "role": "viewer",
        },
    )
    assert viewer_res.status_code == 403
    assert "RBAC" in viewer_res.json()["detail"]

    # 2) Operator süreci başlatabilmeli (awaiting_approval)
    op_res = client.post(
        "/api/workflows/start",
        json={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "user_name": "Ece Operatör",
            "role": "operator",
        },
    )
    assert op_res.status_code == 200
    thread_id = op_res.json()["thread_id"]
    assert op_res.json()["status"] == "awaiting_approval"

    # 3) Operator onay vermeye çalışırsa HTTP 403 almalı
    op_approve_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={
            "tenant_id": "tenant_alpha",
            "user_name": "Ece Operatör",
            "role": "operator",
            "decision": "approved",
        },
    )
    assert op_approve_res.status_code == 403
    assert "RBAC" in op_approve_res.json()["detail"]


def test_cross_tenant_approval_and_trace_access_blocked_with_403(client: TestClient) -> None:
    start_res = client.post(
        "/api/workflows/start",
        json={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "user_name": "Ece Operatör",
            "role": "operator",
        },
    )
    assert start_res.status_code == 200
    thread_id = start_res.json()["thread_id"]

    # Beta şirketinin approver'ı Alpha oturumunu onaylayamaz -> HTTP 403
    cross_decision = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={
            "tenant_id": "tenant_beta",
            "user_name": "Beta Müdürü",
            "role": "approver",
            "decision": "approved",
        },
    )
    assert cross_decision.status_code == 403
    assert "Cross-Tenant" in cross_decision.json()["detail"]

    # Beta şirketi Alpha'nın trace (süre) kayıtlarını okuyamaz -> HTTP 403
    cross_trace = client.get(
        f"/api/traces/{thread_id}",
        params={"tenant_id": "tenant_beta"},
    )
    assert cross_trace.status_code == 403


def test_end_to_end_http_approval_trace_and_demo_reset(client: TestClient) -> None:
    start_res = client.post(
        "/api/workflows/start",
        json={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "user_name": "Ece Operatör",
            "role": "operator",
        },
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
        json={
            "tenant_id": "tenant_alpha",
            "user_name": "Ahmet Müdür",
            "role": "approver",
            "decision": "approved",
            "comment": "Fiyat ve sözleşme uygun.",
        },
    )
    assert approve_res.status_code == 200
    approve_body = approve_res.json()
    assert approve_body["status"] == "completed"
    assert approve_body["logistics_order"]["order_id"].startswith("PO-")

    # Trace uç noktası tüm düğüm sürelerini döndürmeli
    trace_res = client.get(
        f"/api/traces/{thread_id}",
        params={"tenant_id": "tenant_alpha"},
    )
    assert trace_res.status_code == 200
    trace_body = trace_res.json()
    assert trace_body["summary"]["span_count"] >= 7
    assert "logistics" in trace_body["summary"]["nodes_executed"]

    # Demo sıfırlama sonrası siparişler ve oturumlar temizlenmeli
    reset_res = client.post("/api/demo/reset")
    assert reset_res.status_code == 200
    dash_res = client.get(
        "/api/tenants/tenant_alpha/dashboard",
        params={"user_name": "Ali", "role": "viewer"},
    )
    assert dash_res.status_code == 200
    assert dash_res.json()["sessions"] == []
    assert dash_res.json()["orders"] == []


def test_contracts_rag_endpoint_enforces_active_and_tenant_isolation(client: TestClient) -> None:
    res = client.get(
        "/api/tenants/tenant_alpha/contracts",
        params={
            "query": "50 adet üzeri %25 kampanya indirimi",
            "active_only": "true",
            "user_name": "Ali",
            "role": "viewer",
        },
    )
    assert res.status_code == 200
    body = res.json()
    # Alpha'nın arşivinde aktif + expired sözleşmeler görünür ama Beta asla görünmez
    contract_ids = {c["contract_id"] for c in body["contracts"]}
    assert "CNT-ALPHA-A1-2026" in contract_ids
    assert "CNT-BETA-B1-2026" not in contract_ids
    # active_only=true iken RAG aramasında 2024 süresi dolmuş sözleşme dönmemeli!
    assert all(hit["contract_id"] != "CNT-ALPHA-A1-2024" for hit in body["search_results"])


def test_eval_endpoint_returns_100_percent_and_rbac_matrix(client: TestClient) -> None:
    res = client.post("/api/eval/run")
    assert res.status_code == 200
    body = res.json()
    assert body["report"]["overall_pass_rate"] == 100.0
    assert body["report"]["expired_contract_leak_rate"] == 0.0
    assert "approver" in body["rbac_matrix"]
    assert "approve_order" in body["rbac_matrix"]["approver"]
    assert "approve_order" not in body["rbac_matrix"]["operator"]


def test_contract_full_text_download_and_isolation(client: TestClient) -> None:
    res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-ALPHA-A1-2026",
        params={"user_name": "Ali", "role": "viewer"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["contract_id"] == "CNT-ALPHA-A1-2026"
    assert len(body["clauses"]) >= 3
    assert "%10 iskonto" in body["full_text"]

    # .md indirme uç noktası
    dl_res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-ALPHA-A1-2026",
        params={"download": "true", "user_name": "Ali", "role": "viewer"},
    )
    assert dl_res.status_code == 200
    assert "attachment;" in dl_res.headers.get("content-disposition", "")

    # Alpha şirketi Beta'nın sözleşmesini okuyamamalı
    cross_res = client.get(
        "/api/tenants/tenant_alpha/contracts/CNT-BETA-B1-2026",
        params={"user_name": "Ali", "role": "viewer"},
    )
    assert cross_res.status_code == 404


def test_stock_consume_simulation_and_po_document_generation(client: TestClient) -> None:
    # Viewer rolü stok düşüremez -> 403
    viewer_res = client.post(
        "/api/tenants/tenant_alpha/products/PRD-002/consume",
        json={"user_name": "Ali", "role": "viewer", "quantity": 50},
    )
    assert viewer_res.status_code == 403

    # Operator PRD-002 (140 adet) stoğunu 110 adet düşürünce kritik seviyeye (30 <= 40) iner
    op_res = client.post(
        "/api/tenants/tenant_alpha/products/PRD-002/consume",
        json={"user_name": "Ece", "role": "operator", "quantity": 110},
    )
    assert op_res.status_code == 200
    assert op_res.json()["current_stock"] == 30
    assert op_res.json()["is_critical"] is True

    # Sipariş oluşturup PO belgesi üretelim
    start_res = client.post(
        "/api/workflows/start",
        json={"tenant_id": "tenant_alpha", "product_id": "PRD-001", "user_name": "Ece", "role": "operator"},
    )
    thread_id = start_res.json()["thread_id"]
    app_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"tenant_id": "tenant_alpha", "user_name": "Ahmet", "role": "approver", "decision": "approved"},
    )
    order_id = app_res.json()["logistics_order"]["order_id"]

    doc_res = client.get(
        f"/api/tenants/tenant_alpha/orders/{order_id}/document",
        params={"user_name": "Ahmet", "role": "approver"},
    )
    assert doc_res.status_code == 200
    assert "RESMİ SATIN ALMA EMRİ" in doc_res.text
    assert order_id in doc_res.text

    # Beta şirketi Alpha'nın PO belgesine erişemez
    cross_doc = client.get(
        f"/api/tenants/tenant_beta/orders/{order_id}/document",
        params={"user_name": "Beta", "role": "viewer"},
    )
    assert cross_doc.status_code == 404


def test_auth_blocks_non_admin_impersonation_and_role_spoofing(client: TestClient) -> None:
    # 1) Operator olarak giriş yap
    op_login = client.post(
        "/api/auth/login",
        json={"username": "alpha_operator", "password": "1234"},
    )
    assert op_login.status_code == 200
    op_token = op_login.json()["token"]
    op_headers = {"Authorization": f"Bearer {op_token}"}

    # Operator başka bir role geçmeye çalışırsa HTTP 403 almalı!
    spoof_impersonate = client.post(
        "/api/auth/impersonate",
        headers=op_headers,
        json={"target_role": "approver"},
    )
    assert spoof_impersonate.status_code == 403

    # Operator süreci başlatabilir
    start_res = client.post(
        "/api/workflows/start",
        headers=op_headers,
        json={
            "tenant_id": "tenant_alpha",
            "product_id": "PRD-001",
            "user_name": "Sahte Müdür",
            "role": "approver",
        },
    )
    assert start_res.status_code == 200
    thread_id = start_res.json()["thread_id"]

    # Operator token'ı ile body'de role='approver' gönderse bile sunucu token'daki 'operator'
    # rolünü zorunlu kılar ve onay işlemini 403 ile engeller!
    spoof_approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=op_headers,
        json={
            "tenant_id": "tenant_alpha",
            "user_name": "Sahte Müdür",
            "role": "approver",
            "decision": "approved",
        },
    )
    assert spoof_approve.status_code == 403

    # 2) Admin olarak giriş yap -> jüri demosu için roller arası geçiş yapabilmeli
    admin_login = client.post(
        "/api/auth/login",
        json={"username": "alpha_admin", "quick_login": True},
    )
    assert admin_login.status_code == 200
    admin_headers = {"Authorization": f"Bearer {admin_login.json()['token']}"}

    imp_approver = client.post(
        "/api/auth/impersonate",
        headers=admin_headers,
        json={"target_role": "approver"},
    )
    assert imp_approver.status_code == 200
    assert imp_approver.json()["active_role"] == "approver"

    # Admin'in impersonate ettiği approver onaylayabilmeli
    ok_approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=admin_headers,
        json={
            "tenant_id": "tenant_alpha",
            "user_name": "Onay Yetkilisi",
            "role": "approver",
            "decision": "approved",
        },
    )
    assert ok_approve.status_code == 200
    assert ok_approve.json()["status"] == "completed"

    # Admin tekrar kendi rolüne dönebilmeli
    back_admin = client.post(
        "/api/auth/impersonate",
        headers=admin_headers,
        json={"target_role": "admin"},
    )
    assert back_admin.status_code == 200
    assert back_admin.json()["active_role"] == "admin"
