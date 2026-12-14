"""Internal quote boundary. No route, order writer, reservation or policy authoring.

Pass decoded JSON *before* a permissive request model can drop fields or
coerce quantities. Identity and path arguments come from the authenticated
caller, never from the body. A prior token is for comparison only.
"""
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import text

from core.domain.pack_pricing import PriceRefused
from schemas.order import WholesalerOrderItemCreate
from schemas.pricing_quote import QuoteRequest
from schemas.reorder import ReorderQuoteRequest, ReorderSelection
from services import pack_order_snapshot as snapshots
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services import reorder_service as reorder
from services.pack_price_resolver import resolve_prices
from services.pricing_quote_service import refuse


class _Item(WholesalerOrderItemCreate):
    model_config = {'extra': 'forbid', 'from_attributes': False}
    quantity: int = Field(strict=True, ge=1, le=10000)


class _Request(QuoteRequest):
    items: list[_Item] = Field(min_length=1, max_length=100)


def _parse(model, raw):
    if not isinstance(raw, dict):
        refuse('VALIDATION_ERROR', 'Expected a quote request object', status=422)
    try:
        return model.model_validate(raw, strict=True)
    except ValidationError:
        refuse('VALIDATION_ERROR', 'Check the item selectors and whole quantities', status=422)


async def merchant_quote(db, raw, *, wholesaler: UUID, actor: UUID,
                         replaces: UUID | None = None, previous_token: str | None = None):
    request = _parse(_Request, raw)
    if not request.retailer_id:
        refuse('RETAILER_REQUIRED', 'Select a retailer', status=422)
    try:
        retailer = UUID(request.retailer_id)
    except ValueError:
        refuse('RETAILER_REQUIRED', 'Select a valid retailer', status=422)
    buyer = snapshots.Buyer(wholesaler, retailer, actor, 'merchant-create')
    return await _quote(db, buyer, request, replaces, None, previous_token)


async def client_quote(db, raw, *, wholesaler: UUID, actor: UUID, retailer: UUID,
                       replaces: UUID | None = None, source_order_id: UUID | None = None,
                       previous_token: str | None = None):
    if source_order_id is not None and replaces is not None:
        refuse('REORDER_CONTEXT_REQUIRED', 'A reorder cannot replace a draft')
    if source_order_id is not None:
        request = _parse(ReorderQuoteRequest, raw)
        operation = reorder.OPERATION
    else:
        request = _parse(_Request, raw)
        if request.retailer_id is not None:
            refuse('QUOTE_CONTEXT_CHANGED', 'Retailer comes from your identity', status=400)
        operation = 'client-create'
    buyer = snapshots.Buyer(wholesaler, retailer, actor, operation)
    return await _quote(db, buyer, request, replaces, source_order_id, previous_token)


async def _cart(db, request, schema):
    # Resolve compatibility codes in one tenant-qualified query. UUID-only
    # inputs need no lookup before the authoritative price snapshot.
    codes = {i.sku_code for i in request.items if i.sku_code}
    by_code = {}
    if codes:
        rows = await db.execute(text(f"""
            SELECT id, sku_code FROM "{schema}".skus
            WHERE sku_code = ANY(CAST(:codes AS text[])) AND NOT is_deleted
        """), {'codes': sorted(codes)})
        for sid, code in rows:
            if code in by_code:
                refuse('SELLABLE_UNIT_UNAVAILABLE', 'Select a unique sales unit')
            by_code[code] = sid
    items = []
    for item in request.items:
        sid = UUID(item.sellable_unit_id) if item.sellable_unit_id else by_code.get(item.sku_code)
        if not sid or (item.sku_code and sid != by_code.get(item.sku_code)):
            refuse('SELLABLE_UNIT_NOT_FOUND', 'The stable item selectors do not match', status=400)
        items.append((sid, item.quantity))
    return snapshots.Cart(tuple(items))


async def _reorder_cart(db, buyer, source_id, request):
    source = await reorder.load_source(db, source_order_id=source_id,
                                       wholesaler_id=buyer.wholesaler, retailer_id=buyer.retailer)
    choices = request.model_dump(exclude_none=True).get('selections')
    decisions = reorder.canonical_selections(source, choices)
    audit = reorder._audit(source, decisions)
    items = tuple((UUID(i['sellable_unit_id']), i['quantity']) for i in reorder._selected_items(audit))
    selections = tuple(ReorderSelection.model_validate(row) for row in decisions)
    return snapshots.Cart(items, source_id, selections), audit


