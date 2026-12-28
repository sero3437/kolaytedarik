# ==============================================================================
# FAZ 6A BAĞIMSIZ İNCELEME DÜZELTME TESTLERİ (TDD)
# Kapsam:
# 1) "Kontrol edildi" denetiminin run_procurement_agent'tan tamamen bağımsız
#    çalışması; ajanın sıralaması kasten bozulduğunda (pahalı teklif seçildiğinde)
#    hem dashboard hem normal onayın bunu yakalaması, override'ın ise çalışması.
# 2) evaluate_live_comparison içinde elenen tedarikçilerin sözleşmelerinin de
#    yüklenmesi (AB-PRD-006 / AB-SUP-1658 teslim süresi 60 gün -> %4 indirim,
#    327.732,48 TL, 341.388,00 TL değil).
# 3) Sözleşme araması hata verdiğinde tüm dashboard'un 500 dönmemesi; yalnızca
#    ilgili kartın "Şu anda kontrol edilemedi" göstermesi, onayın sipariş
#    oluşturmadan ve talebi iptal etmeden net Türkçe mesajla reddedilmesi.
# 4) Normal kullanıcıların .md dosya adı ve CNT- kodu yerine sade Türkçe
#    sözleşme adı + madde görmesi; admin'in tam kaynağı görmeye devam etmesi.
# ==============================================================================

from pathlib import Path

from fastapi.testclient import TestClient

from src.agents import procurement_agent as proc_mod
from src.agents.procurement_agent import evaluate_live_comparison
from src.api.app import create_app
from src.db.import_adventureworks import import_adventureworks_data
from src.db.repository import SQLiteRepository
from src.db.seed import ensure_demo_users, seed_database


def _make_anadolu_app(tmp_path: Path):
    """Temiz tohumlanmış + tenant_anadolu yüklü izole TestClient ve runtime üretir."""
    db_path = tmp_path / "phase6a_fix.db"
    repo = SQLiteRepository(db_path=str(db_path))
    seed_database(repo)
    import_adventureworks_data(repo=repo, data_dir="data/adventureworks")
    ensure_demo_users(repo)
    app = create_app(
        db_path=str(db_path),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma6a_fix"),
        demo_mode=True,
    )
    return TestClient(app), app.state.runtime


