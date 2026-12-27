# ==============================================================================
# PHASE 1 REGRESYON TESTLERİ — YANLIŞ SİPARİŞ BUGLARI (test_phase1_wrong_order_bugs.py)
# Amacı: Phase 1'deki 1.1 – 1.7 maddelerinin her biri için önce HATAYI YAKALAYAN
# (başarısız olan) test yazmak, ardından en küçük düzeltmeyi yapıp bu testlerin
# tamamının GEÇTİĞİNİ (PASSED) kanıtlamaktır (TDD: Test-Driven Development).
#
# Python Terimleri:
# - @pytest.mark.parametrize (dekoratör): Aynı test fonksiyonunu farklı girdi
#   değerleriyle (ör. 0, 3, 10, 30) otomatik olarak tekrar çalıştırır.
# - tmp_path (pytest fixture / Path nesnesi): Her test için geçici klasör üretir.
# - monkeypatch (pytest aracı): Test sırasında bir fonksiyonun veya ayarın
#   davranışını geçici olarak değiştirmeyi sağlar.
# ==============================================================================

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.agents.contract_agent import ContractExtractionOutput, run_contract_agent
from src.agents.procurement_agent import _match_supplier_contract_benefits, run_procurement_agent
from src.api.app import create_app
from src.db.repository import SQLiteRepository
from src.db.seed import seed_database
from src.graph.workflow import build_procurement_graph, start_procurement_workflow
from src.rag.chunker import parse_and_chunk_contract
from src.rag.embeddings import LocalDeterministicEmbeddingProvider
from src.rag.store import ChromaHybridContractStore
from src.schemas.models import ContractClause, InventoryAnalysis, SupplierQuote


def _make_app(tmp_path: Path, demo_mode: bool = True):
    """Testler için izole geçici klasörde çalışan FastAPI uygulaması üretir."""
    return create_app(
        db_path=str(tmp_path / "test_procurement.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_db"),
        demo_mode=demo_mode,
    )


_DEMO_EMAIL_MAP = {
    "alpha_admin": "alpha.admin@example.com",
    "alpha_approver": "alpha.approver@example.com",
    "alpha_operator": "alpha.operator@example.com",
    "alpha_viewer": "alpha.viewer@example.com",
    "beta_admin": "beta.admin@example.com",
    "beta_approver": "beta.approver@example.com",
    "beta_operator": "beta.operator@example.com",
}


def _login_headers(client: TestClient, username: str, password: str = "1234") -> dict[str, str]:
    """Verilen demo kullanıcıyla e-posta üzerinden giriş yapıp Bearer başlığını döndürür."""
    email = _DEMO_EMAIL_MAP.get(username, username)
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------------------
# 1.1: Sabitlenmiş "2027-01-01" tarihleri ve demo teklif yenileme
# ------------------------------------------------------------------------------
def test_1_1_no_hardcoded_2027_dates_in_eval_and_tests():
    """src/eval/evaluator.py ve test_step*.py dosyalarında sabit '2027-01-01' kalmamalı."""
    targets = [Path("src/eval/evaluator.py")] + sorted(Path("tests").glob("test_step*.py"))
    offenders: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        if "2027-01-01" in text:
            offenders.append(str(path))
    assert not offenders, f"Sabit '2027-01-01' tarihi bulunan dosyalar: {offenders}"


