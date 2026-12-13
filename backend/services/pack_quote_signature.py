"""Internal quote wire format. Only sign server-resolved snapshots.

P2 binds both the economic offer and the full packaging dependencies without
transporting labels or trusting client-supplied lines. Never use it as auth.
"""
import base64
import binascii
import hmac
import json
import time
from hashlib import sha256

from services import pricing_quote_service as s1
from services.pack_quote_consent import consent_bytes

PURPOSE = 'mpango.pack.quote.v2'


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _mac(body: str) -> str:
    from core.config import get_settings
    key = hmac.digest(get_settings().SECRET_KEY.encode(), PURPOSE.encode(), 'sha256')
    return _encode(hmac.digest(key, ('p2.' + body).encode('ascii'), 'sha256'))


def _digest(value) -> str:
    return sha256(s1.canonical_bytes(value)).hexdigest()


def claims(quote: dict) -> dict:
    """Recompute only on a server snapshot, never from wire prices."""
    return dict(purpose=PURPOSE, scope=_digest(s1.context(quote)),
                consent=sha256(consent_bytes(quote)).hexdigest(),
                reorder=_digest(quote.get('reorder')))


def issue(quote: dict) -> str:
    if all('basis' in line and line['basis'] is None for line in quote['lines']):
        return s1.sign_quote(plain_payload(quote))
    now = int(time.time())
    times = dict(iat=now, exp=now + s1.QUOTE_SECONDS)
    body = _encode(s1.canonical_bytes(claims(quote) | times))
    token = 'p2.' + body + '.' + _mac(body)
    if len(token) > s1.QUOTE_TOKEN_MAX_LENGTH:
        s1.refuse('QUOTE_BUDGET_EXCEEDED', 'Select fewer lines before requesting consent', status=422)
    return token


def plain_payload(quote: dict) -> dict:
    if not quote['lines'] or any(line['basis'] is not None for line in quote['lines']):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'Only ordinary items may use S1')
    now = int(time.time())
    lines = [{k: v for k, v in line.items() if k != 'basis'} for line in quote['lines']]
    return dict(quote, purpose=s1.PURPOSE, iat=now, exp=now + s1.QUOTE_SECONDS, lines=lines)


def _valid(payload: dict) -> bool:
    if (not isinstance(payload, dict)
            or set(payload) != {'purpose', 'iat', 'exp', 'scope', 'consent', 'reorder'}
            or payload['purpose'] != PURPOSE
            or type(payload['iat']) is not int or type(payload['exp']) is not int
            or payload['exp'] - payload['iat'] != s1.QUOTE_SECONDS):
        return False
    return all(isinstance(payload[k], str) and len(payload[k]) == 64
               and all(c in '0123456789abcdef' for c in payload[k])
               for k in ('scope', 'consent', 'reorder'))


def read_for_lookup(token: str) -> dict:
    """Authenticate before lookup. Expiry may only be waived for committed matches."""
    if isinstance(token, str) and token.startswith('s1.'):
        return s1.read_quote(token, check_expiry=False)
    try:
        if not isinstance(token, str) or len(token) > s1.QUOTE_TOKEN_MAX_LENGTH:
            raise ValueError()
        prefix, body, mac = token.split('.')
        if prefix != 'p2' or not hmac.compare_digest(mac, _mac(body)):
            raise ValueError()
        raw = base64.b64decode(body + '=' * (-len(body) % 4), altchars=b'-_', validate=True)
        payload = json.loads(raw)
        if (not _valid(payload) or _encode(s1.canonical_bytes(payload)) != body
                or payload['iat'] > int(time.time()) + 5):
            raise ValueError()
        return payload
    except (ValueError, TypeError, binascii.Error, RecursionError):
        s1.refuse('QUOTE_INVALID', 'The server quote cannot be verified')


def in_scope(payload: dict, expected: dict) -> bool:
    if payload['purpose'] == s1.PURPOSE:
        return s1.context(payload) == expected
    return payload['scope'] == _digest(expected)


def require_live(payload: dict) -> None:
    if payload['exp'] <= int(time.time()):
        s1.refuse('QUOTE_EXPIRED', 'Refresh the quote before submitting')


def matches(payload: dict, resolved: dict) -> bool:
    return (_valid(payload) and any(line['basis'] is not None for line in resolved['lines'])
            and claims(resolved) == {k: payload[k] for k in ('purpose', 'scope', 'consent', 'reorder')})
