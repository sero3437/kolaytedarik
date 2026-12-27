# ==============================================================================
# PHASE 4 PARÇA 4B TESTLERİ — 12 KURGUSAL SÖZLEŞME, DEMO HESAPLAR & SENARYO
# (test_phase4b_contracts_and_demo.py)
# Amacı:
# - tenant_anadolu için oluşturulan 12 kurgusal Türkçe sözleşmenin
#   kademeli eşik, süresi dolmuş sözleşme, ürüne özel kapsam ve indirimsiz
#   ödeme koşulu kurallarını gerçek iş akışında doğrulamak.
# - AB-PRD-036 (Kadro Boyası — Siyah) ürününün dürüst bütçe aşımı gerekçesiyle
#   engellendiğini kanıtlamak.
# - anadolu.*@example.com demo hesaplarının yalnızca DEMO_MODE=true ve
#   tenant_anadolu mevcutken açıldığını, diğer şirketlerin/eval'in etkilenmediğini
#   doğrulamak.
# ==============================================================================

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.db.import_adventureworks import import_adventureworks_data
from src.db.repository import SQLiteRepository
from src.db.seed import ensure_demo_users, seed_database
from src.eval import run_evaluation_suite
from src.rag import LocalDeterministicEmbeddingProvider, ingest_contracts, load_all_contract_chunks


def _prepare_anadolu_db(tmp_path: Path) -> Path:
    """Ana veritabanına dokunmadan geçici bir kopyada tenant_anadolu verisini hazırlar."""
    dst = tmp_path / "phase4b_copy.db"
    shutil.copy2("data/procurement.db", dst)
    repo = SQLiteRepository(db_path=str(dst))
    import_adventureworks_data(repo=repo, data_dir="data/adventureworks")
    return dst


def _login_token(client: TestClient, email: str, password: str = "1234") -> str:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return res.json()["token"]


def test_4b_twelve_anadolu_contracts_isolated_and_base_dir_untouched():
    """data/contracts yalnızca 11 temel madde içermeli; data/contracts/anadolu 12 kurgusal sözleşme barındırmalı."""
    base_chunks = load_all_contract_chunks("data/contracts")
    assert len(base_chunks) == 11
    assert all(c.tenant_id in ("tenant_alpha", "tenant_beta") for c in base_chunks)

    anadolu_dir = Path("data/contracts/anadolu")
    md_files = sorted(anadolu_dir.glob("*.md"))
    assert len(md_files) == 12

    anadolu_chunks = load_all_contract_chunks(anadolu_dir)
    contract_ids = {c.contract_id for c in anadolu_chunks}
    assert len(contract_ids) == 12
    assert all(c.tenant_id == "tenant_anadolu" for c in anadolu_chunks)

    for md in md_files:
        text = md.read_text(encoding="utf-8")
        assert "kurgusal" in text.lower(), f"Kurgusal uyarısı eksik: {md.name}"

    expired_ids = {c.contract_id for c in anadolu_chunks if c.status == "expired"}
    assert "CNT-ANADOLU-1602-2024" in expired_ids
    assert "CNT-ANADOLU-1654-2024" in expired_ids
    assert "CNT-ANADOLU-1692-2025" in expired_ids


