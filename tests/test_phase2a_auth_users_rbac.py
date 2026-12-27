# ==============================================================================
# PHASE 2 PART A TESTLERİ — KULLANICILAR, E-POSTA AUTH, OTURUM & RBAC
# (test_phase2a_auth_users_rbac.py)
# Amacı: Phase 2 Part A (2.1, 2.2, 2.3, 2.5 + A..E) kurallarının tamamını
# doğrulamaktır. Önce başarısız (FAIL) çalıştırılıp ardından uygulanır.
# ==============================================================================

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database


def _make_app(tmp_path: Path, demo_mode: bool = False, session_ttl_seconds: int = 3600):
    return create_app(
        db_path=str(tmp_path / "p2a.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=demo_mode,
        session_ttl_seconds=session_ttl_seconds,
    )


def _login(client: TestClient, email: str, password: str, quick_login: bool = False):
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password, "quick_login": quick_login},
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_2a_migration_is_idempotent_and_preserves_existing_data(tmp_path: Path):
    """Şema migration'ı iki kez çalıştırılmalı ve mevcut ürün/stok/siparişleri korumalı."""
    db_path = str(tmp_path / "migrate.db")
    repo = SQLiteRepository(db_path=db_path)
    seed_database(repo)
    repo.consume_product_stock("tenant_alpha", "PRD-001", 4)
    order = repo.create_purchase_order(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        supplier_id="SUP-A1",
        quantity=50,
        grand_total=6480.0,
        currency="TRY",
        lead_time_days=5,
        thread_id="thr-mig-keep",
    )

    # init_schema iki kez çalışsa bile hiçbir veri kaybolmamalı
    repo.init_schema()
    repo.init_schema()

    prod = repo.get_product("tenant_alpha", "PRD-001")
    assert prod is not None and prod.current_stock == 14
    assert repo.get_purchase_order("tenant_alpha", order.order_id) is not None
    # tenants, users, auth_sessions tabloları oluşturulmuş olmalı
    assert hasattr(repo, "get_tenant")
    assert hasattr(repo, "get_user_by_email")
    assert hasattr(repo, "create_auth_session")


def test_2a_health_hides_tenants_list(tmp_path: Path):
    """Herkese açık /api/health yanıtında şirket listesi (tenants) bulunmamalı."""
    client = TestClient(_make_app(tmp_path, demo_mode=False))
    res = client.get("/api/health")
    assert res.status_code == 200
    assert "tenants" not in res.json()


