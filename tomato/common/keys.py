import hashlib
import secrets


def new_key() -> tuple[str, str, str]:
    """Returns the key, its hash, and the prefix that is safe to show."""
    key = "tmt_" + secrets.token_urlsafe(32)
    return key, hash_key(key), key[:10]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()
