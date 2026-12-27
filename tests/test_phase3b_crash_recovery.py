# ==============================================================================
# PHASE 3B — GERÇEK SÜREÇ ÇÖKMESİ (os._exit) KURTARMA TESTLERİ
# (test_phase3b_crash_recovery.py)
# Amacı: İstek içinde 'try/except' veya temizlik (cleanup) bloğu çalışmadan
# ayrı bir Python sürecini os._exit(99) ile öldürerek 4 farklı kesinti noktasını
# gerçekten doğrulamak:
#   1) before_resume: pending_override yazıldıktan hemen sonra, resume öncesi
#   2) after_approval_before_po: human_approval checkpoint edildikten sonra,
#      create_purchase_order yazılmadan hemen önce (snapshot.next == ('logistics',))
#   3) after_po_written: PO SQLite'a yazıldıktan hemen sonra
#   4) before_session_saved: resume bittikten sonra, workflow_sessions='completed'
#      yazılmadan hemen önce
# ==============================================================================

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app


WORKER_SCRIPT = r"""
import json, os, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, kill_point, mode, tid, token, sup_id, reason, expected_total = sys.argv[1:10]
app = app_module.create_app(
    db_path=db_path,
    contracts_dir="data/contracts",
    chroma_persist_dir=chroma_dir,
    demo_mode=False,
)
repo = app.state.runtime.repo

if kill_point == "before_resume":
    def kill_before_resume(*args, **kwargs):
        os._exit(99)
    app_module.resume_procurement_approval = kill_before_resume
elif kill_point == "after_approval_before_po":
    import sqlite3, time
    cp_path = str(Path(db_path).with_name(f"{Path(db_path).stem}_checkpoints.db"))
    def kill_before_po(*args, **kwargs):
        # SqliteSaver async commit'i diske yazana kadar bekle ki snap.next == ('logistics',) kesin oluşsun
        for _ in range(100):
            conn = sqlite3.connect(cp_path)
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
            finally:
                conn.close()
            if cnt >= 8:
                break
            time.sleep(0.05)
        os._exit(99)
    repo.create_purchase_order = kill_before_po
elif kill_point == "after_po_written":
    real_create = repo.create_purchase_order
    def kill_after_po(*args, **kwargs):
        res = real_create(*args, **kwargs)
        os._exit(99)
        return res
    repo.create_purchase_order = kill_after_po
elif kill_point == "before_session_saved":
    def kill_before_completed(*args, **kwargs):
        os._exit(99)
    repo.complete_workflow_session_and_audit = kill_before_completed

payload = {"decision": "approved", "expected_grand_total": float(expected_total)}
if mode == "override":
    payload["selected_supplier_id"] = sup_id
    payload["override_reason"] = reason

client = TestClient(app)
client.post(f"/api/workflows/{tid}/decision", json=payload, headers={"Authorization": f"Bearer {token}"})
sys.exit(0)
"""


def _setup_app(tmp_path: Path):
    db_path = str(tmp_path / "crash.db")
    chroma_dir = str(tmp_path / "chroma")
    app = create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
    repo = app.state.runtime.repo
    op = repo.create_user("tenant_alpha", "op@crash.test", "Ece Operatör", "operator", "OpCrashPass123!", False, False)
    ap1 = repo.create_user("tenant_alpha", "ap1@crash.test", "Birinci Müdür", "approver", "Ap1CrashPass12!", False, False)
    ap2 = repo.create_user("tenant_alpha", "ap2@crash.test", "İkinci Müdür", "approver", "Ap2CrashPass12!", False, False)
    client = TestClient(app)
    op_tok = client.post("/api/auth/login", json={"email": "op@crash.test", "password": "OpCrashPass123!"}).json()["token"]
    ap1_tok = client.post("/api/auth/login", json={"email": "ap1@crash.test", "password": "Ap1CrashPass12!"}).json()["token"]
    ap2_tok = client.post("/api/auth/login", json={"email": "ap2@crash.test", "password": "Ap2CrashPass12!"}).json()["token"]
    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers={"Authorization": f"Bearer {op_tok}"})
    assert st.status_code == 200, st.text
    rec = st.json()["recommendation"]
    alt = next(c for c in rec["compared_suppliers"] if c["supplier_id"] == "SUP-A2")
    return db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, st.json()["thread_id"], rec, alt


