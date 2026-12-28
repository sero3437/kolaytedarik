# ==============================================================================
# PHASE 5A TESTLERİ — SAĞLAYICI AYARI, MODEL GÜNCELLEMESİ, GÜVENLİ FALLBACK
# VE DÜRÜST ÇEVRİMDIŞI DEĞERLENDİRME (test_phase5a_provider_and_eval.py)
# ==============================================================================

from pathlib import Path
from types import SimpleNamespace

import chromadb
from fastapi.testclient import TestClient

from src.agents.contract_agent import ContractExtractionOutput, run_contract_agent
from src.api.app import create_app
from src.config.settings import Settings
from src.eval.qa_benchmark import run_offline_qa_benchmark
from src.rag.embeddings import EmbeddingProvider, LocalDeterministicEmbeddingProvider
from src.rag.ingest import ingest_contracts
from src.rag.store import collection_name_for_provider
from src.schemas import ContractClause, create_initial_state


class _FakeGeminiEmbedder(EmbeddingProvider):
    """Canlı API çağrısı yapmadan Gemini boyutlu (8 boyutlu) test sağlayıcısı."""

    @property
    def provider_name(self) -> str:
        return "gemini:models/gemini-embedding-001"

    @property
    def dimension(self) -> int:
        return 8

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[float((len(t) + i) % 7 + 1) / 10.0 for i in range(8)] for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def test_5a_default_model_updated_and_embedding_stable():
    """gemini-2.5-flash kapatıldığı için varsayılan model gemini-3.5-flash-lite, embedding varsayılanı local olmalı."""
    cfg = Settings(_env_file=None)
    assert cfg.gemini_model == "gemini-3.5-flash-lite"
    assert cfg.gemini_embedding_model == "models/gemini-embedding-001"
    assert cfg.embedding_provider == "local"
    env_example = Path(".env.example").read_text(encoding="utf-8")
    assert "GEMINI_MODEL=gemini-3.5-flash-lite" in env_example
    assert "GEMINI_MODEL=gemini-2.5-flash" not in env_example
    assert "EMBEDDING_PROVIDER=local" in env_example


def test_5a_tests_force_local_embedding_provider_env():
    """tests/conftest.py sayesinde pytest ortamında EMBEDDING_PROVIDER daima local olmalı."""
    import os

    assert os.environ.get("EMBEDDING_PROVIDER") == "local"


def test_5a_switching_provider_never_deletes_existing_index(tmp_path: Path):
    """Sağlayıcı local <-> gemini değiştiğinde çalışan eski koleksiyon silinmemeli."""
    chroma_dir = str(tmp_path / "chroma_multi")
    local_emb = LocalDeterministicEmbeddingProvider()
    gemini_emb = _FakeGeminiEmbedder()

    ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=chroma_dir,
        embedding_provider=local_emb,
    )
    local_col = collection_name_for_provider("procurement_contracts", local_emb.provider_name)

    ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=chroma_dir,
        embedding_provider=gemini_emb,
    )
    gemini_col = collection_name_for_provider("procurement_contracts", gemini_emb.provider_name)
    assert local_col != gemini_col

    client = chromadb.PersistentClient(path=chroma_dir)
    names = {c.name for c in client.list_collections()}
    assert local_col in names
    assert gemini_col in names
    assert client.get_collection(local_col).count() == 11
    assert client.get_collection(gemini_col).count() == 11


def test_5a_app_respects_provider_and_falls_back_in_plain_turkish(tmp_path: Path, monkeypatch):
    """AppRuntime EMBEDDING_PROVIDER'a uymalı; Gemini erişilemezse çevrimdışı modda sade Türkçe bilgiyle açılmalı."""
    import src.api.app as app_module

    # 1) Sağlayıcı çağrılıp başarılı olduğunda Gemini koleksiyonu kullanılmalı
    monkeypatch.setattr(app_module, "get_embedding_provider", lambda cfg: _FakeGeminiEmbedder())
    app_ok = create_app(
        db_path=str(tmp_path / "ok.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_ok"),
        demo_mode=False,
    )
    h_ok = TestClient(app_ok).get("/api/health").json()
    assert h_ok["embedding_provider"] == "gemini:models/gemini-embedding-001"
    assert h_ok["embedding_fallback_active"] is False

    # 2) Gemini erişilemezse uygulama çökmemeli; çevrimdışı moda düşüp sade Türkçe mesaj dönmeli
    def _boom(_cfg):
        raise ConnectionError("network unreachable")

    monkeypatch.setattr(app_module, "get_embedding_provider", _boom)
    app_fb = create_app(
        db_path=str(tmp_path / "fb.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_fb"),
        demo_mode=False,
    )
    h_fb = TestClient(app_fb).get("/api/health").json()
    assert h_fb["embedding_provider"] == "local-deterministic-256"
    assert h_fb["embedding_fallback_active"] is True
    assert "çevrimdışı" in h_fb["embedding_status_message"].lower()


