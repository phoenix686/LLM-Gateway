"""Team-scoped, payload-free request correlation for application sessions."""
import hashlib
import re

from uuid import UUID
from packages.common.privacy import sensitive_identifier

_SESSION_ID = re.compile(r'[A-Za-z0-9._:-]{1,128}')
_SESSION_REF = re.compile(r'[a-f0-9]{64}')


def valid_session_ref(value):
    return isinstance(value, str) and _SESSION_REF.fullmatch(value) is not None


def derive_session_ref(team_id: UUID, session_id: str) -> str:
    if (not isinstance(team_id, UUID) or not isinstance(session_id, str)
            or _SESSION_ID.fullmatch(session_id) is None or sensitive_identifier(session_id)):
        raise ValueError('Invalid session identifier')
    return hashlib.sha256(team_id.bytes + b'\0' + session_id.encode('ascii')).hexdigest()
