"""Internal order evidence only. No HTTP handler, order writer, or stock authority.

A trusted caller supplies the authenticated identity, never prices or evidence.
Prepare in the order transaction before inventory locks. The caller retains
responsibility for stock, cancelling the locked draft and the outer commit.
"""
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from sqlalchemy import literal_column, select, text

from core.domain.pack_pricing import PriceRefused
from models.order import Order, OrderItem
from schemas.reorder import ReorderSelection
from services import order_creation_service as creation
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services import reorder_service as reorder
from services.pack_price_resolver import CatalogLocks, resolve_prices
from services.pack_quote_consent import require_current
from services.pricing_quote_service import canonical_bytes, refuse
from services.staff_management_service import current_staff_access


@dataclass(frozen=True)
class Buyer:
    wholesaler: UUID
    retailer: UUID
    actor: UUID
    operation: str

    async def authorize(self, db, *, reading=False, replacing=False):
        schema = 't_' + self.wholesaler.hex
        if (str(db.info.get('tenant_id')) != str(self.wholesaler)
                or db.info.get('tenant_schema') != schema
                or await db.scalar(text('SELECT current_schema()')) != schema):
            refuse('QUOTE_CONTEXT_CHANGED', 'Tenant session mismatch', status=403)
        if await db.scalar(text('SHOW transaction_isolation')) != 'read committed':
            refuse('QUOTE_AUTH_SNAPSHOT_INVALID', 'Authorization requires a current snapshot')
        access = await current_staff_access(db, self.wholesaler, schema, self.actor)
        required = {
            'merchant-create': {'orders:create'},
            'client-create': {'client:orders:create'},
            'client-reorder': {'client:orders:create', 'client:orders:read'},
        }.get(self.operation)
        if replacing and self.operation == 'merchant-create':
            required.add('orders:update')
        if reading and required:
            required = {'orders:read'} if self.operation == 'merchant-create' else {'client:orders:read'}
        if not required or not required.issubset(access['permissions']):
            refuse('PERMISSION_DENIED', 'Current order permission required', status=403)
        await creation.assert_binding(db, self.wholesaler, self.retailer)
        if self.operation != 'merchant-create':
            mapped = await db.scalar(text("""
                SELECT tenant_user_id FROM public.wholesaler_retailer_bindings
                WHERE wholesaler_id=:wid AND retailer_id=:rid AND status='active' AND NOT is_deleted
            """), dict(wid=self.wholesaler, rid=self.retailer))
            if mapped != self.actor or 'retailer_operator' not in access['roles']:
                refuse('NO_RETAILER_LINK', 'Current client mapping required', status=403)
        return await s1.resolve_currency(db, self.wholesaler)

    def context(self, source):
        return dict(tenant=source.tenant_schema, wholesaler=str(self.wholesaler),
                    retailer=str(self.retailer), actor=str(self.actor), operation=self.operation,
                    registration=source.registration_id, country=source.country, currency=source.currency)


@dataclass(frozen=True)
class Cart:
    items: tuple[tuple[UUID, int], ...]
    source_order_id: UUID | None = None
    selections: tuple[ReorderSelection, ...] = ()

    def selected(self):
        if not 1 <= len(self.items) <= 100 or any(
            not isinstance(sid, UUID) or type(q) is not int or not 1 <= q <= 10000 for sid, q in self.items
        ) or len(dict(self.items)) != len(self.items):
            refuse('QUOTE_SELECTION_INVALID', 'Select one to 100 distinct sales units', status=422)
        return sorted((str(sid), q) for sid, q in self.items)

    async def audit(self, db, buyer, *, lock):
        selected = self.selected()
        if buyer.operation != reorder.OPERATION:
            if self.source_order_id is not None or self.selections:
                refuse('QUOTE_CONTEXT_CHANGED', 'Unexpected source order')
            return None
        if not self.source_order_id or not 1 <= len(self.selections) <= 100:
            refuse('REORDER_CONTEXT_REQUIRED', 'Provide the source and each line decision')
        source = await reorder.load_source(db, source_order_id=self.source_order_id,
                                           wholesaler_id=buyer.wholesaler, retailer_id=buyer.retailer, lock=lock)
        decisions = [s.model_dump(exclude_none=True) for s in self.selections]
        audit = reorder._audit(source, reorder.canonical_selections(source, decisions))
        expected = sorted((i['sellable_unit_id'], i['quantity']) for i in reorder._selected_items(audit))
        if selected != expected:
            refuse('REORDER_SELECTION_INVALID', 'The cart differs from the historical selections')
        return audit


