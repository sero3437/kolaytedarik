# ==============================================================================
# PHASE 5A EK DÜZELTME TESTLERİ (test_phase5a_tier_and_timeout_fixes.py)
# 1) _live_text_supports_discount her oranı kendi eşiği / aralığıyla eşleştirmeli;
#    belirsiz eşleşmelerde indirim uygulanmamalı.
# 2) GeminiEmbeddingProvider gerçek HttpOptions(timeout=ms) ile asılı kalan
#    yerel sunucuda kısa sürede zaman aşımına uğramalı (embed_query & embed_documents)
#    ve FallbackContractStore 60 saniye boyunca Gemini'yi atlamalıdır.
# ==============================================================================

import socket
import threading
import time

import pytest

from src.agents.contract_agent import _live_text_supports_discount
from src.config.llm_factory import is_recoverable_provider_error
from src.rag.chunker import load_all_contract_chunks
from src.rag.embeddings import GeminiEmbeddingProvider, LocalDeterministicEmbeddingProvider
from src.rag.store import ChromaHybridContractStore, FallbackContractStore


def test_5a_fix_tier_matching_open_ended():
    text = "Tek seferde verilen 100 adet ve üzeri siparişlerde %8 iskonto uygulanır. 250 adet ve üzeri toplu siparişlerde %15 iskonto geçerlidir."
    title = "Kademeli İskonto"
    # 130 adet -> %8 kabul, %15 red
    assert _live_text_supports_discount(text, title, 8.0, 130)[0] is True
    assert _live_text_supports_discount(text, title, 15.0, 130)[0] is False
    # 260 adet -> %15 kabul, %8 red (üst kademe geçerli!)
    assert _live_text_supports_discount(text, title, 15.0, 260)[0] is True
    assert _live_text_supports_discount(text, title, 8.0, 260)[0] is False
    # 99 adet -> %8 red, %0 kabul
    assert _live_text_supports_discount(text, title, 8.0, 99)[0] is False
    assert _live_text_supports_discount(text, title, 0.0, 99)[0] is True


def test_5a_fix_tier_matching_ranges():
    text = "100-199 adet aralığındaki siparişlerde %5, 200 adet ve üzerindeki siparişlerde %11 oranında indirim uygulanır."
    title = "Kademeli Tenzilat"
    # 150 adet -> %5 kabul, %11 red
    assert _live_text_supports_discount(text, title, 5.0, 150)[0] is True
    assert _live_text_supports_discount(text, title, 11.0, 150)[0] is False
    # 200 adet -> %11 kabul, %5 red
    assert _live_text_supports_discount(text, title, 11.0, 200)[0] is True
    assert _live_text_supports_discount(text, title, 5.0, 200)[0] is False
    # 99 adet -> %5 red, %0 kabul
    assert _live_text_supports_discount(text, title, 5.0, 99)[0] is False
    assert _live_text_supports_discount(text, title, 0.0, 99)[0] is True


def test_5a_fix_tier_matching_turkish_word_numbers_and_ambiguous():
    words_tiered = (
        "yüz adet ve üzeri siparişlerde yüzde sekiz indirim, "
        "iki yüz elli adet ve üzeri siparişlerde yüzde on beş indirim uygulanır."
    )
    assert _live_text_supports_discount(words_tiered, "İskonto", 8.0, 130)[0] is True
    assert _live_text_supports_discount(words_tiered, "İskonto", 15.0, 130)[0] is False
    assert _live_text_supports_discount(words_tiered, "İskonto", 15.0, 260)[0] is True
    assert _live_text_supports_discount(words_tiered, "İskonto", 8.0, 260)[0] is False

    rate_after_or_before = "Liste fiyatı üzerinden %6,5 oranında tenzilat 80 ve yukarısı siparişlerde geçerlidir."
    assert _live_text_supports_discount(rate_after_or_before, "Ekstra İndirim", 6.5, 80)[0] is True
    assert _live_text_supports_discount(rate_after_or_before, "Ekstra İndirim", 6.5, 79)[0] is False

    two_hundred = "İki yüz adet ve fazlası alımlarda %12 oranında fiyat kırması uygulanır."
    assert _live_text_supports_discount(two_hundred, "Hacim", 12.0, 200)[0] is True
    assert _live_text_supports_discount(two_hundred, "Hacim", 12.0, 199)[0] is False

    # Belirsiz ifade (oran var ama eşleşme belirsiz) -> uygulanmamalı!
    ambiguous = "Özel şartlarda %7 veya %14 iskonto görüşülebilir."
    assert _live_text_supports_discount(ambiguous, "Fiyat", 7.0, 150)[0] is False
    assert _live_text_supports_discount(ambiguous, "Fiyat", 14.0, 150)[0] is False