def _login(client: TestClient, email: str, password: str = "1234") -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_6a_fix1_independent_verifier_catches_buggy_agent_selection(tmp_path: Path, monkeypatch):
    """Ajanın fiyat sıralaması bozulup en pahalı teklif seçilse bile bağımsız denetçi bunu yakalamalı."""
    client, runtime = _make_anadolu_app(tmp_path)
    op_hdr = _login(client, "anadolu.operator@example.com")
    app_hdr = _login(client, "anadolu.approver@example.com")

    # Önce gerçek akışı başlatıp öneri yapısını al, ardından ajanın kasten bozulmuş (pahalı)
    # seçimini veritabanı oturumuna ve graph'tan bağımsız olarak test et:
    # run_procurement_agent'ı DA kasten bozarak verifier'ın onu HİÇ çağırmadığını kanıtla!
    real_start = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "AB-PRD-001", "use_live_llm": False},
    )
    assert real_start.status_code == 200, real_start.text
    sess = real_start.json()
    thread_id = sess["thread_id"]
    rec = sess["recommendation"]
    # AB-PRD-001 en ucuz: AB-SUP-1602 (194.689,56 veya %8 indirimli 179.114,40 TL),
    # en pahalı: AB-SUP-1514 (219.779,04 TL).
    cheapest_id = rec["selected_supplier_id"]
    cheapest_total = rec["cost_breakdown"]["grand_total"]
    cheapest_name = rec["selected_supplier_name"]
    expensive = max(
        (c for c in rec["compared_suppliers"] if c["status"] in ("selected", "alternative")),
        key=lambda c: float(c["grand_total"]),
    )
    assert expensive["supplier_id"] != cheapest_id

    # Ajanın seçtiği öneriyi kasten pahalı tedarikçiyle değiştir (ters fiyat sıralaması simülasyonu)
    buggy_rec = dict(rec)
    buggy_rec["selected_supplier_id"] = expensive["supplier_id"]
    buggy_rec["selected_supplier_name"] = expensive["supplier_name"]
    buggy_rec["expected_delivery_days"] = expensive["lead_time_days"]
    buggy_rec["cost_breakdown"] = {
        **rec["cost_breakdown"],
        "unit_price": expensive["unit_price"],
        "discount_rate": expensive["discount_rate"],
        "discount_amount": expensive["discount_amount"] or 0.0,
        "subtotal": expensive["subtotal"] or round(expensive["unit_price"] * rec["quantity"], 2),
        "net_total": expensive["net_total"] or round(expensive["grand_total"] / 1.2, 2),
        "tax_amount": expensive["tax_amount"] or round(expensive["grand_total"] - expensive["grand_total"] / 1.2, 2),
        "grand_total": expensive["grand_total"],
    }
    buggy_payload = {**sess, "recommendation": buggy_rec}
    runtime.repo.save_workflow_session(
        thread_id=thread_id,
        tenant_id="tenant_anadolu",
        product_id="AB-PRD-001",
        status="awaiting_approval",
        current_step="awaiting_approval",
        mode="offline",
        initiated_by_user_id=sess["initiated_by_user_id"],
        approved_by_user_id=None,
        payload=buggy_payload,
    )

    # Doğrulayıcının run_procurement_agent'ı ÇAĞIRMADIĞINI kesin olarak kanıtla!
    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("Bağımsız doğrulayıcı run_procurement_agent fonksiyonunu çağırmamalı!")

    monkeypatch.setattr(proc_mod, "run_procurement_agent", _must_not_be_called)

    # 1) Dashboard bozuk öneriyi "Kontrol edildi" DEĞİL "outdated" olarak yakalamalı ve daha ucuzu göstermeli
    dash = client.get("/api/tenants/tenant_anadolu/dashboard", headers=app_hdr)
    assert dash.status_code == 200, dash.text
    dash_sess = next(s for s in dash.json()["sessions"] if s["thread_id"] == thread_id)
    assert dash_sess["verification_status"] == "outdated"
    assert "Kontrol edildi" not in dash_sess["verification_message"]
    assert cheapest_name in dash_sess["verification_message"]
    expected_tr = f"{cheapest_total:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    assert expected_tr in dash_sess["verification_message"]

    # 2) Normal onay (pahalı öneriyle) 409 dönmeli, sipariş oluşturmamalı, talebi kapatmalı
    approve_bad = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": expensive["supplier_id"],
            "expected_grand_total": expensive["grand_total"],
        },
    )
    assert approve_bad.status_code == 409, approve_bad.text
    assert runtime.repo.get_purchase_order_by_thread("tenant_anadolu", thread_id) is None
    assert runtime.repo.get_workflow_session(thread_id)["status"] == "cancelled"

    # 3) Başka bir talepte gerekçeli alternatif tedarikçi seçimi (override) hâlâ çalışmalı!
    start2 = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "AB-PRD-001", "use_live_llm": False},
    )
    assert start2.status_code == 200, start2.text
    t2 = start2.json()["thread_id"]
    rec2 = start2.json()["recommendation"]
    alt2 = next(c for c in rec2["compared_suppliers"] if c["supplier_id"] == expensive["supplier_id"])
    ov_resp = client.post(
        f"/api/workflows/{t2}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": alt2["supplier_id"],
            "override_reason": "Acil üretim için hızlı tedarikçi seçildi.",
            "comment": "Acil üretim için hızlı tedarikçi seçildi.",
            "expected_grand_total": alt2["grand_total"],
        },
    )
    assert ov_resp.status_code == 200, ov_resp.text
    po = runtime.repo.get_purchase_order_by_thread("tenant_anadolu", t2)
    assert po is not None and po.supplier_id == alt2["supplier_id"]


def test_6a_fix2_eliminated_supplier_contract_loaded_in_live_comparison(tmp_path: Path):
    """AB-PRD-006 / AB-SUP-1658 teslim süresi 60 gün olup elense bile %4 sözleşme indirimi korunmalı."""
    _, runtime = _make_anadolu_app(tmp_path)

    with runtime.repo._lock:
        conn = runtime.repo._connect()
        conn.execute(
            "UPDATE supplier_quotes SET lead_time_days = 60 "
            "WHERE tenant_id = 'tenant_anadolu' AND product_id = 'AB-PRD-006' AND supplier_id = 'AB-SUP-1658'"
        )
        conn.commit()
        conn.close()

    live = evaluate_live_comparison(
        repo=runtime.repo,
        store=runtime.store,
        tenant_id="tenant_anadolu",
        product_id="AB-PRD-006",
        quantity=120,
        max_lead_time_days=10,
    )
    snap = live["comparison_snapshot"]
    assert snap is not None
    sup = next(c for c in snap["compared_suppliers"] if c["supplier_id"] == "AB-SUP-1658")
    assert sup["status"] == "filtered_out"
    assert sup["discount_rate"] == 4.0
    assert sup["grand_total"] == 327732.48
    assert "aktif sözleşme indirimi yok" not in (sup["discount_note"] or "").lower()
    assert "Teslim süresi 60 gün, sınır 10 gün" in sup["reason"]


