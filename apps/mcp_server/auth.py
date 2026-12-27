"""High-entropy, one-time-issued MCP read tokens."""
import hashlib
import secrets


def issue_read_token() -> tuple[str, str]:
    token = "tmcp_" + secrets.token_urlsafe(32)
    return token, token_digest(token)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