def _start_blackhole_server():
    """Bağlantıyı kabul eden ama asla yanıt vermeyen yerel TCP sunucusu."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(10)
    port = srv.getsockname()[1]
    stop = threading.Event()
    conns: list[socket.socket] = []

    def _serve():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                conns.append(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    th = threading.Thread(target=_serve, daemon=True)
    th.start()

    def _close():
        stop.set()
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        srv.close()

    return port, _close


def test_5a_fix_embedding_real_timeout_and_60s_cooldown():
    port, close_srv = _start_blackhole_server()
    try:
        # 1) Doğrudan embed_query ve embed_documents kısa sürede zaman aşımına uğramalı
        embedder = GeminiEmbeddingProvider(
            api_key="dummy-test-key",
            model_name="models/gemini-embedding-001",
            timeout_seconds=1.5,
            base_url=f"http://127.0.0.1:{port}",
        )

        t0 = time.monotonic()
        with pytest.raises(Exception) as exc_q:
            embedder.embed_query("toplu alım indirimi")
        dt_q = time.monotonic() - t0
        assert dt_q < 5.0, f"embed_query çok uzun bekledi: {dt_q:.2f}s"
        assert is_recoverable_provider_error(exc_q.value), f"Kurtarılabilir hata değil: {type(exc_q.value)}"

        t1 = time.monotonic()
        with pytest.raises(Exception) as exc_d:
            embedder.embed_documents(["belge 1", "belge 2"])
        dt_d = time.monotonic() - t1
        assert dt_d < 5.0, f"embed_documents çok uzun bekledi: {dt_d:.2f}s"
        assert is_recoverable_provider_error(exc_d.value), f"Kurtarılabilir hata değil: {type(exc_d.value)}"

        # 2) FallbackContractStore ilk hatadan sonra 60 saniye Gemini'yi atlamalı (3 ardışık arama < 5s)
        chunks = load_all_contract_chunks("data/contracts")
        local_store = ChromaHybridContractStore(
            embedding_provider=LocalDeterministicEmbeddingProvider(),
            persist_directory=None,
        )
        local_store.upsert_chunks(chunks)

        # primary_store indeksli gibi davranıp yalnızca query sırasında blackhole sunucuyu kullansın
        class _HangingPrimaryStore:
            def __init__(self):
                self.calls = 0

            def upsert_chunks(self, cs):
                return len(cs)

            def hybrid_search(self, **kwargs):
                self.calls += 1
                embedder.embed_query(kwargs["query"])
                return []

        primary = _HangingPrimaryStore()
        fb_store = FallbackContractStore(
            primary_store=primary,
            fallback_store=local_store,
            primary_provider_name="gemini:models/gemini-embedding-001",
            fallback_provider_name="local-deterministic-256",
            cooldown_seconds=60.0,
        )

        t2 = time.monotonic()
        r1 = fb_store.hybrid_search(tenant_id="tenant_alpha", query="toplu alım indirimi", active_only=True, top_k=3)
        r2 = fb_store.hybrid_search(tenant_id="tenant_alpha", query="ödeme vadesi", active_only=True, top_k=3)
        r3 = fb_store.hybrid_search(tenant_id="tenant_alpha", query="gecikme cezası", active_only=True, top_k=3)
        dt_all = time.monotonic() - t2

        assert len(r1) > 0 and len(r2) > 0 and len(r3) > 0
        assert fb_store.last_fallback_active is True
        assert primary.calls == 1, f"60s bekleme devredeyken primary yalnızca 1 kez çağrılmalıydı, gerçek={primary.calls}"
        assert dt_all < 5.0, f"3 arama toplam çok uzun sürdü: {dt_all:.2f}s"
    finally:
        close_srv()