def _run_kill(db_path, chroma_dir, kill_point, mode, tid, token, sup_id, reason, expected_total):
    proc = subprocess.run(
        [
            sys.executable, "-c", WORKER_SCRIPT,
            db_path, chroma_dir, kill_point, mode, tid, token, sup_id, reason, str(expected_total),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 99, f"Expected os._exit(99), got {proc.returncode}\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def _restart_app(db_path: str, chroma_dir: str):
    return create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)


def test_crash_after_approval_checkpoint_before_po_override_then_approve_normal(tmp_path: Path):
    """Override onayı checkpoint edilip PO yazılmadan süreç ölürse; restart sonrası normal onay SUP-A1 açmalı."""
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]

    _run_kill(db_path, chroma_dir, "after_approval_before_po", "override", tid, ap1_tok, "SUP-A2", "Kesintiye uğrayan override", alt["grand_total"])

    app2 = _restart_app(db_path, chroma_dir)
    repo2 = app2.state.runtime.repo
    assert repo2.list_purchase_orders("tenant_alpha") == []
    assert repo2.get_workflow_session(tid)["status"] == "awaiting_approval"
    snap = app2.state.runtime.offline_graph.get_state({"configurable": {"thread_id": tid}})
    assert "logistics" in (snap.next or ()), f"Beklenen logistics noktası, gelen: {snap.next}"

    client2 = TestClient(app2)
    res = client2.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved", "comment": "Normal onay ile devam edildi.", "expected_grand_total": orig_total},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    assert res.status_code == 200, res.text
    po = res.json()["logistics_order"]
    assert po["supplier_id"] == "SUP-A1"
    assert po["grand_total"] == orig_total
    assert po["approved_by_user_id"] == ap2["user_id"]
    assert len(repo2.list_purchase_orders("tenant_alpha")) == 1

    events = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    assert not any(e["action"] == "supplier_changed" for e in events)
    ap_ev = next(e for e in events if e["action"] == "workflow_approved")
    assert ap_ev["actor_name"] == "İkinci Müdür"
    assert "Normal onay" in ap_ev["reason"]


def test_crash_after_approval_checkpoint_before_po_normal_then_approve_override(tmp_path: Path):
    """Normal onay checkpoint edilip PO yazılmadan süreç ölürse; restart sonrası override SUP-A2 açmalı."""
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]

    _run_kill(db_path, chroma_dir, "after_approval_before_po", "normal", tid, ap1_tok, "SUP-A1", "", orig_total)

    app2 = _restart_app(db_path, chroma_dir)
    repo2 = app2.state.runtime.repo
    assert repo2.list_purchase_orders("tenant_alpha") == []
    snap = app2.state.runtime.offline_graph.get_state({"configurable": {"thread_id": tid}})
    assert "logistics" in (snap.next or ())

    client2 = TestClient(app2)
    res = client2.post(
        f"/api/workflows/{tid}/decision",
        json={
            "decision": "approved",
            "selected_supplier_id": "SUP-A2",
            "override_reason": "Yeni kararla hızlı tedarikçi seçildi.",
            "comment": "Yeni kararla hızlı tedarikçi seçildi.",
            "expected_grand_total": alt["grand_total"],
        },
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    assert res.status_code == 200, res.text
    po = res.json()["logistics_order"]
    assert po["supplier_id"] == "SUP-A2"
    assert po["grand_total"] == alt["grand_total"]
    assert po["approved_by_user_id"] == ap2["user_id"]
    assert len(repo2.list_purchase_orders("tenant_alpha")) == 1

    events = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    chg = next(e for e in events if e["action"] == "supplier_changed")
    assert chg["actor_name"] == "İkinci Müdür"
    assert "Yeni kararla" in chg["reason"]
    ap_ev = next(e for e in events if e["action"] == "workflow_approved")
    assert ap_ev["actor_name"] == "İkinci Müdür"


def test_crash_after_approval_checkpoint_before_po_then_reject_and_restart(tmp_path: Path):
    """Onay checkpoint edilip PO yazılmadan süreç ölürse; restart sonrası reddetme çalışmalı ve yeni talep açılabilmeli."""
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)

    _run_kill(db_path, chroma_dir, "after_approval_before_po", "override", tid, ap1_tok, "SUP-A2", "Kesilen override", alt["grand_total"])

    app2 = _restart_app(db_path, chroma_dir)
    repo2 = app2.state.runtime.repo
    client2 = TestClient(app2)

    rej = client2.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "rejected", "comment": "Bütçe yeniden incelenecek."},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"
    assert repo2.list_purchase_orders("tenant_alpha") == []

    events = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    rej_ev = next(e for e in events if e["action"] == "workflow_rejected")
    assert rej_ev["actor_name"] == "İkinci Müdür"
    assert "Bütçe yeniden" in rej_ev["reason"]
    assert not any(e["action"] == "supplier_changed" for e in events)

    st2 = client2.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers={"Authorization": f"Bearer {op_tok}"})
    assert st2.status_code == 200, st2.text
    assert st2.json()["status"] == "awaiting_approval"


