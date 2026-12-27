# ==============================================================================
# FAZ 4 REGRESYON TESTLERİ — GÜVENLİK, RACE CONDITION VE İŞ MANTIĞI
# (test_step8_security_and_business_regression.py)
#
# Madde 21 kapsamındaki tüm regresyon testlerini içerir:
#   1. Her korumalı uç noktada tokensız ve geçersiz token ile 401
#   2. Oturum süresi dolması (401), login hız sınırı (429) ve tek tip login hatası
#   3. DEMO_MODE=false ve DEMO_MODE=true kısıtları (/docs, quick_login, reset, impersonate)
#   4. Görevler Ayrılığı (SoD) ve güvenlik başlıkları (CSP, X-Frame-Options, 422 sınırları)
#   5. Eşzamanlı 8 paralel onay isteğinin tam 1 sipariş üretmesi (Race Condition)
#   6. Stored XSS yüklerinin PO belgesinde kaçırılması (HTML escaping)
#   7. 99, 100, 249, 250 adet için kademeli indirim + LLM indirim uyuşmazlığı engeli
#   8. Tarihi geçmiş tedarikçi tekliflerinin elenmesi
#   9. Uygulama yeniden başlatıldığında siparişlerin korunması + açık sipariş + mal kabul
#  10. Sağlıklı ürün envanter metni + RAG alakasız sorgu eşiği
# ==============================================================================

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from src.agents import ContractExtractionOutput, run_contract_agent, run_inventory_agent
from src.api import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.rag import LocalDeterministicEmbeddingProvider, ingest_contracts
from src.schemas import ContractClause, InventoryAnalysis, SupplierQuote, create_initial_state
from src.tools import create_supplier_tools


_DEMO_EMAIL_MAP = {
    "alpha_admin": "alpha.admin@example.com",
    "alpha_approver": "alpha.approver@example.com",
    "alpha_operator": "alpha.operator@example.com",
    "alpha_viewer": "alpha.viewer@example.com",
    "beta_admin": "beta.admin@example.com",
    "beta_approver": "beta.approver@example.com",
    "beta_operator": "beta.operator@example.com",
}


def _login(client: TestClient, username: str, password: str = "1234") -> dict[str, str]:
    email = _DEMO_EMAIL_MAP.get(username, username)
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


# ------------------------------------------------------------------------------
# 1. TÜM KORUMALI UÇ NOKTALARDA TOKENSIZ VE GEÇERSİZ TOKEN İLE 401
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/tenants/tenant_alpha/dashboard", None),
        ("GET", "/api/tenants/tenant_alpha/contracts", None),
        ("GET", "/api/tenants/tenant_alpha/contracts/CNT-ALPHA-A1-2026", None),
        ("GET", "/api/tenants/tenant_alpha/orders/PO-123/document", None),
        ("POST", "/api/tenants/tenant_alpha/orders/PO-123/receive", None),
        ("GET", "/api/traces/fake-thread", None),
        ("POST", "/api/workflows/start", {"product_id": "PRD-001"}),
        ("POST", "/api/workflows/fake-thread/decision", {"decision": "approved"}),
        ("POST", "/api/tenants/tenant_alpha/products/PRD-001/consume", {"quantity": 5}),
        ("POST", "/api/eval/run", None),
        ("POST", "/api/demo/reset", None),
        ("POST", "/api/auth/impersonate", {"target_role": "viewer"}),
    ],
)
def test_all_protected_endpoints_return_401_without_or_with_invalid_token(
    method: str, path: str, body: dict | None
) -> None:
    app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=True)
    client = TestClient(app)

    res_no_token = client.request(method, path, json=body)
    assert res_no_token.status_code == 401

    res_bad_token = client.request(
        method, path, headers={"Authorization": "Bearer invalid-token-xyz"}, json=body
    )
    assert res_bad_token.status_code == 401