def test_1_1_refresh_demo_quote_dates_preserves_orders_and_stock(tmp_path: Path):
    """Demo teklif yenileme fonksiyonu mevcut sipariş ve stoklara dokunmadan tarihleri uzatmalı."""
    from src.db import seed as seed_module

    assert hasattr(seed_module, "refresh_demo_quote_dates"), (
        "src.db.seed içinde refresh_demo_quote_dates fonksiyonu bulunamadı."
    )

    repo = SQLiteRepository(db_path=str(tmp_path / "refresh.db"))
    seed_database(repo)

    # Mevcut stoku düşürelim ve bir sipariş oluşturalım -> bunlar ASLA silinmemeli/sıfırlanmamalı
    repo.consume_product_stock("tenant_alpha", "PRD-001", 3)
    created = repo.create_purchase_order(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        supplier_id="SUP-A1",
        quantity=50,
        grand_total=6480.0,
        currency="TRY",
        lead_time_days=5,
        thread_id="thr-keep-order",
    )

    # Tüm demo tekliflerinin tarihini geçmişe çekelim
    old_date = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
    conn = repo._connect()
    with conn:
        conn.execute("UPDATE supplier_quotes SET valid_until = ?", (old_date,))
    conn.close()

    updated_count = seed_module.refresh_demo_quote_dates(repo, days_valid=45)
    assert updated_count > 0

    # Teklifler yeniden geçerli olmalı
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    quotes = repo.get_supplier_quotes("tenant_alpha", "PRD-001")
    assert all(q.valid_until > today_str for q in quotes)

    # Mevcut stok (18 - 3 = 15) ve sipariş korunmalı
    product = repo.get_product("tenant_alpha", "PRD-001")
    assert product is not None and product.current_stock == 15
    assert repo.get_purchase_order("tenant_alpha", created.order_id) is not None


# ------------------------------------------------------------------------------
# 1.2: Çift sipariş engeli (API + DB Transaction)
# ------------------------------------------------------------------------------
def test_1_2_block_second_workflow_while_awaiting_approval(tmp_path: Path):
    """Aynı şirket ve ürün için onay bekleyen akış varken ikinci akış 409 ile engellenmeli."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")

    first = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "awaiting_approval"

    second = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert second.status_code == 409, f"İkinci iş akışı 409 dönmeliydi, dönen: {second.status_code} ({second.text})"


def test_1_2_db_transaction_blocks_duplicate_open_order(tmp_path: Path):
    """İki farklı thread_id aynı ürün için hedef stoğu aşan çift sipariş yazamamalı."""
    repo = SQLiteRepository(db_path=str(tmp_path / "dup.db"))
    seed_database(repo)

    # PRD-001: current_stock=18, target_stock=200 -> gerekli = 182
    repo.create_purchase_order(
        tenant_id="tenant_alpha",
        product_id="PRD-001",
        supplier_id="SUP-A1",
        quantity=182,
        grand_total=23587.20,
        currency="TRY",
        lead_time_days=5,
        thread_id="thr-first-order",
    )

    with pytest.raises(ValueError):
        repo.create_purchase_order(
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            supplier_id="SUP-A1",
            quantity=182,
            grand_total=23587.20,
            currency="TRY",
            lead_time_days=5,
            thread_id="thr-second-order",
        )


# ------------------------------------------------------------------------------
# 1.3: Bayat onay engeli (Stale approval)
# ------------------------------------------------------------------------------
def test_1_3_stale_approval_rejects_when_price_changes(tmp_path: Path):
    """Onay anında teklif fiyatı değişmişse sipariş açılmamalı, 409 dönmeli ve oturum kapanmalı."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")
    ap_headers = _login_headers(client, "alpha_approver")

    started = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    selected_supplier_id = started.json()["recommendation"]["selected_supplier_id"]

    # Teklif fiyatını onay gelmeden önce değiştirelim
    repo = app.state.runtime.repo
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = unit_price + 20 "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
            (selected_supplier_id,),
        )
    conn.close()

    res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved", "comment": "Onaylıyorum"},
        headers=ap_headers,
    )
    assert res.status_code == 409, f"Fiyat değişimi 409 dönmeliydi: {res.status_code} ({res.text})"
    assert repo.list_purchase_orders("tenant_alpha") == []
    # Eski oturum kapatıldığı için artık yeni akış başlatılabilmeli
    fresh = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert fresh.status_code == 200, fresh.text


