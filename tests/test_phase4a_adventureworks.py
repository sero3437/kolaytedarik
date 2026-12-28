# ==============================================================================
# PHASE 4 PARÇA 4A TESTLERİ — ADVENTUREWORKS İMPORTER & VERİ BELGESİ
# (test_phase4a_adventureworks.py)
# ==============================================================================

import hashlib
import json
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database


def _copy_prod_db(tmp_path: Path) -> Path:
    """Canlı data/procurement.db dosyasından etkilenmeyen, temiz tohumlanmış geçici DB üretir."""
    dst = tmp_path / "copy_procurement.db"
    repo = SQLiteRepository(db_path=str(dst))
    seed_database(repo)
    return dst


def test_4a_manifest_pinned_commit_sha256_and_mit_license():
    """6 CSV dosyası sabit commit'ten indirilmiş, SHA-256 doğrulamalı ve MIT lisanslı olmalı."""
    aw_dir = Path("data/adventureworks")
    manifest = json.loads((aw_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["pinned_commit"] == "1346b94fab23bfa7edfdb32afae52282ddc3bfaa"
    assert manifest["license"] == "MIT"
    assert "MIT License" in (aw_dir / "LICENSE").read_text(encoding="utf-8")
    assert len(manifest["files"]) == 7

    for entry in manifest["files"]:
        raw = (aw_dir / entry["name"]).read_bytes()
        assert len(raw) == entry["bytes"]
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]


def test_4a_importer_populates_anadolu_idempotently_and_preserves_other_tenants(tmp_path: Path):
    """Importer 40 Türkçe ürün, 2-3 tedarikçi, net güvenilirlik puanı, 6-8 kritik ürün üretmeli ve diğer şirketlere dokunmamalı."""
    from src.db.import_adventureworks import (
        TENANT_ID,
        USD_TO_TRY_RATE,
        import_adventureworks_data,
    )

    assert USD_TO_TRY_RATE != 36.0
    assert USD_TO_TRY_RATE > 40.0

    db_path = _copy_prod_db(tmp_path)
    repo = SQLiteRepository(db_path=str(db_path))
    alpha_before = (
        [p.model_dump() for p in repo.list_products("tenant_alpha")],
        [o.model_dump() for o in repo.list_purchase_orders("tenant_alpha")],
    )
    beta_before = (
        [p.model_dump() for p in repo.list_products("tenant_beta")],
        [o.model_dump() for o in repo.list_purchase_orders("tenant_beta")],
    )

    # 1. çalıştırma
    summary1 = import_adventureworks_data(repo=repo, data_dir="data/adventureworks")
    assert summary1["tenant_id"] == TENANT_ID == "tenant_anadolu"
    assert 35 <= summary1["products"] <= 45

    # 2. çalıştırma (idempotent — çift kayıt yok, aynı sonuç)
    summary2 = import_adventureworks_data(repo=repo, data_dir="data/adventureworks")
    assert summary2["products"] == summary1["products"]
    assert summary2["suppliers"] == summary1["suppliers"]
    assert summary2["quotes"] == summary1["quotes"]

    # Diğer şirketler hiç değişmemiş olmalı
    assert alpha_before == (
        [p.model_dump() for p in repo.list_products("tenant_alpha")],
        [o.model_dump() for o in repo.list_purchase_orders("tenant_alpha")],
    )
    assert beta_before == (
        [p.model_dump() for p in repo.list_products("tenant_beta")],
        [o.model_dump() for o in repo.list_purchase_orders("tenant_beta")],
    )

    tenant = repo.get_tenant("tenant_anadolu")
    assert tenant is not None and tenant["name"] == "Anadolu Bisiklet A.Ş."

    products = repo.list_products("tenant_anadolu")
    assert len(products) == summary1["products"]

    forbidden_en = ("washer", "nut", "bolt", "nipple", "seat/saddle", "crankarm", "paint -", "tire")
    critical = []
    three_vendor_count = 0
    tradeoff_count = 0

    conn = repo._connect()
    try:
        sups = conn.execute(
            "SELECT supplier_id, supplier_name, reliability_score FROM suppliers WHERE tenant_id = 'tenant_anadolu'"
        ).fetchall()
        rel_scores = [float(r["reliability_score"]) for r in sups]
        assert min(rel_scores) <= 3.2, f"Güvenilirlik puanları yeterince yayılmamış: min={min(rel_scores)}"
        assert max(rel_scores) >= 4.9, f"Güvenilirlik puanları yeterince yayılmamış: max={max(rel_scores)}"

        for p in products:
            low_name = p.name.lower()
            assert not any(w in low_name for w in forbidden_en), f"İngilizce/hırdavat ürün adı kaldı: {p.name}"
            quotes = repo.get_supplier_quotes("tenant_anadolu", p.product_id)
            assert len(quotes) in (2, 3), f"{p.product_id} tedarikçi sayısı={len(quotes)}"
            if len(quotes) == 3:
                three_vendor_count += 1
            req_qty = p.target_stock - p.current_stock
            assert all(req_qty >= q.moq for q in quotes), f"{p.product_id}: req={req_qty} < MOQ {[q.moq for q in quotes]}"
            if p.current_stock <= p.reorder_point:
                critical.append(p)
                # Ucuz-yavaş vs pahalı-hızlı kontrolü
                mvs = conn.execute(
                    "SELECT SUM(ABS(quantity_change)) / COUNT(*) FROM stock_movements "
                    "WHERE tenant_id = 'tenant_anadolu' AND product_id = ?",
                    (p.product_id,),
                ).fetchone()[0]
                if mvs and mvs > 0:
                    days_out = p.current_stock / float(mvs)
                    cheapest = min(quotes, key=lambda q: q.unit_price)
                    fastest = min(quotes, key=lambda q: q.lead_time_days)
                    if (
                        cheapest.supplier_id != fastest.supplier_id
                        and fastest.lead_time_days <= days_out < cheapest.lead_time_days
                        and fastest.lead_time_days <= 10
                        and cheapest.lead_time_days <= 10
                        and p.unit_budget_limit is not None
                        and fastest.unit_price <= p.unit_budget_limit
                    ):
                        tradeoff_count += 1
    finally:
        conn.close()

    assert three_vendor_count == 2
    assert 6 <= len(critical) <= 8, f"Kritik ürün sayısı={len(critical)}"
    assert 4 <= tradeoff_count <= 6, f"Trade-off demo ürün sayısı={tradeoff_count}"

    # Demo ürünlerinden birinde workflow gerçekte hem ucuz-yavaş hem pahalı-hızlı sunmalı
    app = create_app(
        db_path=str(db_path),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma"),
        demo_mode=False,
    )
    app.state.runtime.repo.create_user(
        "tenant_anadolu", "op@anadolu.test", "Anadolu Operatör", "operator", "AnadoluPass123!", False, False
    )
    client = TestClient(app)
    tok = client.post("/api/auth/login", json={"email": "op@anadolu.test", "password": "AnadoluPass123!"}).json()["token"]
    st = client.post("/api/workflows/start", json={"product_id": "AB-PRD-001"}, headers={"Authorization": f"Bearer {tok}"})
    assert st.status_code == 200, st.text
    assert st.json()["status"] == "awaiting_approval"
    compared = st.json()["recommendation"]["compared_suppliers"]
    eligible = [c for c in compared if c["status"] in ("selected", "alternative")]
    assert len(eligible) >= 2, compared


def test_4a_data_source_doc_complete():
    """README_DATA_SOURCE.md sabit kur, tarih, güvenilirlik formülü, değişen değerler ve tedarikçi eşlemesini içermeli."""
    doc = Path("data/adventureworks/README_DATA_SOURCE.md").read_text(encoding="utf-8")
    assert "1346b94fab23bfa7edfdb32afae52282ddc3bfaa" in doc
    assert "51.5492" in doc or "51,5492" in doc
    assert "25.12.2026" in doc
    assert "Training Systems" in doc
    assert "MIT" in doc
    assert "3.0" in doc or "3,0" in doc


def test_4a_refresh_demo_quote_dates_updates_anadolu_and_skips_real_tenants(tmp_path: Path):
    """seed.refresh_demo_quote_dates tenant_anadolu dahil tüm demo tekliflerini yenilemeli, gerçek şirketlere dokunmamalı."""
    from datetime import datetime, timedelta, timezone
    from src.db.import_adventureworks import import_adventureworks_data
    from src.db.seed import refresh_demo_quote_dates

    db_path = _copy_prod_db(tmp_path)
    repo = SQLiteRepository(db_path=str(db_path))
    import_adventureworks_data(repo=repo, data_dir="data/adventureworks")

    # Gerçek şirket ekle ve hem Anadolu hem gerçek şirketin tekliflerini süresi dolmuş yap
    repo.create_tenant("tenant_real", "Gerçek Müşteri A.Ş.")
    conn = repo._connect()
    with conn:
        conn.execute(
            "INSERT INTO products (tenant_id, product_id, name, sku, current_stock, reorder_point, target_stock, unit, unit_budget_limit) "
            "VALUES ('tenant_real', 'R-1', 'Gerçek Ürün', 'SKU-R1', 5, 10, 50, 'adet', 500.0)"
        )
        conn.execute(
            "INSERT INTO suppliers (tenant_id, supplier_id, supplier_name, reliability_score) "
            "VALUES ('tenant_real', 'RS-1', 'Gerçek Tedarik', 4.5)"
        )
        conn.execute(
            "INSERT INTO supplier_quotes (tenant_id, supplier_id, product_id, unit_price, currency, lead_time_days, moq, valid_until) "
            "VALUES ('tenant_real', 'RS-1', 'R-1', 100.0, 'TRY', 3, 1, '2020-01-01')"
        )
        conn.execute("UPDATE supplier_quotes SET valid_until = '2020-01-01' WHERE tenant_id = 'tenant_anadolu'")
    conn.close()

    updated = refresh_demo_quote_dates(repo, days_valid=45)
    expected_date = (datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d")
    assert updated >= 82

    conn = repo._connect()
    try:
        anadolu_dates = {
            r[0] for r in conn.execute(
                "SELECT valid_until FROM supplier_quotes WHERE tenant_id = 'tenant_anadolu'"
            ).fetchall()
        }
        assert anadolu_dates == {expected_date}
        real_date = conn.execute(
            "SELECT valid_until FROM supplier_quotes WHERE tenant_id = 'tenant_real'"
        ).fetchone()[0]
        assert real_date == "2020-01-01"
    finally:
        conn.close()


def test_4a_reimport_blocked_when_orders_exist_and_reset_demo_backs_up_and_resets(tmp_path: Path):
    """Sipariş/talep varken normal import durmalı; --reset-demo yedek alıp yalnızca tenant_anadolu'yu (kullanıcılar hariç) sıfırlamalı."""
    import pytest
    from src.db.import_adventureworks import import_adventureworks_data

    db_path = _copy_prod_db(tmp_path)
    repo = SQLiteRepository(db_path=str(db_path))
    import_adventureworks_data(repo=repo, data_dir="data/adventureworks")

    usr = repo.create_user(
        "tenant_anadolu", "keep@anadolu.test", "Koru Kullanıcı", "operator", "KeepUserPass123!", False, False
    )
    alpha_orders_before = [o.model_dump() for o in repo.list_purchase_orders("tenant_alpha")]
    alpha_products_before = [p.model_dump() for p in repo.list_products("tenant_alpha")]

    # Sipariş oluştur, teslim al (stok 70 -> 200), talep ve audit kaydı ekle
    po = repo.create_purchase_order(
        tenant_id="tenant_anadolu",
        product_id="AB-PRD-001",
        supplier_id="AB-SUP-1602",
        quantity=130,
        grand_total=194689.56,
        currency="TRY",
        lead_time_days=9,
        thread_id="tenant_anadolu:AB-PRD-001:test1",
        initiated_by_user_id=usr["user_id"],
        approved_by_user_id=usr["user_id"],
    )
    repo.receive_purchase_order("tenant_anadolu", po.order_id)
    repo.save_workflow_session(
        thread_id="tenant_anadolu:AB-PRD-001:test1",
        tenant_id="tenant_anadolu",
        product_id="AB-PRD-001",
        status="completed",
        current_step="order_created",
        mode="offline",
        initiated_by_user_id=usr["user_id"],
        approved_by_user_id=usr["user_id"],
        payload={"status": "completed"},
    )
    repo.append_audit_event("tenant_anadolu", usr["user_id"], "workflow_approved", "workflow", "tenant_anadolu:AB-PRD-001:test1", "test")
    assert repo.get_product("tenant_anadolu", "AB-PRD-001").current_stock == 200

    # Normal import engellenmeli ve hiçbir veri değişmemeli
    with pytest.raises(ValueError, match="--reset-demo"):
        import_adventureworks_data(repo=repo, data_dir="data/adventureworks")
    assert repo.get_product("tenant_anadolu", "AB-PRD-001").current_stock == 200
    assert repo.get_purchase_order("tenant_anadolu", po.order_id).status == "delivered"

    # --reset-demo: yedek al, sadece tenant_anadolu'yu sıfırla, kullanıcıyı koru
    summary = import_adventureworks_data(repo=repo, data_dir="data/adventureworks", reset_demo=True)
    assert summary["backup_path"] is not None
    assert Path(summary["backup_path"]).exists()
    assert repo.get_product("tenant_anadolu", "AB-PRD-001").current_stock == 70
    assert repo.list_purchase_orders("tenant_anadolu") == []
    assert repo.list_workflow_sessions("tenant_anadolu") == []
    assert repo.list_audit_events("tenant_anadolu") == []
    # Kullanıcı korunmalı!
    assert repo.get_user_by_email("keep@anadolu.test") is not None
    # Diğer şirketler hiç değişmemeli!
    assert [o.model_dump() for o in repo.list_purchase_orders("tenant_alpha")] == alpha_orders_before
    assert [p.model_dump() for p in repo.list_products("tenant_alpha")] == alpha_products_before
