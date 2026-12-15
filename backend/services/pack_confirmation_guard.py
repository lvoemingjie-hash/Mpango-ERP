"""Unrouted price guard for ordinary, already committed drafts.

The caller owns authentication and the transaction. Return nothing reusable:
continuation is valid only while this transaction still holds the locks.
"""
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import raiseload
from sqlalchemy.orm.attributes import set_committed_value

from core.domain.pack_pricing import PriceRefused
from models.order import Order, OrderItem, OrderStatus
from models.order_negotiation import OrderNegotiationProposal
from services import order_negotiation_service as negotiation
from services import pack_order_snapshot as snapshots
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services import reorder_service as reorder
from services.inventory_service import InventoryService
from services.order_creation_service import assert_binding
from services.pack_price_resolver import CatalogLocks, resolve_prices
from services.pack_quote_consent import require_current
from services.staff_management_service import current_staff_access


async def _authorize(db, wholesaler, actor, *, first):
    schema = 't_' + wholesaler.hex
    if (str(db.info.get('tenant_id')) != str(wholesaler) or db.info.get('tenant_schema') != schema
            or await db.scalar(text('SELECT current_schema()')) != schema):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'Wrong tenant session', status=403)
    if await db.scalar(text('SHOW transaction_isolation')) != 'read committed':
        s1.refuse('QUOTE_AUTH_SNAPSHOT_INVALID', 'A current view of authorization is required')
    # The first read holds staff_authority FOR SHARE through outer completion.
    access = await current_staff_access(db, wholesaler, schema, actor, lock=first)
    if 'orders:confirm' not in access['permissions']:
        s1.refuse('PERMISSION_DENIED', 'Current order confirmation permission required', status=403)


async def _lock_draft(db, wholesaler, retailer, order_id):
    header = await db.scalar(
        select(Order).options(raiseload(Order.items))
        .where(Order.id == order_id, Order.wholesaler_id == wholesaler,
               Order.retailer_id == retailer, Order.is_deleted.is_(False))
        .execution_options(populate_existing=True).with_for_update()
    )
    if header is None:
        s1.refuse('ORDER_NOT_FOUND', 'Order not found for this customer', status=404)
    if header.status != OrderStatus.DRAFT:
        s1.refuse('ORDER_NOT_DRAFT', 'Only a draft can enter this check')
    if header.creation_operation == negotiation.OPERATION or await db.scalar(select(
            OrderNegotiationProposal.id).where(OrderNegotiationProposal.accepted_order_id == order_id)):
        s1.refuse('NEGOTIATED_ORDER', 'Use the separate negotiated agreement check')
    if not header.created_by or header.creation_operation not in (
            'merchant-create', 'client-create', reorder.OPERATION):
        s1.refuse('DRAFT_REQUOTE_REQUIRED', 'Review a new quote for this legacy draft')

    # This describes the original agreement. It is never used to authorize
    # the current actor. _lookup also excludes our own uncommitted creations.
    origin = snapshots.Buyer(wholesaler, retailer, header.created_by, header.creation_operation)
    row = await snapshots._lookup(db, origin, Order.id == order_id)
    if row is None or not row.quote_seen or not row.quote_resolved:
        s1.refuse('DRAFT_REQUOTE_REQUIRED', 'Missing committed quote evidence')
    return origin, row, header