def test_2a_cli_tenant_admin_works_everywhere_without_tenant_catalog(tmp_path: Path):
    """CLI yardımcısıyla açılan yeni şirket ve admin her uç noktada çalışmalı (Kural C)."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant(tenant_id="tenant_yeni", name="Yeni Şirket A.Ş.")
    admin = repo.create_user(
        tenant_id="tenant_yeni",
        email="  PATRON@YeniSirket.COM ",
        display_name="Yeni Patron",
        role="admin",
        password_plain="GucluParola123!",
        must_change_password=False,
        is_demo=False,
    )
    assert admin["email"] == "patron@yenisirket.com"

    client = TestClient(app)
    login = _login(client, "  patron@yenisirket.com  ", "GucluParola123!")
    assert login.status_code == 200, login.text
    token = login.json()["token"]
    assert login.json()["user_id"] == admin["user_id"]

    dash = client.get("/api/tenants/tenant_yeni/dashboard", headers=_headers(token))
    assert dash.status_code == 200, dash.text
    assert dash.json()["tenant"]["tenant_id"] == "tenant_yeni"

    # Cross-tenant: Yeni şirket Alpha verisini göremez
    cross = client.get("/api/tenants/tenant_alpha/dashboard", headers=_headers(token))
    assert cross.status_code == 403


def test_2a_demo_accounts_only_work_when_demo_mode_true(tmp_path: Path):
    """Demo hesaplar yalnızca DEMO_MODE=true iken çalışmalı; false olunca mevcut oturum da düşmeli."""
    app_demo = _make_app(tmp_path, demo_mode=True)
    client_demo = TestClient(app_demo)
    login = _login(client_demo, "alpha.admin@example.com", "", quick_login=True)
    assert login.status_code == 200, login.text
    demo_token = login.json()["token"]

    # Aynı DB ile DEMO_MODE=false yeni uygulama açıldığında demo token da reddedilmeli (401)
    app_prod = _make_app(tmp_path, demo_mode=False)
    client_prod = TestClient(app_prod)
    assert client_prod.get("/api/tenants/tenant_alpha/dashboard", headers=_headers(demo_token)).status_code == 401
    assert _login(client_prod, "alpha.admin@example.com", "1234").status_code == 401


def test_2a_user_management_temp_password_min_length_and_last_admin(tmp_path: Path):
    """Admin kullanıcı yönetimi: geçici şifre zorunluluğu, min 10 karakter, son admin koruması."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_x", "X Şirketi")
    admin = repo.create_user("tenant_x", "admin@x.test", "X Admin", "admin", "SuperSecret123!", False, False)

    client = TestClient(app)
    admin_tok = _login(client, "admin@x.test", "SuperSecret123!").json()["token"]

    # Yeni kullanıcı ekle -> rastgele geçici şifre tek sefer döner
    created = client.post(
        "/api/users",
        json={"email": "op@x.test", "display_name": "X Op", "role": "operator"},
        headers=_headers(admin_tok),
    )
    assert created.status_code == 200, created.text
    temp_pw = created.json()["temporary_password"]
    op_user_id = created.json()["user"]["user_id"]
    assert len(temp_pw) >= 10

    # Geçici şifreyle giriş -> change-password ve logout dışı tüm uç noktalar 403
    op_login = _login(client, "op@x.test", temp_pw)
    assert op_login.status_code == 200
    assert op_login.json()["must_change_password"] is True
    op_tok = op_login.json()["token"]
    assert client.get("/api/tenants/tenant_x/dashboard", headers=_headers(op_tok)).status_code == 403

    # 10 karakterden kısa şifre reddedilmeli (400/422)
    short = client.post(
        "/api/auth/change-password",
        json={"current_password": temp_pw, "new_password": "kisa"},
        headers=_headers(op_tok),
    )
    assert short.status_code in (400, 422)

    # Geçerli yeni şifre -> erişim açılır
    changed = client.post(
        "/api/auth/change-password",
        json={"current_password": temp_pw, "new_password": "YeniGucluSifre!2026"},
        headers=_headers(op_tok),
    )
    assert changed.status_code == 200, changed.text
    assert client.get("/api/tenants/tenant_x/dashboard", headers=_headers(op_tok)).status_code == 200

    # Son aktif admin pasife alınamaz veya rolü düşürülemez
    assert client.patch(
        f"/api/users/{admin['user_id']}",
        json={"is_active": False},
        headers=_headers(admin_tok),
    ).status_code == 409
    assert client.patch(
        f"/api/users/{admin['user_id']}",
        json={"role": "approver"},
        headers=_headers(admin_tok),
    ).status_code == 409

    # Kullanıcı pasife alındığında veya rolü değiştiğinde mevcut oturumu anında düşmeli
    deact = client.patch(
        f"/api/users/{op_user_id}",
        json={"is_active": False},
        headers=_headers(admin_tok),
    )
    assert deact.status_code == 200
    assert client.get("/api/tenants/tenant_x/dashboard", headers=_headers(op_tok)).status_code == 401