def test_1_3_stale_approval_rejects_when_stock_changes(tmp_path: Path):
    """Onay anında stok ARTARAK ihtiyaç onaylanan miktarın altına düşerse sipariş açılmamalı (409)."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")
    ap_headers = _login_headers(client, "alpha_approver")

    started = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]

    # Stok onay gelmeden önce ARTSIN (ör. 18 -> 30; yeni ihtiyaç 170 < 182)
    repo = app.state.runtime.repo
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE products SET current_stock = current_stock + 12 "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001'"
        )
    conn.close()

    res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved", "comment": "Onaylıyorum"},
        headers=ap_headers,
    )
    assert res.status_code == 409, f"İhtiyacın düşmesi 409 dönmeliydi: {res.status_code} ({res.text})"
    assert repo.list_purchase_orders("tenant_alpha") == []


# ------------------------------------------------------------------------------
# 1.4: Sözleşme ürün kapsamı (product_scope)
# ------------------------------------------------------------------------------
def test_1_4_contract_product_scope_blocks_unrelated_product_discount():
    """Sadece PRD-001 için geçerli indirim maddesi PRD-002'ye uygulanmamalı."""
    clauses = [
        ContractClause(
            tenant_id="tenant_alpha",
            contract_id="CNT-TEST-1",
            supplier_id="SUP-A1",
            clause_number="Madde 4.2",
            title="Toplu Alım İskontosu",
            summary="100 adet üzeri %10 iskonto.",
            discount_rate=10.0,
            payment_terms_days=30,
            citation="alpha_test.md | Madde 4.2 | CNT-TEST-1",
            product_scope=["PRD-001"],
        )
    ]
    # PRD-001 için %10 gelmeli
    d1, c1, _ = _match_supplier_contract_benefits("SUP-A1", clauses, product_id="PRD-001")
    assert d1 == 10.0
    assert len(c1) == 1

    # PRD-002 için %0 gelmeli
    d2, c2, _ = _match_supplier_contract_benefits("SUP-A1", clauses, product_id="PRD-002")
    assert d2 == 0.0
    assert c2 == []


# ------------------------------------------------------------------------------
# 1.5: Paralel contract_agent aramasında kayıp indirimler
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("extra_contracts", [0, 3, 10, 30])
def test_1_5_parallel_contract_search_keeps_discount_with_extra_contracts(
    tmp_path: Path,
    extra_contracts: int,
):
    """0, 3, 10 ve 30 ekstra sözleşme varken bile paralel graf %10 indirimi kaybetmemeli."""
    repo = SQLiteRepository(db_path=str(tmp_path / f"rag_{extra_contracts}.db"))
    seed_database(repo)

    store = ChromaHybridContractStore(
        embedding_provider=LocalDeterministicEmbeddingProvider(),
        persist_directory=None,
    )
    # Ana demo sözleşmelerini yükle
    for md_path in sorted(Path("data/contracts").glob("*.md")):
        store.upsert_chunks(parse_and_chunk_contract(md_path))

    # Arama sırasını karıştırmak için ekstra aktif sözleşmeler ekle
    for idx in range(extra_contracts):
        fake_md = tmp_path / f"extra_{idx}.md"
        fake_md.write_text(
            f"""---
contract_id: CNT-EXTRA-{idx:02d}
tenant_id: tenant_alpha
supplier_id: SUP-EXTRA-{idx:02d}
supplier_name: Ekstra Tedarik {idx} Ltd.
status: active
effective_year: 2026
product_scope:
  - PRD-OTHER-{idx:02d}
---

## Madde 4.1: Toplu Alım İskontosu ve Ödeme Vadesi
PRD-001 toplu alım indirimi iskonto ödeme vadesi teslimat süresi gecikme cezası. 100 adet ve üzeri siparişlerde %5 iskonto uygulanır.
""",
            encoding="utf-8",
        )
        store.upsert_chunks(parse_and_chunk_contract(fake_md))

    graph = build_procurement_graph(repo=repo, store=store, llm=None)
    _, state = start_procurement_workflow(
        graph=graph,
        tenant_id="tenant_alpha",
        product_id="PRD-001",
    )
    rec = state["recommendation"]
    assert rec is not None
    assert rec.selected_supplier_id == "SUP-A1"
    assert rec.cost_breakdown.discount_rate == 10.0, (
        f"{extra_contracts} ekstra sözleşmede SUP-A1 %10 indirimi kayboldu! "
        f"Alınan: {rec.cost_breakdown.discount_rate}"
    )


