# ==============================================================================
# PHASE 3 PARÇA 3C TESTLERİ — OTOMATİK SİPARİŞ KURTARMA & MOBİL/ERİŞİLEBİLİRLİK
# (test_phase3c_auto_recovery.py)
# ==============================================================================

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.app import create_app


WORKER_KILL_AFTER_PO = r"""
import os, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, tid, token, sup_id, reason, expected_total = sys.argv[1:8]
app = app_module.create_app(
    db_path=db_path,
    contracts_dir="data/contracts",
    chroma_persist_dir=chroma_dir,
    demo_mode=False,
)
repo = app.state.runtime.repo
real_create = repo.create_purchase_order

def kill_after_po(*args, **kwargs):
    res = real_create(*args, **kwargs)
    os._exit(99)
    return res

repo.create_purchase_order = kill_after_po

payload = {"decision": "approved", "expected_grand_total": float(expected_total)}
if sup_id:
    payload["selected_supplier_id"] = sup_id
    payload["override_reason"] = reason

TestClient(app).post(
    f"/api/workflows/{tid}/decision",
    json=payload,
    headers={"Authorization": f"Bearer {token}"},
)
"""


def _setup(tmp_path: Path):
    db_path = str(tmp_path / "p3c.db")
    chroma_dir = str(tmp_path / "chroma")
    app = create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
    repo = app.state.runtime.repo
    op = repo.create_user("tenant_alpha", "op@p3c.test", "Ece Operatör", "operator", "OpP3cPass123!", False, False)
    ap = repo.create_user("tenant_alpha", "ap@p3c.test", "Ahmet Müdür", "approver", "ApP3cPass123!", False, False)
    client = TestClient(app)
    op_tok = client.post("/api/auth/login", json={"email": "op@p3c.test", "password": "OpP3cPass123!"}).json()["token"]
    ap_tok = client.post("/api/auth/login", json={"email": "ap@p3c.test", "password": "ApP3cPass123!"}).json()["token"]
    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers={"Authorization": f"Bearer {op_tok}"})
    assert st.status_code == 200, st.text
    rec = st.json()["recommendation"]
    alt = next(c for c in rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")
    return db_path, chroma_dir, op, ap, op_tok, ap_tok, st.json()["thread_id"], rec, alt


def test_3c_startup_auto_completes_crashed_override_session_without_duplicates(tmp_path: Path):
    """PO yazıldıktan sonra çöken override oturumu sunucu açılışında otomatik completed olmalı."""
    db_path, chroma_dir, op, ap, op_tok, ap_tok, tid, orig_rec, alt = _setup(tmp_path)
    reason_text = "Otomatik kurtarma testi gerekçesi."

    proc = subprocess.run(
        [sys.executable, "-c", WORKER_KILL_AFTER_PO, db_path, chroma_dir, tid, ap_tok, "SUP-A2", reason_text, str(alt["grand_total"])],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 99, proc.stderr

    # Yeniden başlatma: create_app() tek başına awaiting_approval oturumunu completed yapmalı
    app2 = create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
    repo2 = app2.state.runtime.repo
    sess = repo2.get_workflow_session(tid)
    assert sess["status"] == "completed", sess
    assert sess["recommendation"]["selected_supplier_id"] == "SUP-A2"
    assert sess["recommendation"]["cost_breakdown"]["grand_total"] == alt["grand_total"]
    assert sess["original_recommendation"]["selected_supplier_id"] == "SUP-A1"
    assert sess["approved_by_user_id"] == ap["user_id"]

    # Dashboard yüklendiğinde onay kartı listesinde bekleyen olarak görünmemeli; denetim olayı tekrar yazılmamalı
    client2 = TestClient(app2)
    dash = client2.get("/api/tenants/tenant_alpha/dashboard", headers={"Authorization": f"Bearer {ap_tok}"})
    assert dash.status_code == 200
    assert not any(s["status"] == "awaiting_approval" for s in dash.json()["sessions"])

    hist = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap_tok}"}).json()["events"]
    chg_events = [e for e in hist if e["action"] == "supplier_changed"]
    rec_events = [e for e in hist if e["action"] == "workflow_recovered_completed"]
    assert len(chg_events) == 1
    assert chg_events[0]["actor_name"] == "Ahmet Müdür"
    assert reason_text in chg_events[0]["reason"]
    assert len(rec_events) == 1


def test_3c_dashboard_load_auto_completes_session_without_restart(tmp_path: Path):
    """Sunucu açıkken başka süreçte PO yazılıp oturum awaiting_approval kaldıysa dashboard açılışı kapatmalı."""
    db_path, chroma_dir, op, ap, op_tok, ap_tok, tid, orig_rec, alt = _setup(tmp_path)
    app = create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
    repo = app.state.runtime.repo
    client = TestClient(app)

    # Doğrudan PO ekle (diğer sunucu sürecinin PO yazıp oturumu kaydetmeden çöktüğü an)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]
    po = repo.create_purchase_order(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        supplier_id="SUP-A1",
        quantity=orig_rec["quantity"],
        grand_total=orig_total,
        currency="TRY",
        lead_time_days=5,
        thread_id=tid,
        initiated_by_user_id=op["user_id"],
        approved_by_user_id=ap["user_id"],
    )
    assert repo.get_workflow_session(tid)["status"] == "awaiting_approval"

    dash = client.get("/api/tenants/tenant_alpha/dashboard", headers={"Authorization": f"Bearer {ap_tok}"})
    assert dash.status_code == 200, dash.text
    assert not any(s["status"] == "awaiting_approval" for s in dash.json()["sessions"])
    sess = repo.get_workflow_session(tid)
    assert sess["status"] == "completed"
    assert sess["logistics_order"]["order_id"] == po.order_id
    assert sess["approved_by_user_id"] == ap["user_id"]

    # İkinci dashboard çağrısı duplicate denetim kaydı oluşturmamalı
    client.get("/api/tenants/tenant_alpha/dashboard", headers={"Authorization": f"Bearer {ap_tok}"})
    hist = client.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap_tok}"}).json()["events"]
    assert not any(e["action"] == "supplier_changed" for e in hist)
    assert len([e for e in hist if e["action"] == "workflow_recovered_completed"]) == 1


