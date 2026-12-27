# ==============================================================================
# ADIM 3 DOĞRULAMA TESTLERİ — SÖZLEŞME RAG MİMARİSİ (test_step3_rag.py)
# Bu dosya RAG sistemimizin 5 kritik özelliğini ve 2 tuzak senaryosunu test eder:
#   1. Madde bazlı parçalama (Structure-Aware Chunking) + metadata
#   2. Metadata Filtering (Tuzak 1): Süresi dolmuş 2024 (%25) sözleşmesini engelleme
#   3. Multi-Tenant İzolasyon (Tuzak 2): tenant_beta (%35) sözleşmesini gizleme
#   4. Hybrid Search (Vektör + BM25) ve RRF sıralaması
#   5. Güvenlik: search_active_contracts aracında tenant_id ve active_only olmaması
#   6. Contract Agent: Deterministik çıkarım + Mock LLM ile halüsinasyon engeli
# ==============================================================================

from datetime import datetime, timedelta, timezone

import pytest

from src.agents import ContractExtractionOutput, run_contract_agent
from src.rag import (
    ChromaHybridContractStore,
    LocalDeterministicEmbeddingProvider,
    ingest_contracts,
    load_all_contract_chunks,
)
from src.schemas import ContractClause, SupplierQuote, create_initial_state
from src.tools import create_contract_tools


@pytest.fixture()
def rag_store() -> ChromaHybridContractStore:
    """Her test için sıfırdan, bellek içi (ephemeral) izole RAG deposu kurar."""
    embedder = LocalDeterministicEmbeddingProvider()
    store, count = ingest_contracts(
        contracts_dir="data/contracts",
        persist_directory=None,  # Testlerde disk kirletmemek için bellek içi
        embedding_provider=embedder,
    )
    assert count >= 10
    return store


# ------------------------------------------------------------------------------
# 1. MADDE BAZLI PARÇALAMA (CHUNKING) VE METADATA TESTİ
# ------------------------------------------------------------------------------
def test_structure_aware_chunking_preserves_clauses_and_metadata() -> None:
    chunks = load_all_contract_chunks("data/contracts")
    # 4 sözleşme dosyası: 4 + 2 + 3 + 2 = 11 madde bekliyoruz
    assert len(chunks) == 11

    # Anadolu Çip 2026 Madde 4.2 eksiksiz tek parça halinde ve doğru citation ile gelmeli
    madde_42 = next(
        c for c in chunks if c.contract_id == "CNT-ALPHA-A1-2026" and c.clause_number == "Madde 4.2"
    )
    assert "%10 iskonto" in madde_42.text
    assert "%14 iskonto" in madde_42.text
    assert madde_42.status == "active"
    assert madde_42.tenant_id == "tenant_alpha"
    assert madde_42.citation == "alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026"

    # Süresi dolmuş ve Beta sözleşmelerinin metadata'ları doğru okunmuş olmalı
    assert any(c.contract_id == "CNT-ALPHA-A1-2024" and c.status == "expired" for c in chunks)
    assert any(c.contract_id == "CNT-BETA-B1-2026" and c.tenant_id == "tenant_beta" for c in chunks)


# ------------------------------------------------------------------------------
# 2. TUZAK 1: SÜRESİ DOLMUŞ (EXPIRED) SÖZLEŞME FİLTRELEME TESTİ
# ------------------------------------------------------------------------------
def test_metadata_filtering_blocks_expired_contracts(rag_store: ChromaHybridContractStore) -> None:
    # Özellikle eski sözleşmedeki "%25" ifadesini hedefleyen bir sorgu atıyoruz
    results = rag_store.hybrid_search(
        tenant_id="tenant_alpha",
        query="50 adet üzeri %25 kampanya indirimi",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=5,
    )

    assert len(results) > 0
    returned_contract_ids = {r.chunk.contract_id for r in results}
    # Süresi dolmuş 2024 sözleşmesi ASLA dönmemeli!
    assert "CNT-ALPHA-A1-2024" not in returned_contract_ids
    # Yalnızca aktif 2026 sözleşmesi dönmeli
    assert returned_contract_ids == {"CNT-ALPHA-A1-2026"}


# ------------------------------------------------------------------------------
# 3. TUZAK 2: MULTI-TENANT İZOLASYON TESTİ
# ------------------------------------------------------------------------------
def test_metadata_filtering_enforces_multi_tenant_isolation(
    rag_store: ChromaHybridContractStore,
) -> None:
    # Alpha şirketi, Beta'nın sözleşmesinde geçen "%35 özel indirim" ve "Medikal" kelimelerini aratıyor
    alpha_results = rag_store.hybrid_search(
        tenant_id="tenant_alpha",
        query="%35 özel indirim Medikal Sensör Kartı 60 gün vade",
        active_only=True,
        top_k=5,
    )
    assert all(r.chunk.tenant_id == "tenant_alpha" for r in alpha_results)
    assert "CNT-BETA-B1-2026" not in {r.chunk.contract_id for r in alpha_results}

    # Aynı aramayı Beta şirketi yaptığında kendi sözleşmesini rahatça bulabilmeli
    beta_results = rag_store.hybrid_search(
        tenant_id="tenant_beta",
        query="%35 özel indirim Medikal Sensör Kartı",
        active_only=True,
        top_k=5,
    )
    assert len(beta_results) > 0
    assert beta_results[0].chunk.contract_id == "CNT-BETA-B1-2026"