def _review_reason(previous, current):
    if previous is None:
        return None
    old = wire.read_for_lookup(previous)
    if not wire.in_scope(old, s1.context(current)):
        refuse('QUOTE_CONTEXT_CHANGED', 'Use the quote for the current customer and operation')
    try:
        wire.require_live(old)
    except HTTPException as exc:
        if exc.detail['code'] != 'QUOTE_EXPIRED':
            raise
        return 'QUOTE_EXPIRED'
    if old.get('replacement') != current.get('replacement'):
        return 'REPLACEMENT_CHANGED'
    if old['purpose'] == s1.PURPOSE:
        if old.get('reorder') != current.get('reorder'):
            return 'REORDER_SELECTION_CHANGED'
        if any(line['basis'] is not None for line in current['lines']):
            return 'PACKAGING_TERMS_CHANGED'
        if s1.economic_lines(old) != s1.economic_lines(current):
            return 'ITEMS_OR_PRICES_CHANGED'
    elif not wire.matches(old, current):
        # A digest alone cannot tell us which price, policy or selection changed.
        return 'QUOTE_TERMS_CHANGED'
    return None


_PUBLIC_LINE = ('sku_id', 'sku_code', 'product_name', 'quantity', 'unit',
                'package_quantity', 'display_label', 'unit_price', 'subtotal', 'revision', 'source')


def _check_plain_claims(claims):
    """S1 is signed, not encrypted. Fail closed if its public schema grows."""
    allowed = set(s1.context(claims)) | {'purpose', 'iat', 'exp', 'lines', 'total', 'reorder'}
    if set(claims) - allowed or any(set(line) != set(_PUBLIC_LINE) for line in claims['lines']):
        refuse('QUOTE_INVALID', 'Unexpected ordinary quote fields')
    if 'reorder' in claims:
        # Only the requesting customer's own historical unit identities and
        # decisions belong in the legacy signature. Never carry internal notes.
        original = claims['reorder']
        fields = {'source_item_id', 'sellable_unit_id', 'identity_status', 'unit', 'package_quantity', 'quantity'}
        if (set(original) != {'version', 'source_order_id', 'source_currency', 'source_lines', 'selections'}
                or any(set(row) != fields for row in original['source_lines'])
                or any(set(row) - set(ReorderSelection.model_fields) for row in original['selections'])):
            refuse('QUOTE_INVALID', 'Unexpected historical quote fields')


def _project(resolved, cart, reason):
    token = wire.issue(resolved)
    claims = wire.read_for_lookup(token)
    if claims['purpose'] == s1.PURPOSE:
        _check_plain_claims(claims)
    result = dict(quote_token=token, signature_version=token.partition('.')[0].upper(),
                  currency=resolved['currency'], country=resolved['country'],
                  total=resolved['total'], expires_at=claims['exp'],
                  lines=[{key: row[key] for key in _PUBLIC_LINE} for row in resolved['lines']],
                  reconsent_reason=reason, intent='create')
    if 'replacement' in resolved:
        result.update(intent='replace', replaces_order_id=resolved['replacement']['id'])
    if 'reorder' in resolved:
        result.update(intent='reorder', source_order_id=str(cart.source_order_id),
                      selections=[row.model_dump(exclude_none=True) for row in cart.selections])
    return result


async def _quote(db, buyer, request, replaces, source_id, previous):
    if not all(isinstance(value, UUID) for value in (buyer.wholesaler, buyer.retailer, buyer.actor)):
        refuse('QUOTE_CONTEXT_CHANGED', 'Authenticated trading identity required', status=403)
    if source_id is not None and not isinstance(source_id, UUID):
        refuse('REORDER_CONTEXT_REQUIRED', 'Select a valid source order', status=422)
    source = await buyer.authorize(db, replacing=replaces is not None)
    target = await snapshots._draft(db, buyer, replaces, lock=False) if replaces is not None else None
    audit = None
    if source_id is not None:
        cart, audit = await _reorder_cart(db, buyer, source_id, request)
    else:
        cart = await _cart(db, request, source.tenant_schema)
    if len(dict(cart.items)) != len(cart.items):
        refuse('QUOTE_DUPLICATE_LINE', 'A sellable unit may occur only once', status=422)
    cart.selected()
    try:
        prices = await resolve_prices(db, source=source, retailer_id=buyer.retailer, items=cart.items)
        resolved = prices.quote(actor_id=buyer.actor, operation=buyer.operation)
        if audit is not None:
            reorder.validate_source_selection(audit, resolved)
            resolved['reorder'] = audit
        else:
            # Recheck against the same statement that priced the UUIDs.
            actual = {row['sku_id']: row['sku_code'] for row in resolved['lines']}
            for item, (sid, _) in zip(request.items, cart.items, strict=True):
                if item.sku_code and item.sku_code != actual[str(sid)]:
                    refuse('SELLABLE_UNIT_NOT_FOUND', 'Refresh the selected unit', status=400)
        if target is not None:
            resolved['replacement'] = target
        return _project(resolved, cart, _review_reason(previous, resolved))
    except PriceRefused as exc:
        refuse(exc.code, 'Cannot quote all selected sales units')