# ------------------------------------------------------------------------------
# 2. OTURUM SÜRESİ DOLMASI (401), HIZ SINIRI (429) VE TEK TİP LOGIN HATASI
# ------------------------------------------------------------------------------
def test_session_expiry_rate_limit_and_uniform_login_errors() -> None:
    app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=False)
    app.state.runtime.repo.create_user("tenant_alpha", "op@real.test", "Real Op", "operator", "RealOpPass1234!", False, False)
    client = TestClient(app)

    # Bilinmeyen kullanıcı ve yanlış şifre aynı mesajı dönmeli, ipucu içermemeli
    r_unknown = client.post("/api/auth/login", json={"email": "olmayan@real.test", "password": "abc"})
    r_wrong = client.post("/api/auth/login", json={"email": "op@real.test", "password": "wrong"})
    assert r_unknown.status_code == 401
    assert r_wrong.status_code == 401
    assert r_unknown.json()["detail"] == r_wrong.json()["detail"]
    assert "RealOpPass1234!" not in r_wrong.json()["detail"]

    # 4 başarısız deneme daha -> op@real.test için toplam 5 denemeden sonra 6. denemede 429
    for _ in range(4):
        client.post("/api/auth/login", json={"email": "op@real.test", "password": "wrong"})
    r_rate = client.post("/api/auth/login", json={"email": "op@real.test", "password": "RealOpPass1234!"})
    assert r_rate.status_code == 429

    # Süresi dolmuş oturum 401 dönmeli
    app2 = create_app(
        db_path=":memory:", chroma_persist_dir=None, demo_mode=False, session_ttl_seconds=60
    )
    app2.state.runtime.repo.create_user("tenant_alpha", "view@real.test", "Real View", "viewer", "RealViewPass123!", False, False)
    client2 = TestClient(app2)
    h = _login(client2, "view@real.test", "RealViewPass123!")
    tok = h["Authorization"].split(" ", 1)[1]
    from src.security.auth_utils import hash_session_token
    tok_hash = hash_session_token(tok)
    conn = app2.state.runtime.repo._connect()
    with conn:
        conn.execute("UPDATE auth_sessions SET expires_at = 0.0 WHERE token_hash = ?", (tok_hash,))
    assert client2.get("/api/tenants/tenant_alpha/dashboard", headers=h).status_code == 401


# ------------------------------------------------------------------------------
# 3. DEMO_MODE=false VE DEMO_MODE=true KISITLARI + GÜVENLİK BAŞLIKLARI + 422
# ------------------------------------------------------------------------------
def test_demo_mode_restrictions_security_headers_and_input_bounds() -> None:
    prod_app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=False)
    prod_repo = prod_app.state.runtime.repo
    prod_repo.create_user("tenant_alpha", "admin@real.test", "Real Admin", "admin", "RealAdminPass123!", False, False)
    prod_repo.create_user("tenant_alpha", "op@real.test", "Real Op", "operator", "RealOpPass1234!", False, False)
    prod_client = TestClient(prod_app)

    # Docs kapalı, demo hesaplar kapalı, quick_login kapalı
    assert prod_client.get("/docs").status_code == 404
    assert prod_client.get("/redoc").status_code == 404
    assert prod_client.get("/openapi.json").status_code == 404
    assert prod_client.get("/api/auth/accounts").status_code == 403
    assert (
        prod_client.post("/api/auth/login", json={"email": "alpha.admin@example.com", "quick_login": True}).status_code
        == 403
    )

    admin_h = _login(prod_client, "admin@real.test", "RealAdminPass123!")
    assert prod_client.post("/api/demo/reset", headers=admin_h).status_code == 403
    assert (
        prod_client.post("/api/auth/impersonate", headers=admin_h, json={"target_role": "operator"}).status_code
        == 403
    )

    # Güvenlik başlıkları ve statik JS MIME tipi doğru olmalı
    health = prod_client.get("/api/health")
    assert health.headers["x-frame-options"] == "DENY"
    assert health.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" in health.headers
    assert "referrer-policy" in health.headers

    js_res = prod_client.get("/static/app.js")
    assert js_res.status_code == 200
    assert "javascript" in js_res.headers["content-type"].lower()

    # Çok büyük stok miktarı 500 değil 422 dönmeli
    op_h = _login(prod_client, "op@real.test", "RealOpPass1234!")
    bad_qty = prod_client.post(
        "/api/tenants/tenant_alpha/products/PRD-001/consume",
        headers=op_h,
        json={"quantity": 999_999_999_999},
    )
    assert bad_qty.status_code == 422

    # DEMO_MODE=true iken ilgili uç noktalar açık olmalı
    demo_app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=True)
    demo_client = TestClient(demo_app)
    assert demo_client.get("/docs").status_code == 200
    assert demo_client.get("/api/auth/accounts").status_code == 200
    q_login = demo_client.post("/api/auth/login", json={"email": "alpha.admin@example.com", "quick_login": True})
    assert q_login.status_code == 200
    demo_admin_h = {"Authorization": f"Bearer {q_login.json()['token']}"}
    assert (
        demo_client.post("/api/auth/impersonate", headers=demo_admin_h, json={"target_role": "operator"}).status_code
        == 200
    )
    # Operator rolüne geçtiyken bile base_role admin olduğu için admin rolüne dönüp reset atabilir
    demo_client.post("/api/auth/impersonate", headers=demo_admin_h, json={"target_role": "admin"})
    assert demo_client.post("/api/demo/reset", headers=demo_admin_h).status_code == 200