async def _resolve(db, buyer, cart, source, audit, *, lock):
    locks = await CatalogLocks.acquire(db, dict(cart.items)) if lock else None
    snapshot = await resolve_prices(db, source=source, retailer_id=buyer.retailer,
                                    items=cart.items, locks=locks)
    quote = snapshot.quote(actor_id=buyer.actor, operation=buyer.operation)
    if audit is not None:
        reorder.validate_source_selection(audit, quote)
        quote['reorder'] = audit
    return quote


async def _draft(db, buyer, target, *, lock):
    """Scope first. On submission take the existing parent lock before catalog locks.

    Use a fresh statement after any wait to see committed effects and child
    rows. Hash both content and tuple versions (including edits reverted during
    the offer). This witness is never recomputed for a committed receipt.
    """
    if buyer.operation == reorder.OPERATION:
        refuse('REORDER_CONTEXT_REQUIRED', 'A reorder cannot replace a draft')
    if not isinstance(target, UUID):
        refuse('QUOTE_CONTEXT_CHANGED', 'A draft identifier is required')
    stmt = select(Order.id).where(Order.id == target, Order.wholesaler_id == buyer.wholesaler,
                                  Order.retailer_id == buyer.retailer, Order.is_deleted.is_(False))
    if await db.scalar(stmt.with_for_update() if lock else stmt) is None:
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)
    row = (await db.execute(text("""
        SELECT o.status, o.created_by, o.creation_operation,
               EXISTS (SELECT 1 FROM payments WHERE order_id=o.id)
            OR EXISTS (SELECT 1 FROM order_credit_holds WHERE order_id=o.id)
            OR EXISTS (SELECT 1 FROM inventory_reservations WHERE order_id=o.id)
            OR EXISTS (SELECT 1 FROM ledger_entries WHERE reference_type='order' AND reference_id=o.id)
            OR EXISTS (SELECT 1 FROM orders WHERE replaces_order_id=o.id) AS has_effect,
            jsonb_build_array(o.xmin::text, to_jsonb(o),
                (SELECT jsonb_agg(jsonb_build_array(i.xmin::text, to_jsonb(i)) ORDER BY i.id)
                 FROM order_items i WHERE i.order_id=o.id))::text AS witness
        FROM orders o WHERE o.id=:target AND o.wholesaler_id=:wid AND o.retailer_id=:rid
          AND NOT o.is_deleted
    """), dict(target=target, wid=buyer.wholesaler, rid=buyer.retailer))).one_or_none()
    if row is None or row.status != 'draft' or row.has_effect:
        refuse('DRAFT_REPLACEMENT_NOT_ALLOWED', 'Only a zero-effect draft can be replaced')
    if buyer.operation == 'client-create' and (
            row.created_by != buyer.actor or row.creation_operation != 'client-create'):
        refuse('DRAFT_REPLACEMENT_NOT_ALLOWED', 'Only your own client draft can be replaced', status=403)
    return dict(id=str(target), revision=sha256(row.witness.encode()).hexdigest())


async def preview(db, buyer: Buyer, cart: Cart, *, replaces: UUID | None = None):
    source = await buyer.authorize(db, replacing=replaces is not None)
    target = await _draft(db, buyer, replaces, lock=False) if replaces is not None else None
    audit = await cart.audit(db, buyer, lock=False)
    resolved = await _resolve(db, buyer, cart, source, audit, lock=False)
    if target is not None:
        resolved['replacement'] = target
    return resolved, wire.issue(resolved)


def _fingerprint(seen, resolved, *, notes, replaces, key):
    if seen['purpose'] == s1.PURPOSE:
        return creation.accepted_fingerprint(seen, notes=notes, replaces_order_id=replaces,
                                             reorder_intent=seen.get('reorder'))
    # Bind both JSONB records for durable integrity. On replay compare the
    # submitted consent separately, excluding fresh issue times.
    return sha256(canonical_bytes(dict(version=2, key=key, seen=seen, resolved=resolved,
                                       notes=notes, replaces=str(replaces) if replaces else None))).hexdigest()