# ------------------------------------------------------------------------------
# 4. HİBRİT ARAMA (VEKTÖR + BM25) VE RRF SIRALAMA TESTİ
# ------------------------------------------------------------------------------
def test_hybrid_search_combines_semantic_and_bm25_with_rrf(
    rag_store: ChromaHybridContractStore,
) -> None:
    # A) Anlamsal arama testi: Sorguda "indirim" yazıyor, sözleşmede "iskonto" geçiyor!
    discount_results = rag_store.hybrid_search(
        tenant_id="tenant_alpha",
        query="toplu alım indirimi",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=4,
    )
    assert len(discount_results) > 0
    assert discount_results[0].chunk.clause_number == "Madde 4.2"

    # B) Tam kod eşleşme testi (BM25 gücü): "MCU-32" ürün kodu sadece Madde 1'de geçer
    sku_results = rag_store.hybrid_search(
        tenant_id="tenant_alpha",
        query="MCU-32",
        supplier_id="SUP-A1",
        active_only=True,
        top_k=4,
    )
    assert len(sku_results) > 0
    assert sku_results[0].chunk.clause_number == "Madde 1"
    assert sku_results[0].bm25_rank == 1

    # C) Sonuçlar RRF puanına göre azalan sırada olmalı
    scores = [r.rrf_score for r in discount_results]
    assert scores == sorted(scores, reverse=True)


# ------------------------------------------------------------------------------
# 5. GÜVENLİK TESTİ: RAG ARACI LLM'DEN HANGİ PARAMETRELERİ GİZLİYOR?
# ------------------------------------------------------------------------------
def test_contract_tool_hides_tenant_id_and_active_only_from_llm(
    rag_store: ChromaHybridContractStore,
) -> None:
    tools = create_contract_tools(rag_store, tenant_id="tenant_alpha")
    search_tool = tools[0]

    assert "tenant_id" not in search_tool.args
    assert "active_only" not in search_tool.args

    # Araç üzerinden yapılan aramada Beta sözleşmesi veya eski sözleşme gelmemeli
    output = search_tool.invoke({"query": "%35 özel indirim", "top_k": 5})
    assert all(item["contract_id"] != "CNT-BETA-B1-2026" for item in output)
    assert all(item["contract_id"] != "CNT-ALPHA-A1-2024" for item in output)


# ------------------------------------------------------------------------------
# 6. CONTRACT AGENT VE HALÜSİNASYON (FAKE CITATION) KORUMA TESTİ
# ------------------------------------------------------------------------------
def test_contract_agent_extracts_cited_clauses_and_blocks_hallucinated_citations(
    rag_store: ChromaHybridContractStore,
) -> None:
    state = create_initial_state(tenant_id="tenant_alpha", product_id="PRD-001")
    state["supplier_quotes"] = [
        SupplierQuote(
            tenant_id="tenant_alpha",
            supplier_id="SUP-A1",
            supplier_name="Anadolu Çip Tedarik A.Ş.",
            product_id="PRD-001",
            unit_price=120.0,
            lead_time_days=5,
            moq=50,
            reliability_score=4.8,
            valid_until=(datetime.now(timezone.utc) + timedelta(days=45)).strftime("%Y-%m-%d"),
        )
    ]

    # A) Deterministik mod: Aktif 2026 maddelerini çıkarmalı (%10 indirim, 30 gün vade; %25 yok!)
    det_update = run_contract_agent(state=state, store=rag_store, llm=None)
    clauses = det_update["contract_clauses"]
    assert len(clauses) > 0
    assert all(c.contract_id == "CNT-ALPHA-A1-2026" for c in clauses)
    assert any(c.discount_rate == 10.0 for c in clauses)
    assert any(c.payment_terms_days == 30 for c in clauses)

    # B) Mock LLM testi: LLM'in 1 gerçek + 1 uydurma kaynaklı + 1 farklı tenant'lı madde
    #    döndürdüğünü simüle ediyoruz; Guardrail yalnızca gerçek kaynağı geçirmeli!
    class _FakeStructuredRunner:
        def invoke(self, messages):  # noqa: ARG002
            return ContractExtractionOutput(
                clauses=[
                    ContractClause(
                        tenant_id="tenant_alpha",
                        contract_id="CNT-ALPHA-A1-2026",
                        supplier_id="SUP-A1",
                        clause_number="Madde 4.2",
                        title="Toplu Alım İskontosu",
                        summary="100 adet ve üzeri siparişlerde %10 iskonto.",
                        discount_rate=10.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    ),
                    ContractClause(
                        tenant_id="tenant_alpha",
                        contract_id="CNT-FAKE-999",
                        supplier_id="SUP-A1",
                        clause_number="Madde 99",
                        title="Hayali İndirim",
                        summary="LLM tarafından uydurulmuş %50 indirim!",
                        discount_rate=50.0,
                        citation="sahte_belge.pdf | Madde 99 | CNT-FAKE-999",
                    ),
                    ContractClause(
                        tenant_id="tenant_beta",
                        contract_id="CNT-BETA-B1-2026",
                        supplier_id="SUP-B1",
                        clause_number="Madde 4.1",
                        title="Sızıntı",
                        summary="Başka şirket verisi.",
                        discount_rate=35.0,
                        citation="alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026",
                    ),
                ]
            )

    class _FakeLLM:
        def with_structured_output(self, schema):  # noqa: ARG002
            return _FakeStructuredRunner()

    llm_update = run_contract_agent(state=state, store=rag_store, llm=_FakeLLM())  # type: ignore[arg-type]
    assert len(llm_update["contract_clauses"]) == 1
    assert llm_update["contract_clauses"][0].citation == "alpha_anadolu_cip_2026.md | Madde 4.2 | CNT-ALPHA-A1-2026"
    assert len(llm_update["errors"]) == 2
