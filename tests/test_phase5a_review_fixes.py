# ==============================================================================
# PHASE 5A İNCELEME DÜZELTME TESTLERİ (test_phase5a_review_fixes.py)
# - embed_query anlık kopması: açılış, sözleşme arama ve talep başlatma 500
#   vermeden local indekse düşmeli ve Gemini düzelince geri dönmeli.
# - Programlama hataları (ör. TypeError) sessizce yutulmamalı.
# - Canlı LLM zaman aşımı/retry ve anahtar sızdırmayan hata temizliği.
# - Canlı mod LLM doğrulayıcısı: yazı ile yazılan Türkçe sayılar desteklenir,
#   metinde olmayan indirim/eşik/vade uygulanmaz ve uyarı üretilir.
# ==============================================================================

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.agents.contract_agent import ContractExtractionOutput, run_contract_agent
from src.api.app import create_app
from src.config.llm_factory import _sanitize_error_message
from src.rag.embeddings import EmbeddingProvider, LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts
from src.schemas import ContractClause, InventoryAnalysis, SupplierQuote, create_initial_state


class _FlakyQueryGeminiEmbedder(EmbeddingProvider):
    """embed_documents çalışır; fail_query=True iken yalnızca embed_query hata verir."""

    def __init__(self, fail_query: bool = True, exc: Exception | None = None) -> None:
        self._local = LocalDeterministicEmbeddingProvider(dim=256)
        self.fail_query = fail_query
        self.exc = exc or ConnectionError("simulated embed_query network loss")
        self.query_calls = 0

    @property
    def provider_name(self) -> str:
        return "gemini:models/gemini-embedding-001"

    @property
    def dimension(self) -> int:
        return 256

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._local.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        self.query_calls += 1
        if self.fail_query:
            raise self.exc
        return self._local.embed_query(text)


def test_5a_fix1_embed_query_outage_falls_back_and_recovers(tmp_path: Path, monkeypatch):
    """Açılış başarılı olup embed_query koparsa arama ve workflow 200 dönmeli; düzelince Gemini'ye dönmeli."""
    import src.api.app as app_module

    flaky = _FlakyQueryGeminiEmbedder(fail_query=True)
    monkeypatch.setattr(app_module, "get_embedding_provider", lambda cfg: flaky)

    app = create_app(
        db_path=str(tmp_path / "flaky.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_flaky"),
        demo_mode=False,
    )
    app.state.runtime.repo.create_user(
        "tenant_alpha", "op@alpha.test", "Operatör", "operator", "SafePass1234!", False, False
    )
    client = TestClient(app)

    # Açılışta embed_documents çalıştığı için fallback aktif olmamalı
    h_start = client.get("/api/health").json()
    assert h_start["embedding_provider"] == "gemini:models/gemini-embedding-001"
    assert h_start["embedding_fallback_active"] is False

    tok = client.post("/api/auth/login", json={"email": "op@alpha.test", "password": "SafePass1234!"}).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # 1) Sözleşme arama 500 vermemeli, local indeksten sonuç dönmeli ve sade Türkçe uyarı vermeli
    c_res = client.get("/api/tenants/tenant_alpha/contracts?query=toplu+alim+indirimi", headers=headers)
    assert c_res.status_code == 200, c_res.text
    c_body = c_res.json()
    assert len(c_body["search_results"]) > 0
    assert c_body["embedding_fallback_active"] is True
    assert "çevrimdışı" in c_body["embedding_status_message"].lower()

    # 2) Workflow başlatma 500 vermemeli, local indeksle awaiting_approval'a ulaşmalı
    w_res = client.post("/api/workflows/start", json={"product_id": "PRD-001"}, headers=headers)
    assert w_res.status_code == 200, w_res.text
    w_body = w_res.json()
    assert w_body["status"] == "awaiting_approval"
    assert w_body["embedding_fallback_active"] is True
    assert "çevrimdışı" in w_body["embedding_status_message"].lower()

    # 3) 60 saniyelik bekleme süresi dolup Gemini düzeldiğinde otomatik olarak Gemini'ye geri dönmeli
    flaky.fail_query = False
    app.state.runtime.store._cooldown_until = 0.0
    calls_before = flaky.query_calls
    c_rec = client.get("/api/tenants/tenant_alpha/contracts?query=toplu+alim+indirimi", headers=headers)
    assert c_rec.status_code == 200, c_rec.text
    assert flaky.query_calls > calls_before
    assert c_rec.json()["embedding_fallback_active"] is False


