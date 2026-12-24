"""Control-plane password hashing and opaque session tokens."""
import base64
import hashlib
import hmac
import secrets


def password_hash(password):
    if not isinstance(password, str) or not 16 <= len(password) <= 256:
        raise ValueError('Password must contain 16 to 256 characters')
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return 'scrypt$' + base64.urlsafe_b64encode(salt).decode() + '$' + base64.urlsafe_b64encode(digest).decode()


def verify_password(password, encoded):
    try:
        if not isinstance(password, str) or len(password) > 256:
            return False
        algorithm, encoded_salt, encoded_digest = encoded.split('$')
        salt = base64.b64decode(encoded_salt, altchars=b'-_', validate=True)
        expected = base64.b64decode(encoded_digest, altchars=b'-_', validate=True)
        if algorithm != 'scrypt' or len(salt) != 16 or len(expected) != 32:
            return False
        actual = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, UnicodeError):
        return False


def issue_session():
    token = 'tc_' + secrets.token_urlsafe(32)
    return token, session_digest(token)


def session_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()
