"""Password and session-token primitives. No third-party dependency is required."""

import hashlib
import hmac
import secrets

PBKDF2_ITERATIONS = 240_000


def hash_password(password, salt=None):
    if not isinstance(password, str) or not 10 <= len(password) <= 128:
        raise ValueError("密码长度需为 10–128 个字符。")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return salt.hex(), digest.hex()


def verify_password(password, salt_hex, expected_hex):
    try:
        _, actual = hash_password(password, bytes.fromhex(salt_hex))
        return hmac.compare_digest(actual, expected_hex)
    except (ValueError, TypeError):
        return False


def new_session_token():
    return secrets.token_urlsafe(32)


def token_digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()
