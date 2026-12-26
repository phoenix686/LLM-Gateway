"""Transactional synthetic refund decisions; callers must use database transactions."""
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from packages.common.session_correlation import derive_session_ref


class RefundUnavailable(Exception):
    """The session, order or requested refund cannot be used."""


def _now(value):
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('A timezone-aware timestamp is required')
    return value.astimezone(timezone.utc)


def _digest(token):
    if not isinstance(token, str) or not token.startswith('demo_') or len(token) > 128:
        raise RefundUnavailable()
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def session_correlation(session_id):
    return 'session_' + ''.join(chr(ord('a') + int(char, 16)) for char in session_id.hex)


async def create_session(connection, customer_id, *, team_id=None, now=None):
    """Issue a synthetic session for an already authenticated demo customer."""
    now = _now(now)
    token = 'demo_' + secrets.token_urlsafe(32)
    session_id = uuid4()
    result = await connection.execute(text('''
        INSERT INTO mock_sessions (id, customer_id, token_digest, expires_at, team_id, session_ref)
        SELECT :id, id, :digest, :expires, :team, :session_ref FROM mock_customers WHERE id=:customer
        RETURNING id
    '''), {'id': session_id, 'customer': customer_id, 'digest': _digest(token),
           'expires': now + timedelta(hours=1), 'team': team_id,
           'session_ref': derive_session_ref(team_id, session_correlation(session_id)) if team_id else None})
    if result.scalar_one_or_none() is None:
        raise RefundUnavailable()
    return token


async def _session(connection, token, now, *, lock=False):
    query = '''
        SELECT id, customer_id, team_id, expires_at FROM mock_sessions
        WHERE token_digest=:digest AND expires_at>:now AND revoked_at IS NULL
    '''
    if lock:
        query += ' FOR SHARE'
    session = (await connection.execute(text(query),
        {'digest': _digest(token), 'now': now})).mappings().one_or_none()
    if session is None:
        raise RefundUnavailable()
    return session


async def authenticate_session(connection, token, *, lock=False):
    session = await _session(connection, token, _now(None), lock=lock)
    if lock and session['expires_at'] <= _now(None):
        raise RefundUnavailable()
    return session


async def claim_gateway_call(connection, token, *, now=None, limit=16, identity=None):
    """Reserve one bounded gateway call before dispatch; interrupted calls stay counted."""
    now = _now(now)
    query = '''
        UPDATE mock_sessions SET gateway_calls=gateway_calls+1
        WHERE token_digest=:digest AND expires_at>:now AND revoked_at IS NULL AND gateway_calls<:limit
    '''
    params = {'digest': _digest(token), 'now': now, 'limit': limit}
    if identity is not None:
        query += ' AND team_id=:team AND customer_id=:customer AND id=:session'
        params.update({'team': identity[0], 'customer': identity[1], 'session': identity[2]})
    session_id = (await connection.execute(text(query + ' RETURNING id'), params)).scalar_one_or_none()
    if session_id is None:
        raise RefundUnavailable()
    return session_id


async def _order(connection, customer_id, order_id, *, lock=False):
    query = '''SELECT id, customer_id, status, paid_paise, delivered_at
        FROM mock_orders WHERE id=:order_id AND customer_id=:customer'''
    if lock:
        query += ' FOR UPDATE'
    order = (await connection.execute(text(query), {
        'order_id': order_id, 'customer': customer_id,
    })).mappings().one_or_none()
    if order is None:
        raise RefundUnavailable()
    return order


def _eligible(order, reason, now):
    if order['paid_paise'] <= 0:
        return False
    if order['status'] == 'cancelled':
        return reason == 'cancelled'
    delivered = order['delivered_at']
    return (order['status'] == 'delivered' and reason == 'damaged'
            and delivered is not None and now - timedelta(days=7) <= delivered <= now)


def _proposal_hash(session_id, order_id, amount, reason, expires_at):
    value = json.dumps([str(session_id), str(order_id), amount, reason,
                        expires_at.astimezone(timezone.utc).isoformat()],
                       separators=(',', ':'))
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


async def get_order(connection, token, order_id, *, now=None):
    now = _now(now)
    session = await _session(connection, token, now)
    order = await _order(connection, session['customer_id'], order_id)
    return {name: order[name] for name in ('id', 'status', 'paid_paise', 'delivered_at')}


async def check_refund(connection, token, order_id, reason, *, now=None):
    now = _now(now)
    session = await _session(connection, token, now)
    order = await _order(connection, session['customer_id'], order_id)
    refunded = (await connection.execute(text(
        'SELECT 1 FROM mock_refunds WHERE order_id=:order_id'), {'order_id': order_id})).scalar_one_or_none()
    eligible = not refunded and _eligible(order, reason, now)
    return {'eligible': eligible, 'amount_paise': order['paid_paise'] if eligible else None}