def test_5a_contract_agent_logs_real_responding_model():
    """Canlı LLM include_raw=True desteklediğinde response_metadata'daki gerçek model adı audit_log'a yazılmalı."""
    store, _ = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,
        embedding_provider=LocalDeterministicEmbeddingProvider(),
    )

    class _FakeRunnable:
        def invoke(self, _messages):
            parsed = ContractExtractionOutput(
                clauses=[
                    ContractClause(
                        tenant_id="tenant_alpha",
                        supplier_id="SUP-A1",
                        contract_id="CNT-ALPHA-A1-2026",
                        clause_number="Madde 4.2",
                        title="Toplu Alım İskontosu",
                        summary="100 adet üzeri %10 iskonto.",
                        discount_rate=10.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    )
                ]
            )
            raw = SimpleNamespace(response_metadata={"model_name": "gemini-3.5-flash-lite"})
            return {"parsed": parsed, "raw": raw}

    class _FakeLLM:
        model = "gemini-2.5-flash"

        def with_structured_output(self, _schema, include_raw=False):
            assert include_raw is True
            return _FakeRunnable()

    state = create_initial_state("tenant_alpha", "PRD-001")
    out = run_contract_agent(state=state, store=store, llm=_FakeLLM())
    assert any("gemini-3.5-flash-lite" in note for note in out["audit_log"])


def test_5a_llm_unreachable_falls_back_offline_with_turkish_notice(tmp_path: Path, monkeypatch):
    """Canlı LLM çağrısı başarısız olduğunda talep kilitlenmeden çevrimdışı modda tamamlanmalı."""
    app = create_app(
        db_path=str(tmp_path / "llm_fb.db"),
        contracts_dir="data/contracts",
        chroma_persist_dir=str(tmp_path / "chroma_llm"),
        demo_mode=False,
    )
    app.state.runtime.repo.create_user(
        "tenant_alpha", "op@alpha.test", "Operatör", "operator", "SafePass1234!", False, False
    )

    def _fail_live(use_live_llm: bool):
        if use_live_llm:
            raise ConnectionError("Gemini API unreachable")
        return app.state.runtime.offline_graph

    monkeypatch.setattr(app.state.runtime, "get_graph", _fail_live)
    client = TestClient(app)
    tok = client.post("/api/auth/login", json={"email": "op@alpha.test", "password": "SafePass1234!"}).json()["token"]
    res = client.post(
        "/api/workflows/start",
        json={"product_id": "PRD-001", "use_live_llm": True},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "awaiting_approval"
    assert body["llm_fallback_active"] is True
    assert "çevrimdışı" in body["llm_fallback_message"].lower()


def test_5a_offline_benchmark_honest_structure_and_zero_safety_errors():
    """Sabit soru seti kural tabanlı / çevrimdışı modda çalışmalı; 0 güvenlik hatası ve gemini=ölçülmedi dönmeli."""
    res = run_offline_qa_benchmark()
    assert res["mode"] == "kural tabanlı / çevrimdışı"
    assert res["gemini_status"] == "ölçülmedi"
    assert res["retrieval"]["total"] == 24
    assert res["extraction"]["total"] == 16
    assert res["no_answer"]["total"] == 10
    assert res["retrieval"]["expired_safety_errors"] == 0
    assert res["retrieval"]["cross_tenant_safety_errors"] == 0
    assert res["no_answer"]["expired_safety_errors"] == 0
    assert res["no_answer"]["cross_tenant_safety_errors"] == 0