def test_3c_mobile_accessibility_assets_present():
    """Mobil katlanabilir menü, 44px dokunma hedefi, 100dvh ve klavye odağı CSS/HTML'de tanımlı olmalı."""
    html = Path("src/web/index.html").read_text(encoding="utf-8")
    css = Path("src/web/styles.css").read_text(encoding="utf-8")
    assert "mobileMenuToggleBtn" in html
    assert ":focus-visible" in css
    assert "44px" in css
    assert "100dvh" in css


def test_3c_two_process_dashboard_recovery_vs_approval_completion_no_duplicate_audit(tmp_path: Path):
    """
    Bir süreç override siparişini yazıp tamamlama aşamasında beklerken diğer süreç
    dashboard açıp otomatik kurtarma çalıştırırsa; supplier_changed yalnızca 1 kez
    ve workflow_approved / workflow_recovered_completed ikilisinden yalnızca 1'i yazılmalıdır.
    """
    import time

    db_path, chroma_dir, op, ap, op_tok, ap_tok, tid, orig_rec, alt = _setup(tmp_path)
    entered_file = str(tmp_path / "entered_complete.flag")
    go_file = str(tmp_path / "go_complete.flag")

    worker = r"""
import sys, time
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, tid, token, sup_id, reason, expected_total, entered_file, go_file = sys.argv[1:10]
app = app_module.create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
real_create = app.state.runtime.repo.create_purchase_order
def paused_after_po(*args, **kwargs):
    res = real_create(*args, **kwargs)
    Path(entered_file).write_text("ready", encoding="utf-8")
    for _ in range(200):
        if Path(go_file).exists():
            break
        time.sleep(0.05)
    return res
app.state.runtime.repo.create_purchase_order = paused_after_po

TestClient(app).post(
    f"/api/workflows/{tid}/decision",
    json={
        "decision": "approved",
        "selected_supplier_id": sup_id,
        "override_reason": reason,
        "expected_grand_total": float(expected_total),
    },
    headers={"Authorization": f"Bearer {token}"},
)
"""
    proc = subprocess.Popen(
        [
            sys.executable, "-c", worker, db_path, chroma_dir, tid, ap_tok,
            "SUP-A2", "İki süreç yarışı testi", str(alt["grand_total"]), entered_file, go_file,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for _ in range(200):
        if Path(entered_file).exists():
            break
        time.sleep(0.05)
    assert Path(entered_file).exists(), "Worker PO sonrası noktaya ulaşamadı."

    # İkinci süreç dashboard yükleyerek kurtarmayı tetikler
    app2 = create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
    client2 = TestClient(app2)
    dash = client2.get("/api/tenants/tenant_alpha/dashboard", headers={"Authorization": f"Bearer {ap_tok}"})
    assert dash.status_code == 200, dash.text

    Path(go_file).write_text("go", encoding="utf-8")
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err

    hist = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap_tok}"}).json()["events"]
    chg_events = [e for e in hist if e["action"] == "supplier_changed"]
    done_events = [e for e in hist if e["action"] in ("workflow_approved", "workflow_recovered_completed")]
    assert len(chg_events) == 1, f"supplier_changed çift yazıldı: {chg_events}"
    assert len(done_events) == 1, f"Tamamlama olayı çift yazıldı: {done_events}"


def test_3c_login_cleanup_plain_mode_and_mobile_history_cards():
    """Login form temizleme, DEMO_MODE=false sade giriş ve 375px history kartları tanımlı olmalı."""
    html = Path("src/web/index.html").read_text(encoding="utf-8")
    js = Path("src/web/app.js").read_text(encoding="utf-8")
    css = Path("src/web/styles.css").read_text(encoding="utf-8")

    # 1) Şifre temizleme ve autocomplete
    assert 'autocomplete="username"' in html
    assert 'autocomplete="current-password"' in html
    assert 'autocomplete="new-password"' in html
    assert "clearSensitiveFormFields" in js

    # 2) Varsayılan (DEMO_MODE=false) HTML'de RBAC / jüri / demo mail placeholder yok; tek sütun
    assert "jüri sunumu" not in html.lower().split('id="demoaccountspanel"')[0]
    assert "(RBAC)" not in html
    assert 'login-card single-col' in html
    assert 'placeholder="ör. alpha.admin@example.com"' not in html

    # 3) 375px history kartları
    assert 'data-label="Detay / Gerekçe"' in js
    assert "#page-history .table-wrap" in css