# ------------------------------------------------------------------------------
# 1.6: Karışık para birimleri (USD vs TRY)
# ------------------------------------------------------------------------------
def test_1_6_mixed_currencies_excluded_from_comparison(tmp_path: Path):
    """USD teklifi ham sayı küçük diye TRY teklifinden ucuz seçilmemeli; elenmeli."""
    repo = SQLiteRepository(db_path=str(tmp_path / "curr.db"))
    seed_database(repo)
    valid_until = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")

    state = {
        "tenant_id": "tenant_alpha",
        "product_id": "PRD-001",
        "inventory_analysis": InventoryAnalysis(
            tenant_id="tenant_alpha",
            product_id="PRD-001",
            product_name="Endüstriyel Mikrodenetleyici MCU-32",
            current_stock=18,
            reorder_point=50,
            daily_burn_rate=7.0,
            days_until_stockout=2.6,
            recommended_quantity=182,
            urgency="critical",
            reasoning="Test kritik stok.",
        ),
        "supplier_quotes": [
            SupplierQuote(
                tenant_id="tenant_alpha",
                supplier_id="SUP-A1",
                supplier_name="TRY Tedarikçisi",
                product_id="PRD-001",
                unit_price=120.0,
                currency="TRY",
                lead_time_days=5,
                moq=50,
                reliability_score=4.8,
                valid_until=valid_until,
            ),
            SupplierQuote(
                tenant_id="tenant_alpha",
                supplier_id="SUP-A2",
                supplier_name="USD Tedarikçisi",
                product_id="PRD-001",
                unit_price=20.0,
                currency="USD",
                lead_time_days=5,
                moq=10,
                reliability_score=4.9,
                valid_until=valid_until,
            ),
        ],
        "contract_clauses": [],
    }

    out = run_procurement_agent(state=state, repo=repo, llm=None)
    rec = out["recommendation"]
    assert rec is not None
    assert rec.selected_supplier_id == "SUP-A1"
    assert rec.cost_breakdown.currency == "TRY"

    usd_item = next(c for c in rec.compared_suppliers if c.supplier_id == "SUP-A2")
    assert usd_item.status == "filtered_out"
    assert "USD" in usd_item.reason and "TRY" in usd_item.reason