async def _terms(db, origin, row, source):
    if (row.currency_snapshot != source.currency or row.country_snapshot != source.country
            or str(row.registration_snapshot_id) != source.registration_id):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'Review the customer and trading currency')
    try:
        stored = (await snapshots._receipt(db, row, origin, source)).resolved
        seen = row.quote_seen
        repeat = origin.operation == reorder.OPERATION
        if repeat != ('reorder' in stored) or (repeat and row.replaces_order_id is not None):
            raise ValueError()
        if seen['purpose'] == s1.PURPOSE:
            # Historical S1 has no basis field. Explicit null belongs to
            # unbound lines in the versioned pack contract, not to S1.
            if (stored['purpose'] != s1.PURPOSE or seen['total'] != stored['total']
                    or any('basis' in line for q in (seen, stored) for line in q['lines'])):
                raise ValueError()
        elif seen['purpose'] == wire.REPLACEMENT:
            # Never recompute a pre-cancellation xmin witness on the cancelled row.
            predecessor = await db.scalar(select(Order.id).where(
                Order.id == row.replaces_order_id, Order.wholesaler_id == origin.wholesaler,
                Order.retailer_id == origin.retailer, Order.status == OrderStatus.CANCELLED,
                Order.is_deleted.is_(False)))
            if predecessor is None:
                raise ValueError()
        if repeat:
            await reorder.validate_reorder_source(db, intent=stored['reorder'], wholesaler_id=origin.wholesaler,
                                                  retailer_id=origin.retailer, lock=False)
        return stored
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError, IndexError):
        s1.refuse('ORDER_SNAPSHOT_INVALID', 'Incomplete or inconsistent draft evidence')


async def check_draft_terms(db, *, wholesaler: UUID, actor: UUID, retailer: UUID, order_id: UUID) -> None:
    """Raise a specific refusal or keep the original terms under outer locks.

    Enter before order/catalog locks. No TTL on accepted evidence. Neither
    physical capacity nor credit nor a negotiated price is decided here.
    """
    await _checked_draft(db, wholesaler=wholesaler, actor=actor, retailer=retailer, order_id=order_id)


async def _checked_draft(db, *, wholesaler, actor, retailer, order_id):
    """Internal handoff of the exact refreshed objects, never a separate approval."""
    if not db.in_transaction() or db.new or db.dirty or db.deleted:
        raise ValueError('A clean outer transaction is required')
    if not all(isinstance(i, UUID) for i in (wholesaler, actor, retailer, order_id)):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'Verified identities required', status=403)
    with db.no_autoflush:
        await _authorize(db, wholesaler, actor, first=True)
        origin, row, order = await _lock_draft(db, wholesaler, retailer, order_id)
        await assert_binding(db, wholesaler, retailer)
        items = (await db.scalars(select(OrderItem).where(OrderItem.order_id == row.id)
                                  .order_by(OrderItem.id).with_for_update()
                                  .execution_options(populate_existing=True))).all()
        # Populate the relationship only from these locked rows. Assignment via
        # the relationship setter would schedule writes under delete-orphan.
        set_committed_value(order, 'items', items)
        codes = {i.sellable_unit_id: i.sku_code for i in items}
        if not 1 <= len(items) <= 100 or None in codes or len(codes) != len(items):
            s1.refuse('ORDER_SNAPSHOT_INVALID', 'Missing or repeated draft units')

        # Acquire the full group before stock. lock_stocks re-enters that same
        # catalog set before locking I; no prepare or extra SKU locks after I.
        locks = await CatalogLocks.acquire(db, codes)
        stocks = await InventoryService().lock_stocks(db, codes, require_active=True)
        await _authorize(db, wholesaler, actor, first=False)
        await assert_binding(db, wholesaler, retailer)
        source = await s1.resolve_currency(db, wholesaler)
        stored = await _terms(db, origin, row, source)
        try:
            prices = await resolve_prices(db, source=source, retailer_id=retailer,
                                          items=[(i.sellable_unit_id, i.quantity) for i in items], locks=locks)
            current = prices.quote(actor_id=origin.actor, operation=origin.operation)
        except PriceRefused as exc:
            s1.refuse(exc.code, 'This selection cannot currently be sold')
        try:
            require_current(stored, current)
        except PriceRefused as exc:
            if exc.code != 'PRICE_PREVIEW_STALE':
                s1.refuse(exc.code, 'Unable to verify the packaging evidence')
            s1.refuse('DRAFT_REQUOTE_REQUIRED', 'Review the changed terms and obtain fresh consent')
        return order, stocks