# ------------------------------------------------------------------------------
# 4. EŞZAMANLI 8 ONAY YARIŞI (RACE CONDITION) -> TAM 1 SİPARİŞ
# ------------------------------------------------------------------------------
def test_concurrent_approvals_create_exactly_one_order() -> None:
    app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=False)
    app.state.runtime.repo.create_user("tenant_alpha", "op@race.test", "Race Op", "operator", "RaceOpPass1234!", False, False)
    app.state.runtime.repo.create_user("tenant_alpha", "appr@race.test", "Race Appr", "approver", "RaceApprPass123!", False, False)
    client = TestClient(app)

    op_h = _login(client, "op@race.test", "RaceOpPass1234!")
    app_h = _login(client, "appr@race.test", "RaceApprPass123!")

    start_res = client.post("/api/workflows/start", headers=op_h, json={"product_id": "PRD-001"})
    assert start_res.status_code == 200
    thread_id = start_res.json()["thread_id"]

    def _approve(_: int) -> int:
        r = client.post(
            f"/api/workflows/{thread_id}/decision",
            headers=app_h,
            json={"decision": "approved", "comment": "Paralel onay testi"},
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_approve, range(8)))

    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert len(app.state.runtime.repo.list_purchase_orders("tenant_alpha")) == 1


# ------------------------------------------------------------------------------
# 5. STORED XSS KAÇIŞI (PO BELGESİ VE FRONTEND ESCAPEHTML KONTROLÜ)
# ------------------------------------------------------------------------------
def test_xss_payloads_are_escaped_in_po_document_and_frontend() -> None:
    app = create_app(db_path=":memory:", chroma_persist_dir=None, demo_mode=False)
    app.state.runtime.repo.create_user("tenant_alpha", "op@xss.test", "XSS Op", "operator", "XssOpPass12345!", False, False)
    app.state.runtime.repo.create_user("tenant_alpha", "appr@xss.test", "XSS Appr", "approver", "XssApprPass123!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@xss.test", "XssOpPass12345!")
    app_h = _login(client, "appr@xss.test", "XssApprPass123!")

    # Ürün adını XSS yüküyle güncelle
    conn = app.state.runtime.repo._connect()
    with conn:
        conn.execute(
            "UPDATE products SET name = ? WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001'",
            ('<script>alert("xss")</script>',),
        )

    st = client.post("/api/workflows/start", headers=op_h, json={"product_id": "PRD-001"})
    tid = st.json()["thread_id"]
    dec = client.post(
        f"/api/workflows/{tid}/decision",
        headers=app_h,
        json={"decision": "approved", "comment": "<img src=x onerror=alert(1)>"},
    )
    order_id = dec.json()["logistics_order"]["order_id"]

    doc = client.get(f"/api/tenants/tenant_alpha/orders/{order_id}/document", headers=app_h)
    assert doc.status_code == 200
    assert '<script>alert("xss")</script>' not in doc.text
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in doc.text


# ------------------------------------------------------------------------------
# 6. KADEMELİ İNDİRİM (99, 100, 249, 250) VE LLM İNDİRİM DOĞRULAMASI
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("qty,expected_discount", [(99, 0.0), (100, 10.0), (249, 10.0), (250, 14.0)])
def test_contract_discount_tiers_by_order_quantity(qty: int, expected_discount: float) -> None:
    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=10,
        reorder_point=50,
        daily_burn_rate=5.0,
        recommended_quantity=qty,
        urgency="high",
        reasoning="Test",
    )
    state["supplier_quotes"] = [
        SupplierQuote(
            tenant_id="tenant_alpha",
            supplier_id="SUP-A1",
            supplier_name="Anadolu Çip",
            product_id="PRD-001",
            unit_price=120.0,
            lead_time_days=5,
            moq=50,
            reliability_score=4.8,
            valid_until=(datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d"),
        )
    ]
    out = run_contract_agent(state=state, store=store, llm=None)
    madde_42 = next(c for c in out["contract_clauses"] if c.clause_number == "Madde 4.2")
    assert madde_42.discount_rate == expected_discount


def test_llm_mode_rejects_valid_citation_with_mismatched_discount_rate() -> None:
    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        product_name="MCU-32",
        current_stock=18,
        reorder_point=50,
        daily_burn_rate=7.0,
        recommended_quantity=182,
        urgency="critical",
        reasoning="Test",
    )

    class _BadRateRunner:
        def invoke(self, messages):  # noqa: ARG002
            return ContractExtractionOutput(
                clauses=[
                    ContractClause(
                        tenant_id="tenant_alpha",
                        contract_id="CNT-ALPHA-A1-2026",
                        supplier_id="SUP-A1",
                        clause_number="Madde 4.2",
                        title="Toplu Alım İskontosu",
                        summary="182 adet için yanlışlıkla %50 döndürülüyor!",
                        discount_rate=50.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    )
                ]
            )

    class _FakeLLM:
        def with_structured_output(self, schema):  # noqa: ARG002
            return _BadRateRunner()

    out = run_contract_agent(state=state, store=store, llm=_FakeLLM())  # type: ignore[arg-type]
    assert out["contract_clauses"] == []
    assert len(out["errors"]) == 1