def test_5a_fix3_programming_error_not_swallowed_and_key_sanitized(tmp_path: Path, monkeypatch):
    """TypeError gibi programlama hataları gizlenmemeli; hata temizleme API anahtarını maskelemeli."""
    import src.api.app as app_module

    buggy = _FlakyQueryGeminiEmbedder(fail_query=True, exc=TypeError("unexpected None bug"))
    monkeypatch.setattr(app_module, "get_embedding_provider", lambda cfg: buggy)
    app = create_app(
        db_path=str(tmp_path / "bug.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_bug"),
        demo_mode=False,
    )
    app.state.runtime.repo.create_user(
        "tenant_alpha", "op@alpha.test", "Operatör", "operator", "SafePass1234!", False, False
    )
    client = TestClient(app, raise_server_exceptions=True)
    tok = client.post("/api/auth/login", json={"email": "op@alpha.test", "password": "SafePass1234!"}).json()["token"]
    with pytest.raises(TypeError, match="unexpected None bug"):
        client.get(
            "/api/tenants/tenant_alpha/contracts?query=indirimi",
            headers={"Authorization": f"Bearer {tok}"},
        )

    dirty = "HTTPError: key=AIzaSySecretToken1234567890abcdef failed"
    cleaned = _sanitize_error_message(dirty)
    assert "AIzaSySecretToken" not in cleaned
    assert "REDACTED" in cleaned


def test_5a_fix4_live_guardrail_accepts_turkish_word_numbers_and_blocks_unsupported():
    """Canlı LLM modunda yazı ile yazılan Türkçe sayı desteklenir; metinde olmayan oran/eşik/vade uygulanmaz."""
    from src.rag.chunker import load_all_contract_chunks
    from src.rag.store import SearchResult

    eval_chunks = [
        c for c in load_all_contract_chunks("data/eval/extra_contracts")
        if c.contract_id == "CNT-EVAL-01" and c.clause_number in ("Madde 2.1", "Madde 3.1")
    ]

    class _DirectStore:
        def hybrid_search(self, **kwargs):  # noqa: ARG002
            return [SearchResult(chunk=c, vector_rank=i + 1, bm25_rank=None, rrf_score=0.016) for i, c in enumerate(eval_chunks)]

    store = _DirectStore()

    class _WordRunnable:
        def invoke(self, _messages):
            clauses = [
                ContractClause(
                    tenant_id="tenant_eval",
                    supplier_id="EV-SUP-01",
                    contract_id="CNT-EVAL-01",
                    clause_number="Madde 2.1",
                    title="Fiyat Avantajı",
                    summary="En az 120 birimde yüzde 9 düşülür.",
                    discount_rate=9.0,
                    payment_terms_days=None,
                    citation="eval_extra_01_aktif.md | Madde 2.1 | CNT-EVAL-01",
                ),
                ContractClause(
                    tenant_id="tenant_eval",
                    supplier_id="EV-SUP-01",
                    contract_id="CNT-EVAL-01",
                    clause_number="Madde 3.1",
                    title="Hesap Kapatma Süresi",
                    summary="Kırk beş takvim günü vade.",
                    discount_rate=None,
                    payment_terms_days=45,
                    citation="eval_extra_01_aktif.md | Madde 3.1 | CNT-EVAL-01",
                ),
            ]
            return {
                "parsed": ContractExtractionOutput(clauses=clauses),
                "raw": SimpleNamespace(response_metadata={"model_name": "gemini-3.5-flash-lite"}),
            }

    class _WordLLM:
        def with_structured_output(self, _schema, include_raw=False):
            return _WordRunnable()

    # 1) Adet >= 120 iken "yüzde 9" ve "kırk beş takvim günü" kabul edilmeli
    ev_quote = SupplierQuote(
        tenant_id="tenant_eval",
        supplier_id="EV-SUP-01",
        supplier_name="Değerlendirme Tedarik A.Ş.",
        product_id="PRD-EV",
        unit_price=100.0,
        currency="TRY",
        lead_time_days=3,
        moq=1,
        reliability_score=4.5,
        valid_until="2099-01-01",
    )
    state_ok = create_initial_state("tenant_eval", "PRD-EV")
    state_ok["supplier_quotes"] = [ev_quote]
    state_ok["inventory_analysis"] = InventoryAnalysis(
        tenant_id="tenant_eval",
        product_id="PRD-EV",
        product_name="Test Ürün",
        current_stock=10,
        reorder_point=50,
        daily_burn_rate=5.0,
        days_until_stockout=2.0,
        recommended_quantity=120,
        urgency="high",
        reasoning="test",
    )
    out_ok = run_contract_agent(state=state_ok, store=store, llm=_WordLLM())
    by_clause_ok = {c.clause_number: c for c in out_ok["contract_clauses"]}
    assert by_clause_ok.get("Madde 2.1") is not None and by_clause_ok["Madde 2.1"].discount_rate == 9.0
    assert by_clause_ok.get("Madde 3.1") is not None and by_clause_ok["Madde 3.1"].payment_terms_days == 45

    # 2) Adet < 120 (119) iken yüzde 9 eşiği sağlanmadığından indirim uygulanmamalı + uyarı olmalı
    state_low = create_initial_state("tenant_eval", "PRD-EV")
    state_low["supplier_quotes"] = [ev_quote]
    state_low["inventory_analysis"] = state_ok["inventory_analysis"].model_copy(
        update={"recommended_quantity": 119}
    )
    out_low = run_contract_agent(state=state_low, store=store, llm=_WordLLM())
    low_m21 = next((c for c in out_low["contract_clauses"] if c.clause_number == "Madde 2.1"), None)
    assert low_m21 is None or low_m21.discount_rate in (None, 0.0)
    assert out_low.get("errors"), "Eşik altı indirim için uyarı üretilmeli."