# ------------------------------------------------------------------------------
# 1.7: LLM guardrail (sahte supplier_id/contract_id/clause_number + uydurma vade)
# ------------------------------------------------------------------------------
def test_1_7_llm_guardrail_overrides_metadata_and_blocks_invented_payment_terms(tmp_path: Path):
    """Gerçek citation'a yapıştırılan yanlış supplier_id/contract_id/clause_number ve 365 gün vade engellenmeli."""
    repo = SQLiteRepository(db_path=str(tmp_path / "llm_guard.db"))
    seed_database(repo)
    store = ChromaHybridContractStore(
        embedding_provider=LocalDeterministicEmbeddingProvider(),
        persist_directory=None,
    )
    chunks = parse_and_chunk_contract(Path("data/contracts/alpha_anadolu_cip_2026.md"))
    store.upsert_chunks(chunks)
    payment_chunk = next(c for c in chunks if c.clause_number == "Madde 5.1")

    # LLM'i taklit eden sahte nesne: gerçek citation'a yanlış metadata ve 365 gün vade yazar
    fake_output = ContractExtractionOutput(
        clauses=[
            ContractClause(
                tenant_id="tenant_alpha",
                contract_id="CNT-FAKE-999",
                supplier_id="SUP-A2",  # Yanlış tedarikçi!
                clause_number="Madde 99.9",  # Yanlış madde!
                title="Ödeme Vadesi",
                summary="365 gün vade uyduruldu.",
                discount_rate=None,
                payment_terms_days=365,  # Metinde 30 gün yazıyor!
                citation=payment_chunk.citation,
            )
        ],
        notes="test",
    )
    fake_llm = SimpleNamespace(
        with_structured_output=lambda _schema: SimpleNamespace(invoke=lambda _msgs: fake_output)
    )

    state = {
        "tenant_id": "tenant_alpha",
        "product_id": "PRD-001",
        "supplier_quotes": [
            SupplierQuote(
                tenant_id="tenant_alpha",
                supplier_id="SUP-A1",
                supplier_name="Anadolu Çip Tedarik A.Ş.",
                product_id="PRD-001",
                unit_price=120.0,
                currency="TRY",
                lead_time_days=5,
                moq=50,
                reliability_score=4.8,
                valid_until=(datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d"),
            )
        ],
    }

    res = run_contract_agent(state=state, store=store, llm=fake_llm)
    clauses = res["contract_clauses"]
    # Uydurma 365 gün vade engellenmeli
    assert not any(c.payment_terms_days == 365 for c in clauses), (
        "LLM'in uydurduğu 365 gün ödeme vadesi engellenmedi!"
    )
    # Eğer madde kabul edildiyse metadata mutlaka kaynak parçadan alınmış olmalı
    for c in clauses:
        assert c.supplier_id == payment_chunk.supplier_id
        assert c.contract_id == payment_chunk.contract_id
        assert c.clause_number == payment_chunk.clause_number


# ==============================================================================
# BAĞIMSIZ İNCELEME (REVIEW) EKSİKLERİ İÇİN YENİ REGRESYON TESTLERİ (GAP 1 - 5)
# ==============================================================================
def test_gap1_concurrent_workflow_start_allows_only_one(tmp_path: Path):
    """Aynı anda gönderilen 2 workflow/start isteğinden yalnızca biri 200, diğeri 409 dönmeli."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    for iteration in range(5):
        iter_dir = tmp_path / f"wf_conc_{iteration}"
        iter_dir.mkdir()
        app = _make_app(iter_dir)
        client = TestClient(app)
        op_headers = _login_headers(client, "alpha_operator")

        barrier = threading.Barrier(2)

        def _start_once(_: int) -> int:
            barrier.wait()
            resp = client.post(
                "/api/workflows/start",
                json={"product_id": "PRD-001"},
                headers=op_headers,
            )
            return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(_start_once, [0, 1]))

        assert statuses == [200, 409], (
            f"Tur {iteration}: Beklenen [200, 409], alınan {statuses}"
        )


def test_gap1_concurrent_create_purchase_order_file_db(tmp_path: Path):
    """Dosya tabanlı SQLite'ta 2 gerçek thread aynı anda sipariş yazarsa yalnızca 1'i başarılı olmalı."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    for iteration in range(5):
        db_file = tmp_path / f"po_conc_{iteration}.db"
        repo = SQLiteRepository(db_path=str(db_file))
        seed_database(repo)
        barrier = threading.Barrier(2)

        def _insert_po(idx: int) -> str:
            barrier.wait()
            local_repo = SQLiteRepository(db_path=str(db_file))
            try:
                local_repo.create_purchase_order(
                    tenant_id="tenant_alpha",
                    product_id="PRD-001",
                    supplier_id="SUP-A1",
                    quantity=182,
                    grand_total=23587.20,
                    currency="TRY",
                    lead_time_days=5,
                    thread_id=f"thr-conc-{iteration}-{idx}",
                )
                return "ok"
            except ValueError:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(_insert_po, [0, 1]))

        assert results == ["blocked", "ok"], (
            f"Tur {iteration}: Beklenen ['blocked', 'ok'], alınan {results}"
        )
        assert len(repo.list_purchase_orders("tenant_alpha")) == 1