def _check_offer(seen, current):
    if seen['purpose'] in (wire.PURPOSE, wire.REPLACEMENT):
        if not wire.matches(seen, current):
            refuse('PRICE_PREVIEW_STALE', 'Review the new packaging terms')
    else:
        if seen.get('reorder') != current.get('reorder'):
            refuse('QUOTE_CONTEXT_CHANGED', 'Source selection changed')
        try:
            require_current(seen, current)
        except PriceRefused as exc:
            refuse(exc.code, 'Request a current quote')


@dataclass(frozen=True)
class NewSnapshot:
    """Values for existing order columns. Not a receipt until committed."""
    fields: dict


@dataclass(frozen=True)
class Committed:
    order_id: UUID
    resolved: dict


async def _lookup(db, buyer, predicate):
    # MVCC excludes other sessions' pending rows. A visible tuple older than
    # our top XID cannot be ours. For younger tuples (including released
    # savepoints), check the writer's actual commit state, not its lock.
    # age() compares 32-bit XIDs relative to the same reference; add their
    # distance to the full top XID so this also works across an epoch boundary.
    state = literal_column("""CASE
        WHEN pg_current_xact_id_if_assigned() IS NULL THEN true
        WHEN age(orders.xmin) > age(pg_current_xact_id_if_assigned()::xid) THEN true
        ELSE pg_xact_status((pg_current_xact_id_if_assigned()::text::bigint
            + age(pg_current_xact_id_if_assigned()::xid) - age(orders.xmin))::text::xid8)
            = 'committed'
        END""").label('committed')
    row = (await db.execute(select(Order.__table__, state).where(
        Order.wholesaler_id == buyer.wholesaler, Order.retailer_id == buyer.retailer,
        Order.created_by == buyer.actor, Order.creation_operation == buyer.operation,
        predicate))).one_or_none()
    if row is not None and (row.is_deleted or row.committed is not True):
        refuse('ORDER_COMMIT_UNPROVEN', 'Verify the prior transaction before retrying')
    return row


async def read_snapshot(db, buyer: Buyer, order_id: UUID) -> Committed:
    """Creator-scoped historical read. No quote token, price or policy lookup."""
    source = await buyer.authorize(db, reading=True)
    row = await _lookup(db, buyer, Order.id == order_id)
    if row is None:
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)
    return await _receipt(db, row, buyer, source)


async def _receipt(db, row, buyer, source):
    # No pricing query. Check persisted header, offer and every sold unit.
    seen, quote = row.quote_seen, row.quote_resolved
    try:
        if (s1.context(quote) != buyer.context(source)
                or row.currency_snapshot != quote['currency'] or row.country_snapshot != quote['country']
                or str(row.registration_snapshot_id) != quote['registration']
                or s1.amount_string(row.total_amount, quote['currency']) != quote['total']
                or _fingerprint(seen, quote, notes=row.notes, replaces=row.replaces_order_id,
                                key=row.creation_key_digest) != row.creation_fingerprint):
            raise ValueError()
        if seen['purpose'] in (wire.PURPOSE, wire.REPLACEMENT):
            if not wire.matches(seen, quote):
                raise ValueError()
            if seen['purpose'] == wire.REPLACEMENT and seen['replacement']['id'] != str(row.replaces_order_id):
                raise ValueError()
        elif (seen['purpose'] != s1.PURPOSE or s1.context(seen) != s1.context(quote)
              or s1.economic_lines(seen) != s1.economic_lines(quote)
              or seen.get('reorder') != quote.get('reorder')):
            raise ValueError()
        items = (await db.execute(select(OrderItem.__table__).where(
            OrderItem.order_id == row.id).order_by(OrderItem.sellable_unit_id))).all()
        if not items or len(items) != len(quote['lines']):
            raise ValueError()
        for item, line in zip(items, quote['lines'], strict=True):
            if (item.is_deleted or item.identity_status != 'stable'
                    or str(item.sellable_unit_id) != line['sku_id'] or item.quantity != line['quantity']
                    or item.unit_snapshot != line['unit']
                    or item.package_quantity_snapshot != Decimal(line['package_quantity'])
                    or item.product_name != line['product_name'] or item.sku_code != line['sku_code']
                    or item.display_label_snapshot != line['display_label']
                    or item.unit_price != Decimal(line['unit_price']) or item.subtotal != Decimal(line['subtotal'])
                    or item.subtotal != item.unit_price * item.quantity):
                raise ValueError()
        if sum(i.subtotal for i in items) != row.total_amount:
            raise ValueError()
    except (ValueError, TypeError, KeyError, ArithmeticError):
        refuse('ORDER_SNAPSHOT_INVALID', 'Cannot verify the original order evidence')
    return Committed(row.id, quote)