@pytest.mark.parametrize("kill_point", ["after_po_written", "before_session_saved"])
def test_crash_after_override_po_written_recovers_real_decision(tmp_path: Path, kill_point: str):
    """PO yazıldıktan sonra (checkpoint veya session kaydı öncesi) süreç ölürse gerçek karar kurtarılmalı."""
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    reason_text = "Çökme öncesi gerçek override gerekçesi."

    _run_kill(db_path, chroma_dir, kill_point, "override", tid, ap1_tok, "SUP-A2", reason_text, alt["grand_total"])

    # Çökme anında doğrudan DB'ye bak: PO var, oturum henüz awaiting_approval
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE tenant_id = 'tenant_alpha'").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM workflow_sessions WHERE thread_id = ?", (tid,)).fetchone()[0] == "awaiting_approval"
    finally:
        conn.close()

    # Parça 3C kuralı: Sunucu açılışında PO'su yazılmış oturum otomatik 'completed' olarak kurtarılır
    app2 = _restart_app(db_path, chroma_dir)
    repo2 = app2.state.runtime.repo
    assert len(repo2.list_purchase_orders("tenant_alpha")) == 1
    body = repo2.get_workflow_session(tid)
    assert body["status"] == "completed"
    assert body["logistics_order"]["supplier_id"] == "SUP-A2"
    assert body["logistics_order"]["grand_total"] == alt["grand_total"]
    assert body["recommendation"]["selected_supplier_id"] == "SUP-A2"
    assert body["original_recommendation"]["selected_supplier_id"] == "SUP-A1"
    assert body["approved_by_user_id"] == ap1["user_id"]

    # Otomatik tamamlanmış talebe tekrar karar gönderilmesi 409 ile reddedilir (çift kayıt oluşmaz)
    client2 = TestClient(app2)
    dup_res = client2.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved"},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    assert dup_res.status_code == 409, dup_res.text

    events = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    chg_list = [e for e in events if e["action"] == "supplier_changed"]
    assert len(chg_list) == 1
    chg = chg_list[0]
    assert chg["actor_name"] == "Birinci Müdür"
    assert chg["details"]["selected_supplier_name"] == "Hızlı Elektronik Ltd."
    assert reason_text in chg["reason"]


