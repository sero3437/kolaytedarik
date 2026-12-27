# ==============================================================================
# PHASE 2 PART B TESTLERİ — KALICILIK, CHECKPOINTER, SÖZLEŞME TARİHİ & LOJİSTİK
# (test_phase2b_persistence_contracts_logistics.py)
# ==============================================================================

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.agents.logistics_agent import run_logistics_agent
from src.api.app import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.rag.chunker import parse_and_chunk_contract
from src.rag.embeddings import LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts
from src.schemas.models import ApprovalDecision, CostBreakdown, PurchaseRecommendation
from src.schemas.state import create_initial_state


def _make_app(tmp_path: Path, demo_mode: bool = False):
    return create_app(
        db_path=str(tmp_path / "p2b.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=demo_mode,
    )


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_2b_tenants_backfill_migration_creates_missing_tenants_from_existing_data(tmp_path: Path):
    """Eski DB'de tenants satırı olmayan mevcut tenant_id'ler init_schema sırasında otomatik eklenmeli."""
    db_file = str(tmp_path / "legacy.db")
    repo = SQLiteRepository(db_path=db_file)
    repo.init_schema()
    conn = repo._connect()
    with conn:
        conn.execute(
            """
            INSERT INTO products (
                tenant_id, product_id, name, sku, current_stock,
                reorder_point, target_stock, unit, unit_budget_limit
            ) VALUES ('tenant_legacy', 'PRD-L1', 'Eski Ürün', 'SKU-L1', 5, 10, 50, 'adet', 100.0)
            """
        )
        conn.execute("DELETE FROM tenants WHERE tenant_id = 'tenant_legacy'")
    conn.close()

    # Migration tekrar çalıştığında tenant_legacy tenants tablosuna eklenmiş olmalı
    repo.init_schema()
    tenant = repo.get_tenant("tenant_legacy")
    assert tenant is not None and tenant["tenant_id"] == "tenant_legacy"
    prod = repo.get_product("tenant_legacy", "PRD-L1")
    assert prod is not None and prod.current_stock == 5


def test_2b_db_unique_constraint_and_stale_starting_recovery(tmp_path: Path):
    """Aynı tenant+product için tek aktif talep DB kısıtıyla zorlanmalı; çökmüş 'starting' kurtarılmalı."""
    repo = SQLiteRepository(db_path=str(tmp_path / "wf_unique.db"))
    seed_database(repo)

    assert hasattr(repo, "reserve_workflow_session"), "reserve_workflow_session bulunamadı."

    # 1. aktif talep rezervasyonu başarılı
    repo.reserve_workflow_session("thr-1", "tenant_alpha", "PRD-001", "usr_op1", "offline")
    # Aynı ürün için 2. talep DB kısıtıyla engellenmeli
    with pytest.raises(ValueError):
        repo.reserve_workflow_session("thr-2", "tenant_alpha", "PRD-001", "usr_op1", "offline")

    # Eski (çökmüş) 'starting' kaydı simüle et -> kurtarılabilmeli!
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE workflow_sessions SET status = 'starting', updated_at = ? WHERE thread_id = 'thr-1'",
            (old_ts,),
        )
    conn.close()

    # Şimdi yeni rezervasyon çökmüş 'starting' kaydını failed yapıp geçmeli!
    repo.reserve_workflow_session("thr-3", "tenant_alpha", "PRD-001", "usr_op1", "offline")
    old_row = repo.get_workflow_session("thr-1")
    assert old_row is not None and old_row["status"] == "failed"


