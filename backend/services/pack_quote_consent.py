"""Comparison of server-generated snapshots only. No signature or permission grant.

The caller verifies token authenticity, expiry for new intent, and current
authorization. Committed replay requires the durable original result and key.
"""
from hashlib import sha256
from hmac import compare_digest

from core.domain.pack_pricing import PriceRefused, PricingMode
from services.pricing_quote_service import PURPOSE, canonical_bytes, context, economic_lines


def _checked_basis(line):
    basis = line['basis']
    if basis is None:
        return None
    keys = {'version', 'group_id', 'product_id', 'case_sku_id', 'bottle_sku_id',
            'bottles_per_case', 'mode', 'policy_revision', 'revision', 'source'}
    integers = {'version', 'bottles_per_case', 'policy_revision', 'revision'}
    if line['source'] in ('DERIVED_BASE_CASE', 'DERIVED_RETAILER_CASE'):
        keys.update(('case_revision', 'case_source', 'case_price'))
        integers.add('case_revision')
    if (not isinstance(basis, dict) or set(basis) != keys
            or any(type(basis[k]) is not int or basis[k] < 0 for k in integers)
            or any(not isinstance(basis[k], str) or not basis[k] for k in keys - integers)
            or basis['version'] != 1 or basis['bottles_per_case'] < 2
            or basis['mode'] not in tuple(PricingMode)
            or line['sku_id'] not in (basis['case_sku_id'], basis['bottle_sku_id'])
            or type(line['revision']) is not int or basis['revision'] != line['revision']
            or basis['source'] != line['source']):
        raise PriceRefused('QUOTE_DEPENDENCIES_INVALID')
    return basis


def consent_bytes(quote: dict) -> bytes:
    """Canonical consent, excluding descriptive labels and ordinary SKU revisions."""
    try:
        lines = economic_lines(quote)
        for economic, full in zip(lines, quote['lines'], strict=True):
            # Null means explicitly unbound. Missing never means "use today's basis".
            economic['basis'] = _checked_basis(full)
        return canonical_bytes(dict(version='pack-consent-v1', context=context(quote),
                                    lines=lines, total=quote['total']))
    except (KeyError, ValueError, TypeError) as exc:
        raise PriceRefused('QUOTE_DEPENDENCIES_INVALID') from exc


def require_current(seen: dict, current: dict) -> None:
    """For new intent current must be freshly resolved, never the submitted payload."""
    # An authenticated old S1 quote has no basis fields at all. Only the
    # freshly resolved unbound set can take the economic-only compatibility path.
    if seen.get('purpose') == PURPOSE and all('basis' not in line for line in seen['lines']):
        if (all(line['basis'] is None for line in current['lines'])
                and context(seen) == context(current)
                and economic_lines(seen) == economic_lines(current)):
            return
        raise PriceRefused('PRICE_PREVIEW_STALE')
    if consent_bytes(seen) != consent_bytes(current):
        raise PriceRefused('PRICE_PREVIEW_STALE')


def intent_digest(quote: dict, *, request_key: str, command: dict) -> str:
    """Bind the original consent to all non-price command fields (including target)."""
    if not isinstance(request_key, str) or not request_key.strip() or not isinstance(command, dict):
        raise PriceRefused('INVALID_COMMAND')
    body = canonical_bytes(dict(version='pack-intent-v1', key=request_key, command=command,
                                consent=sha256(consent_bytes(quote)).hexdigest()))
    return sha256(body).hexdigest()


def require_committed_match(seen: dict, *, request_key: str, command: dict, stored_digest: str) -> None:
    """Only compare to an already committed receipt. Never authorizes a new write."""
    actual = intent_digest(seen, request_key=request_key, command=command)
    if not isinstance(stored_digest, str) or not compare_digest(stored_digest.encode(), actual.encode()):
        raise PriceRefused('IDEMPOTENCY_CONFLICT')