def test_gap2_cancelled_request_cannot_be_approved_even_if_price_reverts(tmp_path: Path):
    """Bayat onay sonrası iptal edilen talep, fiyat eski haline dönse bile tekrar onaylanamamalı."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")
    ap_headers = _login_headers(client, "alpha_approver")

    started = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    sel_sup = started.json()["recommendation"]["selected_supplier_id"]
    orig_price = started.json()["recommendation"]["cost_breakdown"]["unit_price"]

    # 1) Fiyatı değiştir -> onay 409 ile iptal olmalı
    repo = app.state.runtime.repo
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = ? "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
            (orig_price + 25, sel_sup),
        )
    conn.close()

    stale_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved"},
        headers=ap_headers,
    )
    assert stale_res.status_code == 409

    # 2) Graf thread'i de kapatılmış olmalı (human_approval artık next içinde olmamalı)
    graph = app.state.runtime.get_graph(use_live_llm=False)
    snap = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert "human_approval" not in (snap.next or ()), (
        f"İptal edilen graf thread'i hâlâ açık bekliyor: next={snap.next}"
    )

    # 3) Fiyatı eski değerine döndür -> iptal edilen talep HÂLÂ onaylanamamalı (409)
    conn = repo._connect()
    with conn:
        conn.execute(
            "UPDATE supplier_quotes SET unit_price = ? "
            "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
            (orig_price, sel_sup),
        )
    conn.close()

    retry_res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved"},
        headers=ap_headers,
    )
    assert retry_res.status_code == 409, (
        f"İptal edilmiş talep fiyat dönünce onaylanmamalıydı: {retry_res.status_code} ({retry_res.text})"
    )
    assert repo.list_purchase_orders("tenant_alpha") == []


@pytest.mark.parametrize("field", ["lead_time_days", "currency", "moq", "discount_rate"])
def test_gap3_stale_check_catches_lead_time_currency_moq_and_discount(
    tmp_path: Path,
    field: str,
):
    """Onay anında teslim süresi, para birimi, MOQ veya sözleşme indirimi değişirse 409 dönmeli."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")
    ap_headers = _login_headers(client, "alpha_approver")

    started = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    sel_sup = started.json()["recommendation"]["selected_supplier_id"]

    repo = app.state.runtime.repo
    if field == "lead_time_days":
        conn = repo._connect()
        with conn:
            conn.execute(
                "UPDATE supplier_quotes SET lead_time_days = lead_time_days + 4 "
                "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
                (sel_sup,),
            )
        conn.close()
    elif field == "currency":
        conn = repo._connect()
        with conn:
            conn.execute(
                "UPDATE supplier_quotes SET currency = 'USD' "
                "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
                (sel_sup,),
            )
        conn.close()
    elif field == "moq":
        conn = repo._connect()
        with conn:
            conn.execute(
                "UPDATE supplier_quotes SET moq = moq + 200 "
                "WHERE tenant_id = 'tenant_alpha' AND product_id = 'PRD-001' AND supplier_id = ?",
                (sel_sup,),
            )
        conn.close()
    elif field == "discount_rate":
        # Mevcut sözleşme indirimi (ör. %10) değişmiş gibi ChromaDB'deki aktif parçayı güncelle
        store = app.state.runtime.store
        chunks = parse_and_chunk_contract(Path("data/contracts/alpha_anadolu_cip_2026.md"))
        modified = [
            c.model_copy(
                update={
                    "text": c.text.replace("%10", "%2").replace("%14", "%4")
                }
            )
            for c in chunks
        ]
        store.upsert_chunks(modified)

    res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved"},
        headers=ap_headers,
    )
    assert res.status_code == 409, (
        f"'{field}' değişimi 409 dönmeliydi, dönen: {res.status_code} ({res.text})"
    )
    assert repo.list_purchase_orders("tenant_alpha") == []


def test_gap4_consuming_one_unit_allows_approval_for_original_quantity(tmp_path: Path):
    """Onay beklerken 1 adet stok tüketilirse (ihtiyaç 183 >= 182) onay 182 adet için geçmeli."""
    app = _make_app(tmp_path)
    client = TestClient(app)
    op_headers = _login_headers(client, "alpha_operator")
    ap_headers = _login_headers(client, "alpha_approver")

    started = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=op_headers)
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    orig_qty = started.json()["recommendation"]["quantity"]
    assert orig_qty == 182

    # 1 adet tüket: güncel stok 17, yeni ihtiyaç 183 >= onaylanan 182
    app.state.runtime.repo.consume_product_stock("tenant_alpha", "PRD-001", 1)

    res = client.post(
        f"/api/workflows/{thread_id}/decision",
        json={"decision": "approved", "comment": "Onaylıyorum"},
        headers=ap_headers,
    )
    assert res.status_code == 200, (
        f"1 adet tüketim sonrası onay geçmeliydi: {res.status_code} ({res.text})"
    )
    assert res.json()["logistics_order"]["quantity"] == orig_qty


def test_gap5_gitignore_excludes_backup_files():
    """.gitignore içinde data/*.backup* satırı yer almalı."""
    content = Path(".gitignore").read_text(encoding="utf-8")
    assert "data/*.backup*" in content.splitlines()