def test_2a_sessions_store_only_token_hash_and_rate_limit(tmp_path: Path):
    """auth_sessions düz token değil SHA-256 hash saklamalı; login hatası tek tip ve rate-limitli olmalı."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_s", "S Şirketi")
    repo.create_user("tenant_s", "user@s.test", "S User", "viewer", "LongPassword123!", False, False)

    client = TestClient(app)
    ok = _login(client, "user@s.test", "LongPassword123!")
    assert ok.status_code == 200
    raw_token = ok.json()["token"]
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    conn = repo._connect()
    rows = conn.execute("SELECT token_hash FROM auth_sessions").fetchall()
    conn.close()
    stored = [r["token_hash"] for r in rows]
    assert raw_token not in stored
    assert token_hash in stored

    # Bilinmeyen e-posta ve yanlış şifre aynı hata mesajını dönmeli
    r_unknown = _login(client, "yok@s.test", "WrongPassword123!")
    r_wrong = _login(client, "user@s.test", "WrongPassword123!")
    assert r_unknown.status_code == 401 and r_wrong.status_code == 401
    assert r_unknown.json()["detail"] == r_wrong.json()["detail"]

    # Rate limit (email + IP)
    statuses = [_login(client, "yok2@s.test", "WrongPass123!").status_code for _ in range(7)]
    assert 429 in statuses


def test_2a_rbac_sod_receive_and_admin_only_traces_eval(tmp_path: Path):
    """Başlatan user_id ne onaylayabilir ne mal kabul yapabilir; eval/traces yalnızca admin."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_alpha", "Alpha")
    repo.create_user("tenant_alpha", "admin@a.test", "Admin", "admin", "AdminPass12345!", False, False)
    repo.create_user("tenant_alpha", "appr@a.test", "Approver", "approver", "ApprPass12345!", False, False)
    repo.create_user("tenant_alpha", "op@a.test", "Operator", "operator", "OperPass12345!", False, False)
    repo.create_user("tenant_alpha", "view@a.test", "Viewer", "viewer", "ViewPass12345!", False, False)

    client = TestClient(app)
    admin_h = _headers(_login(client, "admin@a.test", "AdminPass12345!").json()["token"])
    appr_h = _headers(_login(client, "appr@a.test", "ApprPass12345!").json()["token"])
    op_h = _headers(_login(client, "op@a.test", "OperPass12345!").json()["token"])
    view_h = _headers(_login(client, "view@a.test", "ViewPass12345!").json()["token"])

    # Approver süreci başlatsın -> kendi talebini onaylayamaz (SoD)
    start = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=appr_h)
    assert start.status_code == 200
    tid = start.json()["thread_id"]
    assert client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=appr_h).status_code == 403

    # Admin onaylasın -> sipariş oluşsun
    approved = client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=admin_h)
    assert approved.status_code == 200
    order_id = approved.json()["logistics_order"]["order_id"]

    # Süreci başlatan approver mal kabul YAPAMAZ (403)
    assert client.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=appr_h).status_code == 403
    # Viewer mal kabul YAPAMAZ (403)
    assert client.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=view_h).status_code == 403
    # Operator mal kabul YAPABİLİR (200)
    assert client.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op_h).status_code == 200

    # /api/eval/run ve /api/traces yalnızca admin
    assert client.get(f"/api/traces/{tid}", headers=appr_h).status_code == 403
    assert client.get(f"/api/traces/{tid}", headers=admin_h).status_code == 200
    assert client.post("/api/eval/run", headers=appr_h).status_code == 403

    # Admin dışı dashboard yanıtlarında spans olmamalı
    op_dash = client.get("/api/tenants/tenant_alpha/dashboard", headers=op_h).json()
    assert all("spans" not in s for s in op_dash["sessions"])


