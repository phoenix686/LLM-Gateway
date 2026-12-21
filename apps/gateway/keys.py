"""Team API key issuance and per-request lookup."""
import hashlib
import secrets
from uuid import uuid4
from sqlalchemy import text


def issue_key():
    value = 'tm_' + secrets.token_urlsafe(32)
    return value, key_digest(value)


def key_digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


async def authenticate(connection, value):
    if not isinstance(value, str) or not value.startswith('tm_') or len(value) > 128:
        return None
    result = await connection.execute(text('''SELECT t.id FROM teams t JOIN team_keys k ON k.team_id=t.id
        WHERE k.digest=:digest AND k.revoked_at IS NULL AND t.enabled = true'''), {'digest': key_digest(value)})
    return result.scalar_one_or_none()


async def revoke(connection, team_id, key_id):
    result = await connection.execute(text('''UPDATE team_keys SET revoked_at = CURRENT_TIMESTAMP
        WHERE id=:id AND team_id=:team AND revoked_at IS NULL'''), {'id': key_id, 'team': team_id})
    return result.rowcount == 1
