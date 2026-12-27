# ==============================================================================
# KİMLİK DOĞRULAMA & PAROLA YARDIMCILARI (auth_utils.py)
# Amacı:
# - Tuzlu PBKDF2-HMAC-SHA256 parola özeti (hash) üretme ve doğrulama
# - Oturum token'ları için SHA-256 hash üretme (DB'de düz token asla tutulmaz)
# - E-posta format doğrulama ve normalleştirme (trim + lowercase)
# - Parola politikası (en az 10 karakter; demo hesaplar muaftır)
# - Rastgele geçici parola üretme
# ==============================================================================

import hashlib
import hmac
import re
import secrets
from typing import Optional

VALID_ROLES = ("viewer", "operator", "approver", "admin")
MIN_PASSWORD_LENGTH = 10
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PBKDF2_ITERATIONS = 100_000


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """Parolayı rastgele tuz (salt) ve PBKDF2-HMAC-SHA256 ile güvenli hash'e dönüştürür."""
    actual_salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        actual_salt,
        _PBKDF2_ITERATIONS,
    )
    return f"{actual_salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Girilen parolayı kayıtlı tuzlu hash ile sabit zamanlı (timing-safe) karşılaştırır."""
    if not stored_hash or "$" not in stored_hash:
        return False
    salt_hex, expected_hex = stored_hash.split("$", 1)
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        _PBKDF2_ITERATIONS,
    ).hex()
    return hmac.compare_digest(actual, expected_hex)


# Bilinmeyen e-posta denemelerinde zamanlama farkını azaltmak için sahte parola hash'i
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(24))


def hash_session_token(raw_token: str) -> str:
    """Oturum token'ının SHA-256 özetini (hex) üretir; DB'de yalnızca bu özet saklanır."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def normalize_and_validate_email(email: str) -> str:
    """E-postayı kırpar (trim), küçük harfe çevirir ve temel biçimini doğrular."""
    cleaned = (email or "").strip().lower()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.match(cleaned):
        raise ValueError("Geçerli bir e-posta adresi giriniz.")
    return cleaned


def validate_password_policy(password: str, is_demo: bool = False) -> None:
    """Parola uzunluğunu doğrular. Demo hesaplar 10 karakter kuralından muaftır."""
    if not password:
        raise ValueError("Şifre boş olamaz.")
    if not is_demo and len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Şifre en az {MIN_PASSWORD_LENGTH} karakter olmalıdır.")
    if len(password) > 128:
        raise ValueError("Şifre en fazla 128 karakter olabilir.")


def generate_temp_password(length: int = 16) -> str:
    """Yeni kullanıcı veya şifre sıfırlama için en az 10 karakterli rastgele geçici şifre üretir."""
    actual_len = max(MIN_PASSWORD_LENGTH, length)
    return secrets.token_urlsafe(actual_len)[:actual_len]