def test_6a_fix3_contract_search_failure_isolates_card_and_blocks_without_cancel(tmp_path: Path, monkeypatch):
    """Sözleşme araması çökerse dashboard 200 kalmalı; onay siparişsiz/iptalsiz reddedilmeli."""
    client, runtime = _make_anadolu_app(tmp_path)
    op_hdr = _login(client, "anadolu.operator@example.com")
    app_hdr = _login(client, "anadolu.approver@example.com")

    start = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "AB-PRD-001", "use_live_llm": False},
    )
    assert start.status_code == 200, start.text
    thread_id = start.json()["thread_id"]
    rec = start.json()["recommendation"]
    alt = next(c for c in rec["compared_suppliers"] if c["status"] == "alternative")

    def _boom(*args, **kwargs):
        raise RuntimeError("Sözleşme arama deposu geçici olarak ulaşılamıyor")

    monkeypatch.setattr(runtime.store, "hybrid_search", _boom)

    # 1) Dashboard 500 DÖNMEMELİ, diğer veriler görünmeli, yalnızca bu kart kontrol edilemedi demeli
    dash = client.get("/api/tenants/tenant_anadolu/dashboard", headers=app_hdr)
    assert dash.status_code == 200, dash.text
    assert len(dash.json()["products"]) >= 35
    sess = next(s for s in dash.json()["sessions"] if s["thread_id"] == thread_id)
    assert sess["verification_status"] == "check_failed"
    assert "Şu anda kontrol edilemedi" in sess["verification_message"]
    assert "Kontrol edildi" not in sess["verification_message"]

    # 2) Normal onay sipariş oluşturmamalı, talebi iptal ETMEMELİ, anlaşılır Türkçe hata dönmeli
    approve = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": rec["selected_supplier_id"],
            "expected_grand_total": rec["cost_breakdown"]["grand_total"],
        },
    )
    assert approve.status_code == 503, approve.text
    assert "kontrol edilemedi" in approve.json()["detail"].lower() or "kontrolü" in approve.json()["detail"].lower()
    assert runtime.repo.get_purchase_order_by_thread("tenant_anadolu", thread_id) is None
    assert runtime.repo.get_workflow_session(thread_id)["status"] == "awaiting_approval"

    # 3) Override onayında da aynı güvenli davranış (503, sipariş yok, iptal yok)
    approve_ov = client.post(
        f"/api/workflows/{thread_id}/decision",
        headers=app_hdr,
        json={
            "decision": "approved",
            "selected_supplier_id": alt["supplier_id"],
            "override_reason": "Hızlı teslimat.",
            "comment": "Hızlı teslimat.",
            "expected_grand_total": alt["grand_total"],
        },
    )
    assert approve_ov.status_code == 503, approve_ov.text
    assert runtime.repo.get_purchase_order_by_thread("tenant_anadolu", thread_id) is None
    assert runtime.repo.get_workflow_session(thread_id)["status"] == "awaiting_approval"


def test_6a_fix4_plain_turkish_contract_source_for_non_admins(tmp_path: Path):
    """Normal kullanıcı .md dosya adı / CNT- kodu yerine sade Türkçe sözleşme adı + madde görmeli; admin tam kaynağı görmeli."""
    client, _ = _make_anadolu_app(tmp_path)
    op_hdr = _login(client, "anadolu.operator@example.com")
    app_hdr = _login(client, "anadolu.approver@example.com")
    adm_hdr = _login(client, "anadolu.admin@example.com")

    start = client.post(
        "/api/workflows/start",
        headers=op_hdr,
        json={"product_id": "AB-PRD-002", "use_live_llm": False},
    )
    assert start.status_code == 200, start.text
    thread_id = start.json()["thread_id"]

    # Normal kullanıcı (approver): sade Türkçe, .md ve CNT- yok!
    dash_app = client.get("/api/tenants/tenant_anadolu/dashboard", headers=app_hdr)
    assert dash_app.status_code == 200, dash_app.text
    sess_app = next(s for s in dash_app.json()["sessions"] if s["thread_id"] == thread_id)
    trakya_app = next(
        c for c in sess_app["live_comparison"]["compared_suppliers"]
        if c["supplier_id"] == "AB-SUP-1678"
    )
    note_app = trakya_app["discount_note"]
    assert "sözleşmesi, Madde 4.2" in note_app
    assert "Trakya Krank" in note_app
    assert ".md" not in note_app
    assert "CNT-" not in note_app
    assert all(".md" not in c and "CNT-" not in c for c in trakya_app["contract_citations"])

    # Admin: tam kaynak adı/kodu korunmalı
    dash_adm = client.get("/api/tenants/tenant_anadolu/dashboard", headers=adm_hdr)
    assert dash_adm.status_code == 200, dash_adm.text
    sess_adm = next(s for s in dash_adm.json()["sessions"] if s["thread_id"] == thread_id)
    trakya_adm = next(
        c for c in sess_adm["live_comparison"]["compared_suppliers"]
        if c["supplier_id"] == "AB-SUP-1678"
    )
    note_adm = trakya_adm["discount_note"]
    assert "anadolu_trakya_krank_2026.md" in note_adm
    assert "CNT-ANADOLU-1678-2026" in note_adm