def test_4b_demo_users_created_only_when_demo_mode_and_anadolu_present(tmp_path: Path):
    """anadolu.*@example.com hesapları yalnızca tenant_anadolu varken ve DEMO_MODE=true iken oluşmalı."""
    # tenant_anadolu OLMADAN demo kullanıcılar: anadolu hesapları oluşmamalı
    empty_db = tmp_path / "no_anadolu.db"
    repo_plain = SQLiteRepository(db_path=str(empty_db))
    seed_database(repo_plain)
    ensure_demo_users(repo_plain)
    assert repo_plain.get_user_by_email("anadolu.admin@example.com") is None
    assert repo_plain.get_user_by_email("alpha.admin@example.com") is not None

    # tenant_anadolu VAR ama DEMO_MODE=false: anadolu demo hesapları oluşmamalı
    db_off = _prepare_anadolu_db(tmp_path)
    app_off = create_app(
        db_path=str(db_off),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_off"),
        demo_mode=False,
    )
    assert app_off.state.runtime.repo.get_user_by_email("anadolu.admin@example.com") is None

    # tenant_anadolu VAR ve DEMO_MODE=true: 4 demo kullanıcı oluşmalı ve giriş yapabilmeli
    app_on = create_app(
        db_path=str(db_off),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_on"),
        demo_mode=True,
    )
    client_on = TestClient(app_on)
    accounts_res = client_on.get("/api/auth/accounts")
    assert accounts_res.status_code == 200
    emails = {a["email"] for a in accounts_res.json()["accounts"]}
    expected_emails = {
        "anadolu.admin@example.com",
        "anadolu.approver@example.com",
        "anadolu.operator@example.com",
        "anadolu.viewer@example.com",
    }
    assert expected_emails.issubset(emails)
    for email in expected_emails:
        assert _login_token(client_on, email, "1234")

    # DEMO_MODE=false yeniden açılınca demo oturumu çalışmamalı
    app_off_again = create_app(
        db_path=str(db_off),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_off2"),
        demo_mode=False,
    )
    client_off_again = TestClient(app_off_again)
    blocked = client_off_again.post("/api/auth/login", json={"email": "anadolu.admin@example.com", "password": "1234"})
    assert blocked.status_code in (401, 403)


def test_4b_contract_discounts_expired_scope_and_tradeoffs(tmp_path: Path):
    """Kademeli iskonto, süresi dolmuş kampanya, ürüne özel kapsam ve ucuz-yavaş/pahalı-hızlı seçimi doğrulanmalı."""
    db_path = _prepare_anadolu_db(tmp_path)
    app = create_app(
        db_path=str(db_path),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=True,
    )
    client = TestClient(app)
    op_tok = _login_token(client, "anadolu.operator@example.com")
    headers = {"Authorization": f"Bearer {op_tok}"}

    # Sözleşme arşivi API üzerinden 12 sözleşmeyi görmeli ve .md indirilebilmeli
    contracts_res = client.get("/api/tenants/tenant_anadolu/contracts", headers=headers)
    assert contracts_res.status_code == 200, contracts_res.text
    assert len(contracts_res.json()["contracts"]) == 12
    dl_res = client.get(
        "/api/tenants/tenant_anadolu/contracts/CNT-ANADOLU-1602-2026?download=true",
        headers=headers,
    )
    assert dl_res.status_code == 200
    assert "%8 iskonto" in dl_res.text

    # AB-PRD-001 (req=130):
    # - AB-SUP-1602: %8 (100+ eşiği geçti; %15 geçmedi; 2024 %25 süresi doldu)
    # - AB-SUP-1604: %0 (yalnızca 45 gün vade)
    # - AB-SUP-1514: %0 (250+ eşiği geçmedi)
    wf1 = client.post("/api/workflows/start", json={"product_id": "AB-PRD-001"}, headers=headers)
    assert wf1.status_code == 200, wf1.text
    body1 = wf1.json()
    assert body1["status"] == "awaiting_approval"
    compared1 = {c["supplier_id"]: c for c in body1["recommendation"]["compared_suppliers"]}
    assert compared1["AB-SUP-1602"]["discount_rate"] == 8.0
    assert compared1["AB-SUP-1604"]["discount_rate"] == 0.0
    assert compared1["AB-SUP-1514"]["discount_rate"] == 0.0
    assert compared1["AB-SUP-1602"]["status"] == "selected"
    assert compared1["AB-SUP-1514"]["status"] == "alternative"

    # Tüm 6 demo ürününde indirim sonrası ucuz-yavaş ve pahalı-hızlı uygun seçenek kalmalı (>= 3 şartı)
    tradeoff_ok = 0
    for pid in ("AB-PRD-001", "AB-PRD-002", "AB-PRD-003", "AB-PRD-004", "AB-PRD-005", "AB-PRD-006"):
        if pid == "AB-PRD-001":
            rec = body1["recommendation"]
        else:
            r = client.post("/api/workflows/start", json={"product_id": pid}, headers=headers)
            assert r.status_code == 200, f"{pid}: {r.text}"
            assert r.json()["status"] == "awaiting_approval", f"{pid}: {r.json()}"
            rec = r.json()["recommendation"]
        eligible = [c for c in rec["compared_suppliers"] if c["status"] in ("selected", "alternative")]
        if len(eligible) >= 2:
            cheapest = min(eligible, key=lambda c: c["grand_total"])
            fastest = min(eligible, key=lambda c: c["lead_time_days"])
            if cheapest["supplier_id"] != fastest["supplier_id"] and fastest["lead_time_days"] < cheapest["lead_time_days"]:
                tradeoff_ok += 1
        if pid == "AB-PRD-002":
            by_sup = {c["supplier_id"]: c for c in rec["compared_suppliers"]}
            assert by_sup["AB-SUP-1678"]["discount_rate"] == 6.0
            assert by_sup["AB-SUP-1578"]["discount_rate"] == 0.0
        if pid == "AB-PRD-003":
            by_sup = {c["supplier_id"]: c for c in rec["compared_suppliers"]}
            assert by_sup["AB-SUP-1498"]["discount_rate"] == 5.0
        if pid == "AB-PRD-005":
            by_sup = {c["supplier_id"]: c for c in rec["compared_suppliers"]}
            assert by_sup["AB-SUP-1696"]["discount_rate"] == 7.0
        if pid == "AB-PRD-006":
            by_sup = {c["supplier_id"]: c for c in rec["compared_suppliers"]}
            # 100+ (%4) uygulanmalı, 300+ (%11) uygulanmamalı
            assert by_sup["AB-SUP-1658"]["discount_rate"] == 4.0
        if pid == "AB-PRD-004":
            by_sup = {c["supplier_id"]: c for c in rec["compared_suppliers"]}
            # 2024 %18 kampanyası süresi dolduğu için uygulanmamalı
            assert by_sup["AB-SUP-1654"]["discount_rate"] == 0.0
            assert by_sup["AB-SUP-1646"]["discount_rate"] == 0.0
    assert tradeoff_ok >= 3, f"İndirim sonrası trade-off sayısı={tradeoff_ok}"

    # Ürün kapsamı kontrolü: AB-PRD-005'e özel %7 indirim AB-PRD-011'e (aynı tedarikçi AB-SUP-1696) sızmamalı
    from src.agents.contract_agent import extract_clauses_deterministic
    from src.agents.procurement_agent import _match_supplier_contract_benefits

    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
        extra_contracts_dirs=[Path("data/contracts/anadolu")],
    )
    hits_1696 = store.hybrid_search(
        tenant_id="tenant_anadolu",
        query="toplu alım iskonto",
        supplier_id="AB-SUP-1696",
        active_only=True,
        top_k=5,
    )
    clauses_1696 = extract_clauses_deterministic(
        tenant_id="tenant_anadolu",
        results=hits_1696,
        order_quantity=120,
    )
    disc_011, _, _ = _match_supplier_contract_benefits(
        supplier_id="AB-SUP-1696",
        clauses=clauses_1696,
        product_id="AB-PRD-011",
    )
    assert disc_011 == 0.0
    disc_005, _, _ = _match_supplier_contract_benefits(
        supplier_id="AB-SUP-1696",
        clauses=clauses_1696,
        product_id="AB-PRD-005",
    )
    assert disc_005 == 7.0