def test_2b_restart_preserves_pending_approval_phase1_guards_and_sod(tmp_path: Path):
    """Restart sonrası bekleyen onay, Phase 1 korumaları, user_id ve mal kabul SoD çalışmalı."""
    # --- 1. Sunucu: kullanıcıları ekle ve süreci başlat ---
    app1 = _make_app(tmp_path, demo_mode=False)
    r1 = app1.state.runtime.repo
    op1 = r1.create_user("tenant_alpha", "op1@p2b.test", "Op Bir", "operator", "OpBirPass12345!", False, False)
    op2 = r1.create_user("tenant_alpha", "op2@p2b.test", "Op İki", "operator", "OpIkiPass12345!", False, False)
    appr = r1.create_user("tenant_alpha", "appr@p2b.test", "Müdür", "approver", "MudurPass12345!", False, False)
    c1 = TestClient(app1)
    op1_h = _login(c1, "op1@p2b.test", "OpBirPass12345!")

    st1 = c1.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op1_h)
    assert st1.status_code == 200, st1.text
    tid1 = st1.json()["thread_id"]
    sel_sup = st1.json()["recommendation"]["selected_supplier_id"]
    orig_price = st1.json()["recommendation"]["cost_breakdown"]["unit_price"]

    # --- 2. Sunucu (Restart!): bekleyen talep görünmeli ve Phase 1 korumaları sürmeli ---
    app2 = _make_app(tmp_path, demo_mode=False)
    c2 = TestClient(app2)
    op1_h2 = _login(c2, "op1@p2b.test", "OpBirPass12345!")
    appr_h2 = _login(c2, "appr@p2b.test", "MudurPass12345!")

    dash2 = c2.get("/api/tenants/tenant_alpha/dashboard", headers=appr_h2).json()
    assert any(s["thread_id"] == tid1 and s["status"] == "awaiting_approval" for s in dash2["sessions"])

    # Restart sonrası çift workflow start hâlâ 409
    dup_start = c2.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op1_h2)
    assert dup_start.status_code == 409

    # Fiyat değişti -> bayat onay 409 ve iptal
    conn = app2.state.runtime.repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = ? "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
            (orig_price + 30, sel_sup),
        )
    conn.close()
    assert c2.post(f"/api/workflows/{tid1}/decision", json={"decision": "approved"}, headers=appr_h2).status_code == 409

    # Fiyat eski haline dönse bile iptal edilen talep tekrar onaylanamaz (409)
    conn = app2.state.runtime.repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = ? "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
            (orig_price, sel_sup),
        )
    conn.close()
    assert c2.post(f"/api/workflows/{tid1}/decision", json={"decision": "approved"}, headers=appr_h2).status_code == 409

    # Yeni temiz talep aç ve onayla -> başlatan ve onaylayan user_id DB'ye yazılmalı
    st2 = c2.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op1_h2)
    assert st2.status_code == 200, st2.text
    tid2 = st2.json()["thread_id"]
    dec2 = c2.post(f"/api/workflows/{tid2}/decision", json={"decision": "approved"}, headers=appr_h2)
    assert dec2.status_code == 200, dec2.text
    order_id = dec2.json()["logistics_order"]["order_id"]

    # --- 3. Sunucu (Restart!): başlatan kişi mal kabul YAPAMAZ (SoD DB'den okunmalı!) ---
    app3 = _make_app(tmp_path, demo_mode=False)
    c3 = TestClient(app3)
    op1_h3 = _login(c3, "op1@p2b.test", "OpBirPass12345!")
    op2_h3 = _login(c3, "op2@p2b.test", "OpIkiPass12345!")

    order_db = app3.state.runtime.repo.get_purchase_order("tenant_alpha", order_id)
    assert order_db is not None
    assert order_db.initiated_by_user_id == op1["user_id"]
    assert order_db.approved_by_user_id == appr["user_id"]

    # Başlatan op1 restart sonrası mal kabul yapamaz (403)
    assert c3.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op1_h3).status_code == 403
    # Başka operatör op2 mal kabul yapabilir (200)
    assert c3.post(f"/api/tenants/tenant_alpha/orders/{order_id}/receive", headers=op2_h3).status_code == 200

    # Denetim kayıtları (audit_events) kalıcı olmalı
    events = app3.state.runtime.repo.list_audit_events("tenant_alpha")
    actions = {e["action"] for e in events}
    assert {"workflow_started", "workflow_approved", "order_received"}.issubset(actions)


