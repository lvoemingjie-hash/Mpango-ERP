"""Internal quote wire format. Only sign server-resolved snapshots.

P2 binds both the economic offer and the full packaging dependencies without
transporting labels or trusting client-supplied lines. P3 is exclusively for
draft replacement, including ordinary items. Never use a quote as auth.
"""
import base64
import binascii
import hmac
import json
import time
from hashlib import sha256
from uuid import UUID

from services import pricing_quote_service as s1
from services.pack_quote_consent import consent_bytes

PURPOSE = 'mpango.pack.quote.v2'
REPLACEMENT = 'mpango.pack.replace.v3'
_PREFIX = {PURPOSE: 'p2', REPLACEMENT: 'p3'}
_PURPOSE = {prefix: purpose for purpose, prefix in _PREFIX.items()}


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _mac(body: str, purpose: str = PURPOSE) -> str:
    from core.config import get_settings
    key = hmac.digest(get_settings().SECRET_KEY.encode(), purpose.encode(), 'sha256')
    return _encode(hmac.digest(key, (_PREFIX[purpose] + '.' + body).encode('ascii'), 'sha256'))


def _digest(value) -> str:
    return sha256(s1.canonical_bytes(value)).hexdigest()


def claims(quote: dict) -> dict:
    """Recompute only on a server snapshot, never from wire prices."""
    common = dict(scope=_digest(s1.context(quote)), consent=sha256(consent_bytes(quote)).hexdigest())
    if 'replacement' in quote:
        if 'reorder' in quote or quote['operation'] not in ('merchant-create', 'client-create'):
            s1.refuse('QUOTE_CONTEXT_CHANGED', 'A reorder cannot replace a draft')
        return dict(common, purpose=REPLACEMENT, replacement=quote['replacement'])
    return dict(common, purpose=PURPOSE, reorder=_digest(quote.get('reorder')))


def issue(quote: dict) -> str:
    if 'replacement' not in quote and all('basis' in line and line['basis'] is None for line in quote['lines']):
        return s1.sign_quote(plain_payload(quote))
    now = int(time.time())
    times = dict(iat=now, exp=now + s1.QUOTE_SECONDS)
    payload = claims(quote) | times
    purpose = payload['purpose']
    if not _valid(payload):
        s1.refuse('QUOTE_INVALID', 'Incomplete server quote')
    body = _encode(s1.canonical_bytes(payload))
    token = _PREFIX[purpose] + '.' + body + '.' + _mac(body, purpose)
    if len(token) > s1.QUOTE_TOKEN_MAX_LENGTH:
        s1.refuse('QUOTE_BUDGET_EXCEEDED', 'Select fewer lines before requesting consent', status=422)
    return token


def plain_payload(quote: dict) -> dict:
    if 'replacement' in quote or not quote['lines'] or any(line['basis'] is not None for line in quote['lines']):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'Only ordinary items may use S1')
    now = int(time.time())
    lines = [{k: v for k, v in line.items() if k != 'basis'} for line in quote['lines']]
    return dict(quote, purpose=s1.PURPOSE, iat=now, exp=now + s1.QUOTE_SECONDS, lines=lines)


def _digest_format(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def _valid(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    replacement = payload.get('purpose') == REPLACEMENT
    extra = 'replacement' if replacement else 'reorder'
    if (set(payload) != {'purpose', 'iat', 'exp', 'scope', 'consent', extra}
            or type(payload['iat']) is not int or type(payload['exp']) is not int
            or payload['exp'] - payload['iat'] != s1.QUOTE_SECONDS
            or not _digest_format(payload['scope']) or not _digest_format(payload['consent'])):
        return False
    if not replacement:
        return payload['purpose'] == PURPOSE and _digest_format(payload['reorder'])
    target = payload['replacement']
    if (not isinstance(target, dict) or set(target) != {'id', 'revision'}
            or not isinstance(target['id'], str) or not _digest_format(target['revision'])):
        return False
    try:
        return str(UUID(target['id'])) == target['id']
    except ValueError:
        return False


def read_for_lookup(token: str) -> dict:
    """Authenticate before lookup. Expiry may only be waived for committed matches."""
    if isinstance(token, str) and token.startswith('s1.'):
        return s1.read_quote(token, check_expiry=False)
    try:
        if not isinstance(token, str) or len(token) > s1.QUOTE_TOKEN_MAX_LENGTH:
            raise ValueError()
        prefix, body, mac = token.split('.')
        purpose = _PURPOSE[prefix]
        if not hmac.compare_digest(mac, _mac(body, purpose)):
            raise ValueError()
        raw = base64.b64decode(body + '=' * (-len(body) % 4), altchars=b'-_', validate=True)
        payload = json.loads(raw)
        if (not _valid(payload) or payload['purpose'] != purpose
                or _encode(s1.canonical_bytes(payload)) != body
                or payload['iat'] > int(time.time()) + 5):
            raise ValueError()
        return payload
    except (KeyError, ValueError, TypeError, binascii.Error, RecursionError):
        s1.refuse('QUOTE_INVALID', 'The server quote cannot be verified')


def in_scope(payload: dict, expected: dict) -> bool:
    if payload['purpose'] == s1.PURPOSE:
        return s1.context(payload) == expected
    return payload['scope'] == _digest(expected)


def require_live(payload: dict) -> None:
    if payload['exp'] <= int(time.time()):
        s1.refuse('QUOTE_EXPIRED', 'Refresh the quote before submitting')


def matches(payload: dict, resolved: dict) -> bool:
    if not _valid(payload):
        return False
    if payload['purpose'] == PURPOSE and not any(line['basis'] is not None for line in resolved['lines']):
        return False
    return claims(resolved) == {k: v for k, v in payload.items() if k not in ('iat', 'exp')}