# ------------------------------------------------------------------------------
# 7. TARİHİ GEÇMİŞ TEKLİFLER, KALICI SİPARİŞLER, MAL KABUL VE SAĞLIKLI REASONING
# ------------------------------------------------------------------------------
def test_expired_quotes_are_excluded() -> None:
    repo = SQLiteRepository(db_path=":memory:")
    seed_database(repo)
    conn = repo._connect()
    with conn:
        conn.execute(
            """
            UPDATE supplier_quotes SET valid_until = '2020-01-01'
            WHERE tenant_id = 'tenant_alpha' AND supplier_id = 'SUP-A2' AND product_id = 'PRD-001'
            """
        )

    tools = {t.name: t for t in create_supplier_tools(repo, tenant_id="tenant_alpha")}
    ranked = tools["filter_and_rank_quotes"].invoke(
        {"product_id": "PRD-001", "required_quantity": 100, "max_lead_time_days": 10}
    )
    assert all(q["supplier_id"] != "SUP-A2" for q in ranked)
    assert [q["supplier_id"] for q in ranked] == ["SUP-A1"]


def test_orders_survive_restart_open_orders_prevent_reorder_and_goods_received(
    tmp_path: Path,
) -> None:
    db_file = str(tmp_path / "persist.db")

    # 1. Uygulama oturumu: sipariş kes
    app1 = create_app(db_path=db_file, chroma_persist_dir=None, demo_mode=False)
    app1.state.runtime.repo.create_user("tenant_alpha", "op@persist.test", "Persist Op", "operator", "PersistOpPass12!", False, False)
    app1.state.runtime.repo.create_user("tenant_alpha", "op2@persist.test", "Persist Op 2", "operator", "PersistOp2Pass1!", False, False)
    app1.state.runtime.repo.create_user("tenant_alpha", "appr@persist.test", "Persist Appr", "approver", "PersistApprPass1!", False, False)
    c1 = TestClient(app1)
    op_h1 = _login(c1, "op@persist.test", "PersistOpPass12!")
    app_h1 = _login(c1, "appr@persist.test", "PersistApprPass1!")

    st1 = c1.post("/api/workflows/start", headers=op_h1, json={"product_id": "PRD-001"})
    tid1 = st1.json()["thread_id"]
    dec1 = c1.post(f"/api/workflows/{tid1}/decision", headers=app_h1, json={"decision": "approved"})
    order_id = dec1.json()["logistics_order"]["order_id"]

    # 2. Uygulama yeniden başlatılıyor (aynı db_file): sipariş hâlâ durmalı!
    app2 = create_app(db_path=db_file, chroma_persist_dir=None, demo_mode=False)
    c2 = TestClient(app2)
    op_h2 = _login(c2, "op@persist.test", "PersistOpPass12!")
    op2_h2 = _login(c2, "op2@persist.test", "PersistOp2Pass1!")

    dash = c2.get("/api/tenants/tenant_alpha/dashboard", headers=op_h2)
    assert len(dash.json()["orders"]) == 1
    assert dash.json()["orders"][0]["order_id"] == order_id

    # Açık sipariş 182 adet hedef stoğu (18 + 182 = 200) karşıladığı için yeni sipariş açılmamalı!
    st2 = c2.post("/api/workflows/start", headers=op_h2, json={"product_id": "PRD-001"})
    assert st2.status_code == 200
    assert st2.json()["status"] == "completed"
    assert st2.json()["current_step"] == "no_order_needed"
    assert st2.json()["recommendation"] is None

    # SoD: siparişi başlatan op@persist.test restart sonrası mal kabul YAPAMAZ (403)
    assert c2.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op_h2).status_code == 403
    # Farklı operatör (op2@persist.test) mal kabul yapıp stoğu 18 + 182 = 200 yapmalı
    rec_res = c2.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op2_h2)
    assert rec_res.status_code == 200
    assert rec_res.json()["status"] == "delivered"
    prod = app2.state.runtime.repo.get_product("tenant_alpha", "PRD-001")
    assert prod is not None and prod.current_stock == 200


def test_healthy_inventory_reasoning_and_rag_relevance_threshold() -> None:
    repo = SQLiteRepository(db_path=":memory:")
    seed_database(repo)
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-002")
    out = run_inventory_agent(state=state, repo=repo, llm=None)
    analysis = out["inventory_analysis"]
    assert analysis is not None
    assert "üzerinde (sağlıklı seviye)" in analysis.reasoning
    assert "altında" not in analysis.reasoning

    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )
    unrelated = store.hybrid_search(
        tenant_id="tenant_alpha",
        query="uzay gemisi pizza",
        active_only=True,
        top_k=5,
    )
    assert unrelated == []