def test_2b_contract_dates_derive_expired_and_deleted_contract_removed_from_chroma(tmp_path: Path):
    """Bitiş tarihi geçmiş sözleşme 'expired' türetilmeli; silinen sözleşme ChromaDB'den kaldırılmalı."""
    contracts_dir = tmp_path / "contracts"
    contracts_dir.mkdir()
    chroma_dir = str(tmp_path / "chroma")

    past_end = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
    exp_file = contracts_dir / "exp_by_date.md"
    exp_file.write_text(
        f"""---
contract_id: CNT-DATE-EXP
tenant_id: tenant_alpha
supplier_id: SUP-A1
supplier_name: Anadolu Çip
status: active
effective_year: 2026
start_date: 2025-01-01
end_date: {past_end}
product_scope: all
---

## Madde 1: İndirim
100 adet üzeri %15 indirim.
""",
        encoding="utf-8",
    )
    chunks = parse_and_chunk_contract(exp_file)
    assert chunks[0].status == "expired", f"Geçmiş end_date için 'expired' bekleniyordu, gelen: {chunks[0].status}"

    future_end = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%d")
    act_file = contracts_dir / "active_tmp.md"
    act_file.write_text(
        f"""---
contract_id: CNT-TO-DELETE
tenant_id: tenant_alpha
supplier_id: SUP-A1
supplier_name: Anadolu Çip
status: active
effective_year: 2026
start_date: 2026-01-01
end_date: {future_end}
product_scope: all
---

## Madde 1: Silinecek Madde
Özel kampanya metni silinecek.
""",
        encoding="utf-8",
    )

    embedder = LocalDeterministicEmbeddingProvider()
    store1, _ = ingest_contracts(contracts_dir=contracts_dir, persist_directory=chroma_dir, embedding_provider=embedder)
    hits_before = store1.hybrid_search("tenant_alpha", "Silinecek Madde kampanya", active_only=True, top_k=5)
    assert any(h.chunk.contract_id == "CNT-TO-DELETE" for h in hits_before)

    # Dosyayı sil ve yeniden indeksle -> ChromaDB'den de temizlenmiş olmalı!
    act_file.unlink()
    store2, _ = ingest_contracts(contracts_dir=contracts_dir, persist_directory=chroma_dir, embedding_provider=embedder)
    hits_after = store2.hybrid_search("tenant_alpha", "Silinecek Madde kampanya", active_only=True, top_k=5)
    assert not any(h.chunk.contract_id == "CNT-TO-DELETE" for h in hits_after)


def test_2b_logistics_agent_honest_dispatch_note(tmp_path: Path):
    """logistics_agent 'tedarikçiye iletildi' yerine dürüst mesaj üretmeli."""
    repo = SQLiteRepository(db_path=str(tmp_path / "log.db"))
    seed_database(repo)
    state = create_initial_state("tenant_alpha", "PRD-001")
    state["approval"] = ApprovalDecision(status="approved", approver_name="Ahmet Müdür")
    state["recommendation"] = PurchaseRecommendation(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        selected_supplier_id="SUP-A1",
        selected_supplier_name="Anadolu Çip",
        quantity=182,
        cost_breakdown=CostBreakdown(
            unit_price=120.0,
            quantity=182,
            subtotal=21840.0,
            discount_rate=10.0,
            discount_amount=2184.0,
            net_total=19656.0,
            tax_rate=20.0,
            tax_amount=3931.2,
            grand_total=23587.2,
            currency="TRY",
        ),
        expected_delivery_days=5,
        justification="En uygun fiyat.",
    )
    out = run_logistics_agent(state=state, repo=repo, llm=None)
    joined = " ".join(out["audit_log"])
    assert "Sipariş oluşturuldu, tedarikçiye henüz iletilmedi." in joined
    assert "bildirimi iletildi" not in joined