async def prepare(db, buyer: Buyer, cart: Cart, *, token: str, request_key: str,
                  notes: str | None = None, replaces: UUID | None = None) -> NewSnapshot | Committed:
    """Reauthorize before lookup. Only an exact durable match can bypass expiry.

    This is the first lock boundary of a future submit, not a hook to run
    from inside an already stock-locked transaction.
    """
    source = await buyer.authorize(db, replacing=replaces is not None)
    incoming = wire.read_for_lookup(token)
    expected = buyer.context(source)
    if not wire.in_scope(incoming, expected):
        refuse('QUOTE_CONTEXT_CHANGED', 'The quote is for a different trading context')
    if buyer.operation == reorder.OPERATION and replaces is not None:
        refuse('REORDER_CONTEXT_REQUIRED', 'A reorder cannot replace a draft')
    key = creation.creation_key_digest(request_key)
    scope = dict(wid=buyer.wholesaler, rid=buyer.retailer, actor=buyer.actor,
                 operation=buyer.operation, key=key)
    digest = sha256(canonical_bytes({k: str(v) for k, v in scope.items()})).digest()
    await db.execute(text('SELECT pg_advisory_xact_lock(:identity)'),
                     {'identity': int.from_bytes(digest[:8], 'big', signed=True)})
    row = await _lookup(db, buyer, Order.creation_key_digest == key)
    audit = await cart.audit(db, buyer, lock=row is None)
    if row is not None:
        receipt = await _receipt(db, row, buyer, source)
        saved = receipt.resolved
        if (row.notes != notes or row.replaces_order_id != replaces or saved.get('reorder') != audit
                or cart.selected() != [(x['sku_id'], x['quantity']) for x in saved['lines']]
                or incoming['purpose'] != row.quote_seen['purpose']):
            refuse('ORDER_CREATE_IDEMPOTENCY_CONFLICT', 'This key committed a different intent')
        if incoming['purpose'] in (wire.PURPOSE, wire.REPLACEMENT):
            if not wire.matches(incoming, saved):
                refuse('ORDER_CREATE_IDEMPOTENCY_CONFLICT', 'The original packaging terms differ')
        else:
            creation.assert_committed_intent(row, _fingerprint(incoming, saved, notes=notes,
                                             replaces=replaces, key=key), audit)
        return receipt

    wire.require_live(incoming)
    # S1/P2 can still identify historical replacements above. Neither was
    # signed for a target, so neither can authorize a new replacement.
    fresh = None
    if incoming['purpose'] == wire.REPLACEMENT:
        target = incoming['replacement']
        if target['id'] != str(replaces):
            refuse('QUOTE_CONTEXT_CHANGED', 'Request a quote for this exact draft')
        fresh = await _draft(db, buyer, replaces, lock=True)
        if fresh != target:
            refuse('DRAFT_REPLACEMENT_STALE', 'The draft changed. Review it again')
    elif replaces is not None:
        refuse('QUOTE_CONTEXT_CHANGED', 'A replacement requires a draft-specific quote')
    current = await _resolve(db, buyer, cart, source, audit, lock=True)
    if fresh is not None:
        current['replacement'] = fresh
    _check_offer(incoming, current)
    if incoming['purpose'] == s1.PURPOSE:
        current = wire.plain_payload(current)
    fingerprint = _fingerprint(incoming, current, notes=notes, replaces=replaces, key=key)
    # Acceptance is the last synchronous check before handing the snapshot
    # to the writer, not entry into the possibly blocking catalog lookup.
    wire.require_live(incoming)
    return NewSnapshot(dict(quote_seen=incoming, quote_resolved=current,
                            country_snapshot=source.country, currency_snapshot=source.currency,
                            registration_snapshot_id=UUID(source.registration_id),
                            creation_operation=buyer.operation, creation_key_digest=key,
                            creation_fingerprint=fingerprint, replaces_order_id=replaces))