# ==============================================================================
# BAĞIMSIZ İNCELEME (PART A REVIEW) EKSİKLERİ — GAP 2 - 6 REGRESYON TESTLERİ
# ==============================================================================
def test_gap2_demo_admin_cannot_create_or_modify_real_users(tmp_path: Path):
    """Demo admin yalnızca demo kullanıcı oluşturabilir; gerçek kullanıcıyı değiştiremez/sıfırlayamaz."""
    app_demo = _make_app(tmp_path, demo_mode=True)
    repo = app_demo.state.runtime.repo
    real_admin = repo.create_user(
        "tenant_alpha", "real.admin@acme.test", "Gerçek Admin", "admin", "RealAdminPass123!", False, False
    )
    real_op = repo.create_user(
        "tenant_alpha", "real.op@acme.test", "Gerçek Op", "operator", "RealOpPass1234!", False, False
    )

    client_demo = TestClient(app_demo)
    demo_tok = _login(client_demo, "alpha.admin@example.com", "", quick_login=True).json()["token"]

    # Demo admin yeni kullanıcı eklerse otomatik is_demo=True olmalı
    created = client_demo.post(
        "/api/users",
        json={"email": "demo.created@example.com", "display_name": "Demo Yeni", "role": "admin"},
        headers=_headers(demo_tok),
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["is_demo"] is True
    created_pw = created.json()["temporary_password"]

    # DEMO_MODE=false olduğunda demo admin'in oluşturduğu hesap giriş YAPAMAMALI (401)
    app_prod = _make_app(tmp_path, demo_mode=False)
    client_prod = TestClient(app_prod)
    assert _login(client_prod, "demo.created@example.com", created_pw).status_code == 401

    # Demo admin gerçek kullanıcıları listede görmemeli, güncelleyememeli ve sıfırlayamamalı
    listed = client_demo.get("/api/users", headers=_headers(demo_tok)).json()["users"]
    listed_ids = {u["user_id"] for u in listed}
    assert real_admin["user_id"] not in listed_ids
    assert real_op["user_id"] not in listed_ids

    assert client_demo.patch(
        f"/api/users/{real_op['user_id']}",
        json={"is_active": False},
        headers=_headers(demo_tok),
    ).status_code == 403
    assert client_demo.post(
        f"/api/users/{real_op['user_id']}/reset-password",
        headers=_headers(demo_tok),
    ).status_code == 403


def test_gap3_real_admin_cannot_impersonate_even_in_demo_mode(tmp_path: Path):
    """DEMO_MODE=true olsa bile gerçek admin impersonate ile başka şirkete geçemez."""
    app = _make_app(tmp_path, demo_mode=True)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_real_a", "Gerçek A")
    repo.create_tenant("tenant_real_b", "Gerçek B")
    repo.create_user(
        "tenant_real_a", "boss@a.test", "Gerçek Patron A", "admin", "BossAPass12345!", False, False
    )

    client = TestClient(app)
    real_tok = _login(client, "boss@a.test", "BossAPass12345!").json()["token"]

    res = client.post(
        "/api/auth/impersonate",
        json={"target_role": "admin", "target_tenant_id": "tenant_real_b"},
        headers=_headers(real_tok),
    )
    assert res.status_code == 403, f"Gerçek admin impersonate yapamamalıydı: {res.status_code} ({res.text})"


def test_gap4_change_password_rejects_same_password(tmp_path: Path):
    """change-password geçici şifreyi yeni şifre olarak kabul etmemeli (400)."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_pw", "PW Şirketi")
    repo.create_user("tenant_pw", "u@pw.test", "PW User", "operator", "TempPass12345!", True, False)

    client = TestClient(app)
    tok = _login(client, "u@pw.test", "TempPass12345!").json()["token"]

    same = client.post(
        "/api/auth/change-password",
        json={"current_password": "TempPass12345!", "new_password": "TempPass12345!"},
        headers=_headers(tok),
    )
    assert same.status_code == 400, f"Aynı şifre 400 ile reddedilmeliydi: {same.status_code} ({same.text})"


def test_gap5_change_password_revokes_other_sessions_and_rate_limits_wrong_current(tmp_path: Path):
    """Şifre değişince diğer oturumlar kapanmalı (mevcut kalır); yanlış mevcut şifre 429 yemeli."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_tenant("tenant_cs", "CS Şirketi")
    repo.create_user("tenant_cs", "u@cs.test", "CS User", "operator", "OldStrongPass1!", False, False)

    client = TestClient(app)
    tok_current = _login(client, "u@cs.test", "OldStrongPass1!").json()["token"]
    tok_other = _login(client, "u@cs.test", "OldStrongPass1!").json()["token"]

    ok = client.post(
        "/api/auth/change-password",
        json={"current_password": "OldStrongPass1!", "new_password": "NewStrongPass2!"},
        headers=_headers(tok_current),
    )
    assert ok.status_code == 200, ok.text
    # Mevcut oturum açık kalmalı
    assert client.get("/api/tenants/tenant_cs/dashboard", headers=_headers(tok_current)).status_code == 200
    # Diğer oturum anında sonlanmış olmalı (401)
    assert client.get("/api/tenants/tenant_cs/dashboard", headers=_headers(tok_other)).status_code == 401

    # Yanlış current_password denemeleri rate-limit (429) vermeli
    statuses = [
        client.post(
            "/api/auth/change-password",
            json={"current_password": "WrongPassword1!", "new_password": "AnotherPass345!"},
            headers=_headers(tok_current),
        ).status_code
        for _ in range(7)
    ]
    assert 429 in statuses, f"Yanlış mevcut şifre 429 vermeliydi: {statuses}"


def test_gap6_last_admin_counts_real_and_demo_admins_separately(tmp_path: Path):
    """Demo admin varken bile şirketin son aktif gerçek admin'i pasife alınamamalı veya düşürülememeli."""
    app = _make_app(tmp_path, demo_mode=True)
    repo = app.state.runtime.repo
    real_admin = repo.create_user(
        "tenant_alpha", "only.real@acme.test", "Tek Gerçek Admin", "admin", "OnlyRealAdmin1!", False, False
    )
    # tenant_alpha içinde zaten 1 demo admin (alpha.admin@example.com) var!
    client = TestClient(app)
    real_tok = _login(client, "only.real@acme.test", "OnlyRealAdmin1!").json()["token"]

    assert client.patch(
        f"/api/users/{real_admin['user_id']}",
        json={"is_active": False},
        headers=_headers(real_tok),
    ).status_code == 409
    assert client.patch(
        f"/api/users/{real_admin['user_id']}",
        json={"role": "approver"},
        headers=_headers(real_tok),
    ).status_code == 409

    # Demo admin için de kendi içinde son aktif demo admin koruması çalışmalı
    demo_admin = repo.get_user_by_email("alpha.admin@example.com")
    assert demo_admin is not None
    demo_tok = _login(client, "alpha.admin@example.com", "", quick_login=True).json()["token"]
    assert client.patch(
        f"/api/users/{demo_admin['user_id']}",
        json={"is_active": False},
        headers=_headers(demo_tok),
    ).status_code == 409