def test_2b_app_js_restores_saved_session_before_navigate_to():
    """Admin /users veya /eval yenilediğinde rol geri yüklenmeden yönlendirme yapılmamalı."""
    js = Path("src/web/app.js").read_text(encoding="utf-8")
    init_section = js[js.index("// İlk açılış"):]
    assert init_section.index("applyAuthSession(") < init_section.index("navigateTo(state.route, false)"), (
        "app.js ilk açılışında navigateTo(state.route, false), applyAuthSession'dan önce çalışıyor!"
    )


# ==============================================================================
# PART B BAĞIMSIZ İNCELEME EKSİKLERİ — GAP 1, 2, 3 REGRESYON TESTLERİ
# ==============================================================================
def test_2b_gap1_contract_dates_evaluated_at_query_time(tmp_path: Path):
    """Sunucu çalışırken süresi dolan sözleşme active_only aramada ve stale check'te yakalanmalı."""
    from datetime import date as real_date

    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    repo.create_user("tenant_alpha", "op@g1.test", "G1 Op", "operator", "G1OpPass123456!", False, False)
    repo.create_user("tenant_alpha", "ap@g1.test", "G1 Ap", "approver", "G1ApPass123456!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@g1.test", "G1OpPass123456!")
    ap_h = _login(client, "ap@g1.test", "G1ApPass123456!")

    # Önce geçerli (end_date='2027-12-31') iken talep başlat -> %10 indirim uygulanır
    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200, st.text
    assert st.json()["recommendation"]["cost_breakdown"]["discount_rate"] == 10.0
    tid = st.json()["thread_id"]

    # Sözleşme ingest sırasında active idi; şimdi Chroma metadata'sında end_date'i geçmişe çekelim
    store = app.state.runtime.store
    past_end = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    chunks = parse_and_chunk_contract(Path("data/contracts/alpha_anadolu_cip_2026.md"))
    # Doğrudan Chroma metadata'sına status='active' ama end_date=dün yaz (ingest sırasında active gibi)
    store._collection.upsert(
        ids=[c.chunk_id for c in chunks],
        documents=[c.text for c in chunks],
        embeddings=store._embedder.embed_documents([c.text for c in chunks]),
        metadatas=[
            {
                "tenant_id": c.tenant_id,
                "contract_id": c.contract_id,
                "supplier_id": c.supplier_id,
                "supplier_name": c.supplier_name,
                "status": "active",
                "effective_year": c.effective_year,
                "clause_number": c.clause_number,
                "title": c.title,
                "source_file": c.source_file,
                "citation": c.citation,
                "product_scope": ",".join(c.product_scope),
                "start_date": "2026-01-01",
                "end_date": past_end,
            }
            for c in chunks
        ],
    )

    # 1) active_only arama bu sözleşmeyi DÖNDÜRMEMELİ
    hits = store.hybrid_search("tenant_alpha", "toplu alım iskonto", supplier_id="SUP-A1", active_only=True, top_k=5)
    assert not any(h.chunk.contract_id == "CNT-ALPHA-A1-2026" for h in hits), (
        f"Süresi dolmuş sözleşme active_only aramadan döndü: {[h.chunk.citation for h in hits]}"
    )

    # 2) Stale-approval yeniden kontrolü indirim 10 -> 0 değişimini yakalayıp 409 dönmeli
    dec = client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=ap_h)
    assert dec.status_code == 409, f"Süresi dolmuş sözleşme onayı engellenmeliydi: {dec.status_code} ({dec.text})"
    assert repo.list_purchase_orders("tenant_alpha") == []
    _ = real_date