def test_crash_before_resume_does_not_leak_pending_override_into_new_decision(tmp_path: Path):
    """Resume öncesi süreç ölürse yarım kalan pending_override yeni normal onaya sızmamalı."""
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]

    _run_kill(db_path, chroma_dir, "before_resume", "override", tid, ap1_tok, "SUP-A2", "Yarım kalan override", alt["grand_total"])

    app2 = _restart_app(db_path, chroma_dir)
    repo2 = app2.state.runtime.repo
    assert repo2.list_purchase_orders("tenant_alpha") == []
    client2 = TestClient(app2)

    ok = client2.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "approved", "comment": "Normal onay verildi.", "expected_grand_total": orig_total},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    assert ok.status_code == 200, ok.text
    po = ok.json()["logistics_order"]
    assert po["supplier_id"] == "SUP-A1"
    assert po["grand_total"] == orig_total
    assert po["approved_by_user_id"] == ap2["user_id"]
    assert "pending_override" not in ok.json()

    events = client2.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    assert not any(e["action"] == "supplier_changed" for e in events)
    ap_ev = next(e for e in events if e["action"] == "workflow_approved")
    assert ap_ev["actor_name"] == "İkinci Müdür"
    assert "Normal onay" in ap_ev["reason"]


@pytest.mark.parametrize("ckpt_state", ["human_approval", "logistics", "ended_human_approved"])
@pytest.mark.parametrize("new_action", ["approve", "override", "reject"])
def test_all_three_checkpoint_states_accept_new_decision(tmp_path: Path, ckpt_state: str, new_action: str):
    """
    Oturum 'awaiting_approval' ve DB'de PO yokken hangi checkpoint kaydedilmiş olursa
    olsun (human_approval, logistics, veya next==() + current_step='human_approved')
    yeni karar (approve, override, reject) uygulanabilmelidir.
    """
    from src.schemas.models import ApprovalDecision

    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]
    app = _restart_app(db_path, chroma_dir)
    graph = app.state.runtime.offline_graph
    cfg = {"configurable": {"thread_id": tid}}

    if ckpt_state == "logistics":
        graph.update_state(
            cfg,
            {
                "approval": ApprovalDecision(status="approved", approver_name="Birinci Müdür", approver_user_id=ap1["user_id"]),
                "current_step": "human_approved",
                "logistics_order": None,
            },
            as_node="human_approval",
        )
        assert "logistics" in (graph.get_state(cfg).next or ())
    elif ckpt_state == "ended_human_approved":
        # 3. durum: snapshot.next == (), current_step == 'human_approved', logistics_order is None, PO yok
        graph.update_state(
            cfg,
            {
                "approval": ApprovalDecision(status="approved", approver_name="Birinci Müdür", approver_user_id=ap1["user_id"]),
                "current_step": "human_approved",
                "logistics_order": None,
            },
            as_node="reject_order",
        )
        snap = graph.get_state(cfg)
        assert snap.next == ()
        assert snap.values["current_step"] == "human_approved"
        assert snap.values["logistics_order"] is None
    else:
        assert "human_approval" in (graph.get_state(cfg).next or ())

    client = TestClient(app)
    repo = app.state.runtime.repo
    if new_action == "approve":
        res = client.post(
            f"/api/workflows/{tid}/decision",
            json={"decision": "approved", "comment": "Kesin onay", "expected_grand_total": orig_total},
            headers={"Authorization": f"Bearer {ap2_tok}"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["logistics_order"]["supplier_id"] == "SUP-A1"
        assert res.json()["logistics_order"]["grand_total"] == orig_total
        assert len(repo.list_purchase_orders("tenant_alpha")) == 1
    elif new_action == "override":
        res = client.post(
            f"/api/workflows/{tid}/decision",
            json={
                "decision": "approved",
                "selected_supplier_id": "SUP-A2",
                "override_reason": "Hızlı teslimat seçildi.",
                "expected_grand_total": alt["grand_total"],
            },
            headers={"Authorization": f"Bearer {ap2_tok}"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["logistics_order"]["supplier_id"] == "SUP-A2"
        assert res.json()["logistics_order"]["grand_total"] == alt["grand_total"]
        assert len(repo.list_purchase_orders("tenant_alpha")) == 1
    else:
        res = client.post(
            f"/api/workflows/{tid}/decision",
            json={"decision": "rejected", "comment": "Talep reddedildi."},
            headers={"Authorization": f"Bearer {ap2_tok}"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "rejected"
        assert repo.list_purchase_orders("tenant_alpha") == []
        st2 = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers={"Authorization": f"Bearer {op_tok}"})
        assert st2.status_code == 200, st2.text


def test_real_os_exit_inside_create_po_repeated_10_times(tmp_path: Path):
    """Gerçek os._exit(99) create_purchase_order içinde 10 kez tekrarlandığında hiçbiri 409 kilidinde kalmamalı."""
    raw_kill_worker = r"""
import os, sys
from pathlib import Path
from fastapi.testclient import TestClient
sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, tid, token, expected_total = sys.argv[1:6]
app = app_module.create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
app.state.runtime.repo.create_purchase_order = lambda *a, **kw: os._exit(99)
TestClient(app).post(
    f"/api/workflows/{tid}/decision",
    json={"decision": "approved", "expected_grand_total": float(expected_total)},
    headers={"Authorization": f"Bearer {token}"},
)
"""
    for i in range(10):
        sub_tmp = tmp_path / f"run_{i}"
        sub_tmp.mkdir()
        db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(sub_tmp)
        orig_total = orig_rec["cost_breakdown"]["grand_total"]
        proc = subprocess.run(
            [sys.executable, "-c", raw_kill_worker, db_path, chroma_dir, tid, ap1_tok, str(orig_total)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 99, f"run {i}: rc={proc.returncode} err={proc.stderr}"
        app2 = _restart_app(db_path, chroma_dir)
        res = TestClient(app2).post(
            f"/api/workflows/{tid}/decision",
            json={"decision": "approved", "expected_grand_total": orig_total},
            headers={"Authorization": f"Bearer {ap2_tok}"},
        )
        assert res.status_code == 200, f"run {i}: {res.status_code} {res.text}"
        assert res.json()["logistics_order"]["supplier_id"] == "SUP-A1"
        assert len(app2.state.runtime.repo.list_purchase_orders("tenant_alpha")) == 1


def test_two_process_race_approve_vs_reject_reject_wins(tmp_path: Path):
    """
    İki ayrı süreç yarışı (Red kazanır): Sunucu A onaylayıp PO yazmadan önce beklerken
    Sunucu B reddeder. Yalnızca red (200) başarılı olmalı; onay 409 dönmeli, sipariş
    oluşmamalı ve geçmişte 'workflow_approved' veya 'supplier_changed' olmamalı.
    """
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]
    entered_file = str(tmp_path / "entered_a.flag")
    go_file = str(tmp_path / "go_a.flag")

    worker_a = r"""
import json, sys, time
from pathlib import Path
from fastapi.testclient import TestClient
sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, tid, token, expected_total, entered_file, go_file = sys.argv[1:8]
app = app_module.create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
real_create = app.state.runtime.repo.create_purchase_order
def paused_create(*args, **kwargs):
    Path(entered_file).write_text("ready", encoding="utf-8")
    for _ in range(200):
        if Path(go_file).exists():
            break
        time.sleep(0.05)
    return real_create(*args, **kwargs)
app.state.runtime.repo.create_purchase_order = paused_create

res = TestClient(app).post(
    f"/api/workflows/{tid}/decision",
    json={"decision": "approved", "expected_grand_total": float(expected_total)},
    headers={"Authorization": f"Bearer {token}"},
)
print(json.dumps({"status": res.status_code, "text": res.text}))
"""
    proc_a = subprocess.Popen(
        [sys.executable, "-c", worker_a, db_path, chroma_dir, tid, ap1_tok, str(orig_total), entered_file, go_file],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    import time
    for _ in range(200):
        if Path(entered_file).exists():
            break
        time.sleep(0.05)
    assert Path(entered_file).exists(), "Worker A create_purchase_order noktasına ulaşamadı."

    # Sunucu B aynı veritabanına bağlanıp reddeder
    app_b = _restart_app(db_path, chroma_dir)
    client_b = TestClient(app_b)
    res_b = client_b.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "rejected", "comment": "Sunucu B reddetti."},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    # Sunucu A'yı serbest bırak
    Path(go_file).write_text("go", encoding="utf-8")
    out_a, err_a = proc_a.communicate(timeout=30)
    assert proc_a.returncode == 0, err_a
    res_a = json.loads(out_a.strip().splitlines()[-1])

    assert res_b.status_code == 200, res_b.text
    assert res_a["status"] == 409, res_a
    assert app_b.state.runtime.repo.list_purchase_orders("tenant_alpha") == []
    events = client_b.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    actions = [e["action"] for e in events]
    assert "workflow_rejected" in actions
    assert "workflow_approved" not in actions
    assert "supplier_changed" not in actions


def test_two_process_race_approve_vs_reject_approve_wins(tmp_path: Path):
    """
    İki ayrı süreç yarışı (Onay kazanır): Sunucu A siparişi DB'ye yazdıktan sonra
    oturum kaydedilmeden beklerken Sunucu B reddeder. Red 409 dönmeli ve geçmişte
    'workflow_rejected' olmamalı.
    """
    db_path, chroma_dir, op, ap1, ap2, op_tok, ap1_tok, ap2_tok, tid, orig_rec, alt = _setup_app(tmp_path)
    orig_total = orig_rec["cost_breakdown"]["grand_total"]
    entered_file = str(tmp_path / "entered_a2.flag")
    go_file = str(tmp_path / "go_a2.flag")

    worker_a = r"""
import json, sys, time
from pathlib import Path
from fastapi.testclient import TestClient
sys.path.insert(0, str(Path.cwd()))
import src.api.app as app_module

db_path, chroma_dir, tid, token, expected_total, entered_file, go_file = sys.argv[1:8]
app = app_module.create_app(db_path=db_path, contracts_dir="data/contracts", chroma_persist_dir=chroma_dir, demo_mode=False)
real_complete = app.state.runtime.repo.complete_workflow_session_and_audit
def paused_complete(*args, **kwargs):
    Path(entered_file).write_text("ready", encoding="utf-8")
    for _ in range(200):
        if Path(go_file).exists():
            break
        time.sleep(0.05)
    return real_complete(*args, **kwargs)
app.state.runtime.repo.complete_workflow_session_and_audit = paused_complete

res = TestClient(app).post(
    f"/api/workflows/{tid}/decision",
    json={"decision": "approved", "expected_grand_total": float(expected_total)},
    headers={"Authorization": f"Bearer {token}"},
)
print(json.dumps({"status": res.status_code, "text": res.text}))
"""
    proc_a = subprocess.Popen(
        [sys.executable, "-c", worker_a, db_path, chroma_dir, tid, ap1_tok, str(orig_total), entered_file, go_file],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    import time
    for _ in range(200):
        if Path(entered_file).exists():
            break
        time.sleep(0.05)
    assert Path(entered_file).exists(), "Worker A save_workflow_session noktasına ulaşamadı."

    app_b = _restart_app(db_path, chroma_dir)
    client_b = TestClient(app_b)
    res_b = client_b.post(
        f"/api/workflows/{tid}/decision",
        json={"decision": "rejected", "comment": "Geç kalan red."},
        headers={"Authorization": f"Bearer {ap2_tok}"},
    )
    Path(go_file).write_text("go", encoding="utf-8")
    out_a, err_a = proc_a.communicate(timeout=30)
    assert proc_a.returncode == 0, err_a
    res_a = json.loads(out_a.strip().splitlines()[-1])

    assert res_a["status"] == 200, res_a
    assert res_b.status_code == 409, res_b.text
    assert len(app_b.state.runtime.repo.list_purchase_orders("tenant_alpha")) == 1
    events = client_b.get("/api/tenants/tenant_alpha/history", headers={"Authorization": f"Bearer {ap2_tok}"}).json()["events"]
    actions = [e["action"] for e in events]
    done_events = [a for a in actions if a in ("workflow_approved", "workflow_recovered_completed")]
    assert len(done_events) == 1, f"Tamamlama olayı tam 1 kez olmalı: {actions}"
    assert "workflow_rejected" not in actions