async def propose_refund(connection, token, order_id, reason, *, now=None, expected_team=None):
    """Create a full-refund proposal after a caller supplies the customer's stated reason."""
    live_clock = now is None
    now = _now(now)
    session = await _session(connection, token, now, lock=True)
    if expected_team is not None and session['team_id'] != expected_team:
        raise RefundUnavailable()
    order = await _order(connection, session['customer_id'], order_id, lock=True)
    if live_clock:
        now = _now(None)
        if session['expires_at'] <= now:
            raise RefundUnavailable()
    refunded = (await connection.execute(text(
        'SELECT 1 FROM mock_refunds WHERE order_id=:order_id'), {'order_id': order_id})).scalar_one_or_none()
    if refunded or not _eligible(order, reason, now):
        raise RefundUnavailable()
    proposal_id = uuid4()
    expires = now + timedelta(minutes=10)
    amount = order['paid_paise']
    proposal_hash = _proposal_hash(session['id'], order_id, amount, reason, expires)
    await connection.execute(text('''
        INSERT INTO mock_refund_proposals
            (id, session_id, order_id, amount_paise, reason, proposal_hash, expires_at)
        VALUES (:id, :session, :order_id, :amount, :reason, :hash, :expires)
    '''), {'id': proposal_id, 'session': session['id'], 'order_id': order_id,
           'amount': amount, 'reason': reason, 'hash': proposal_hash, 'expires': expires})
    return {'proposal_id': proposal_id, 'order_id': order_id, 'reason': reason,
            'amount_paise': amount, 'expires_at': expires}


async def confirm_refund(connection, token, proposal_id, approve, *, now=None, expected_team=None):
    """Apply a trusted explicit decision, atomically and at most once per order."""
    if type(approve) is not bool:
        raise ValueError('An explicit boolean decision is required')
    live_clock = now is None
    now = _now(now)
    session = await _session(connection, token, now, lock=True)
    if expected_team is not None and session['team_id'] != expected_team:
        raise RefundUnavailable()
    proposal = (await connection.execute(text('''
        SELECT * FROM mock_refund_proposals
        WHERE id=:id AND session_id=:session FOR UPDATE
    '''), {'id': proposal_id, 'session': session['id']})).mappings().one_or_none()
    if proposal is None:
        raise RefundUnavailable()
    if live_clock:
        now = _now(None)
        if session['expires_at'] <= now:
            raise RefundUnavailable()
    expected_hash = _proposal_hash(session['id'], proposal['order_id'], proposal['amount_paise'],
                                   proposal['reason'], proposal['expires_at'])
    if not secrets.compare_digest(proposal['proposal_hash'], expected_hash):
        raise RefundUnavailable()
    if proposal['status'] == 'APPROVED' and approve:
        refund = (await connection.execute(text(
            'SELECT id, amount_paise FROM mock_refunds WHERE proposal_id=:id'),
            {'id': proposal_id})).mappings().one_or_none()
        if refund is None:
            raise RefundUnavailable()
        return {'status': 'APPROVED', 'refund_id': refund['id'], 'amount_paise': refund['amount_paise']}
    if proposal['status'] == 'DENIED' and not approve:
        return {'status': 'DENIED'}
    if proposal['status'] != 'PENDING' or proposal['expires_at'] <= now:
        raise RefundUnavailable()
    if not approve:
        await connection.execute(text('''
            UPDATE mock_refund_proposals SET status='DENIED', decided_at=:now WHERE id=:id
        '''), {'id': proposal_id, 'now': now})
        return {'status': 'DENIED'}
    order = await _order(connection, session['customer_id'], proposal['order_id'], lock=True)
    if live_clock:
        now = _now(None)
        if session['expires_at'] <= now or proposal['expires_at'] <= now:
            raise RefundUnavailable()
    refunded = (await connection.execute(text(
        'SELECT 1 FROM mock_refunds WHERE order_id=:order_id'),
        {'order_id': order['id']})).scalar_one_or_none()
    if refunded or order['paid_paise'] != proposal['amount_paise'] or not _eligible(order, proposal['reason'], now):
        raise RefundUnavailable()
    refund_id = uuid4()
    await connection.execute(text('''
        INSERT INTO mock_refunds (id, order_id, session_id, proposal_id, amount_paise)
        VALUES (:id, :order_id, :session, :proposal, :amount)
    '''), {'id': refund_id, 'order_id': order['id'], 'session': session['id'],
           'proposal': proposal_id, 'amount': proposal['amount_paise']})
    await connection.execute(text('''
        UPDATE mock_refund_proposals SET status='APPROVED', decided_at=:now WHERE id=:id
    '''), {'id': proposal_id, 'now': now})
    return {'status': 'APPROVED', 'refund_id': refund_id, 'amount_paise': proposal['amount_paise']}