def test_2b_gap2_demo_reset_clears_tables_without_closing_or_deleting_file(tmp_path: Path):
    """POST /api/demo/reset checkpoint dosyasını silmemeli; başka bağlantı açıkken de çalışmalı."""
    import sqlite3

    app = _make_app(tmp_path, demo_mode=True)
    client = TestClient(app)
    admin_tok = client.post(
        "/api/auth/login",
        json={"email": "alpha.admin@example.com", "quick_login": True},
    ).json()["token"]
    admin_h = {"Authorization": f"Bearer {admin_tok}"}

    cp_path = app.state.runtime._checkpoint_path
    assert cp_path != ":memory:"

    # Önce bir akış başlatıp checkpoint yazılmasını sağla
    op_tok = client.post(
        "/api/auth/login",
        json={"email": "alpha.operator@example.com", "quick_login": True},
    ).json()["token"]
    st = client.post(
        "/api/workflows/start",
        json={"product_id": "PRD-001"},
        headers={"Authorization": f"Bearer {op_tok}"},
    )
    assert st.status_code == 200

    # İkinci bir SQLite bağlantısı checkpoint dosyasını açık tutsun (Windows WinError 32 simülasyonu)
    second_conn = sqlite3.connect(cp_path)
    try:
        reset_res = client.post("/api/demo/reset", headers=admin_h)
        assert reset_res.status_code == 200, (
            f"Reset ikinci bağlantı açıkken 200 dönmeliydi: {reset_res.status_code} ({reset_res.text})"
        )
        # Reset sonrasında bağlantı açık ve çalışır olmalı -> yeni workflow başlatılabilmeli
        st_after = client.post(
            "/api/workflows/start",
            json={"product_id": "PRD-001"},
            headers={"Authorization": f"Bearer {op_tok}"},
        )
        assert st_after.status_code == 200, st_after.text
    finally:
        second_conn.close()


def test_2b_gap3_retry_recovers_completed_session_when_po_already_exists(tmp_path: Path):
    """PO yazıldıktan sonra session kaydedilmeden hata olursa retry iptal etmemeli; completed yapmalı."""
    app = _make_app(tmp_path, demo_mode=False)
    repo = app.state.runtime.repo
    op = repo.create_user("tenant_alpha", "op@g3.test", "G3 Op", "operator", "G3OpPass123456!", False, False)
    ap = repo.create_user("tenant_alpha", "ap@g3.test", "G3 Ap", "approver", "G3ApPass123456!", False, False)
    client = TestClient(app)
    op_h = _login(client, "op@g3.test", "G3OpPass123456!")
    ap_h = _login(client, "ap@g3.test", "G3ApPass123456!")

    st = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_h)
    assert st.status_code == 200
    tid = st.json()["thread_id"]
    rec = st.json()["recommendation"]

    # PO yazılmış ama workflow_sessions hâlâ 'awaiting_approval' kalmış durumunu simüle et
    created_po = repo.create_purchase_order(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        supplier_id=rec["selected_supplier_id"],
        quantity=rec["quantity"],
        grand_total=rec["cost_breakdown"]["grand_total"],
        currency=rec["cost_breakdown"]["currency"],
        lead_time_days=rec["expected_delivery_days"],
        thread_id=tid,
        initiated_by_user_id=op["user_id"],
        approved_by_user_id=ap["user_id"],
    )

    # Yeniden deneme: PO zaten var -> ASLA 'cancelled' yapmamalı, 'completed' olarak kurtarmalı!
    retry = client.post(f"/api/workflows/{tid}/decision", json={"decision": "approved"}, headers=ap_h)
    assert retry.status_code == 200, f"Mevcut PO kurtarılmalıydı: {retry.status_code} ({retry.text})"
    assert retry.json()["status"] == "completed"
    assert retry.json()["logistics_order"]["order_id"] == created_po.order_id

    saved = repo.get_workflow_session(tid)
    assert saved is not None
    assert saved["status"] == "completed"
    assert saved["approved_by_user_id"] == ap["user_id"]

    # Audit kaydı da eklenmiş olmalı
    events = repo.list_audit_events("tenant_alpha")
    assert any(
        e["resource_id"] == tid and e["actor_user_id"] == ap["user_id"]
        and e["action"] in ("workflow_recovered_completed", "workflow_approved")
        for e in events
    )