def test_4b_blocked_critical_product_fails_honestly_over_budget(tmp_path: Path):
    """AB-PRD-036 (Kadro Boyası — Siyah) tüm teklifler bütçe dışı olduğu için dürüst Türkçe gerekçeyle durmalı."""
    db_path = _prepare_anadolu_db(tmp_path)
    app = create_app(
        db_path=str(db_path),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=True,
    )
    client = TestClient(app)
    op_tok = _login_token(client, "anadolu.operator@example.com")
    res = client.post(
        "/api/workflows/start",
        json={"product_id": "AB-PRD-036"},
        headers={"Authorization": f"Bearer {op_tok}"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "failed"
    reason = body.get("failure_reason") or ""
    assert "bütçe" in reason.lower(), f"Beklenen bütçe aşımı mesajı yerine: {reason!r}"
    # 2025 %30 süresi dolmuş sözleşme fiyatı düşürmemiş olmalı
    assert body["recommendation"] is None


def test_4b_existing_eval_suite_unchanged():
    """Mevcut Alpha/Beta değerlendirme sınavı (Golden Eval Suite) %100 olarak kalmalı."""
    report = run_evaluation_suite(contracts_dir="data/contracts")
    assert report.overall_pass_rate == 100.0
    assert report.passed_cases == report.total_cases
