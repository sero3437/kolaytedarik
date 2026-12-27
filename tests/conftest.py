# ==============================================================================
# ORTAK TEST AYARLARI (conftest.py)
# Amacı: .env dosyasında geçerli bir GEMINI_API_KEY tanımlı olsa bile
# tüm otomatik testlerin (pytest) daima çevrimdışı/yerel (local) embedding
# sağlayıcısını kullanmasını ve canlı API çağrısı yapmamasını garantilemektir.
# ==============================================================================

import pytest


@pytest.fixture(autouse=True)
def _force_local_embedding_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Her testte varsayılan embedding sağlayıcısını 'local' olarak sabitler."""
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
