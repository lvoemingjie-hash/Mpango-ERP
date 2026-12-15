"""Internal, unmounted quote submission. Caller owns authentication and commit."""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from uuid import UUID

from crud.order import create_order
from services import pack_order_snapshot as snapshots
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services.inventory_service import InventoryService
from services.order_command_service import OrderCommandService
from services.pack_inventory import find_groups, pack_stocks, require_pack_capacity
from services.pack_order_snapshot import Buyer, Cart


@dataclass(frozen=True)
class DraftResult:
    order_id: UUID
    resolved: dict
    replayed: bool


async def _capacity(db, lines):
    # prepare already holds the full 048 catalog set. Re-enter the same
    # set, never acquire missing catalog locks from inside a stock lock.
    codes = {UUID(i['sku_id']): i['sku_code'] for i in lines}
    stocks = await InventoryService().lock_stocks(db, codes, require_active=True)
    groups = await find_groups(db, codes)
    pack = await pack_stocks(db, groups, stocks)
    quantities = {UUID(i['sku_id']): i['quantity'] for i in lines}
    require_pack_capacity(pack, quantities, code='ORDER_VALIDATION_FAILED', status_code=400)
    for sid, qty in quantities.items():
        if sid not in groups and stocks[sid].quantity_on_hand < qty:
            s1.refuse('ORDER_VALIDATION_FAILED', 'Insufficient stock for the selected quantity', status=400)


async def _recheck(db, buyer, resolved, replaces):
    # The authority SHARE lock is already held. Re-read mutable mappings
    # and registration in READ COMMITTED after any advisory/row wait.
    source = await buyer.authorize(db, replacing=replaces is not None)
    if buyer.context(source) != s1.context(resolved):
        s1.refuse('QUOTE_CONTEXT_CHANGED', 'The trading context changed while submitting')


async def persist_draft(db, buyer: Buyer, cart: Cart, *, token: str, request_key: str,
                        notes: str | None = None, replaces: UUID | None = None) -> DraftResult:
    """Enter before any stock locks with trusted identity and canonical SKU IDs.

    A new result is provisional until the outer transaction commits. A replay
    uses only the durable original terms, even when the current catalog differs.
    """
    if db.new or db.dirty or db.deleted:
        raise ValueError('Draft submission requires a clean unit of work')
    with db.no_autoflush:
        prepared = await snapshots.prepare(db, buyer, cart, token=token, request_key=request_key,
                                           notes=notes, replaces=replaces)
        if isinstance(prepared, snapshots.Committed):
            await _recheck(db, buyer, prepared.resolved, replaces)
            return DraftResult(prepared.order_id, prepared.resolved, True)

        fields = prepared.fields
        resolved = fields['quote_resolved']
        lines = resolved['lines']
        if buyer.operation != 'client-reorder':
            await _capacity(db, lines)
        items = [dict(sellable_unit_id=i['sku_id'], product_name=i['product_name'],
                      sku_code=i['sku_code'], unit_snapshot=i['unit'],
                      package_quantity_snapshot=Decimal(i['package_quantity']),
                      display_label_snapshot=i['display_label'], quantity=i['quantity'],
                      unit_price=Decimal(i['unit_price'])) for i in lines]
        async with db.begin_nested():
            await _recheck(db, buyer, resolved, replaces)
            if replaces is not None:
                # Parent already locked. Recheck the zero-effect witness before cancellation.
                target = await snapshots._draft(db, buyer, replaces, lock=False)
                if target != resolved['replacement']:
                    s1.refuse('DRAFT_REPLACEMENT_STALE', 'Review the changed draft again')
            with localcontext() as amounts:
                amounts.prec = 28
                # Final acceptance: no more business lock acquisition or
                # repricing before the first INSERT. Never use resolved.exp.
                wire.require_live(fields['quote_seen'])
                order = await create_order(db, str(buyer.wholesaler), str(buyer.retailer),
                                           items, notes, str(buyer.actor))
            for key, value in fields.items():
                setattr(order, key, value)
            await db.flush()
            if replaces is not None:
                await OrderCommandService(db).cancel_order(replaces, updated_by=str(buyer.actor))
            return DraftResult(order.id, resolved, False)
