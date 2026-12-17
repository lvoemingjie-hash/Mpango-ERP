"""Order command service — the ONLY production order-status writer (R1).

CTO-AUTH-MPANGO-ORDER-STATE-AUTHORITY-R1-IMPLEMENTATION-2026-09-15.
Frozen business decisions implemented here:

- Confirm: locked-fresh read -> domain validation -> deterministic stock
  locks -> availability + reservations -> CONFIRMED -> credit reservation
  on the retailer binding. NO receivable/revenue/payment ledger entries
  (the former service-path ``post_order_confirmation`` is gone; there is
  deliberately NO configuration switch to bring it back).
- Cancel: locked-fresh read -> domain validation -> EXPLICIT rejection of
  locked-fresh PAID/PARTIALLY_PAID with 409 REFUND_WORKFLOW_NOT_IMPLEMENTED
  (temporary fail-closed: refund/funds disposition is not implemented; this
  is NOT stated as a permanent business prohibition) -> release owned
  reservations with aggregate updates -> CANCELLED.
- Every FOR UPDATE read used for a state decision uses
  ``populate_existing=True``; the check, the side effects and the single
  status assignment all act on that same refreshed object.
- Ordinary draft cancellation results in CANCELLED (the domain matrix
  gained the DRAFT->CANCELLED edge). VOIDED stays an internal state and is
  written by no route.
- Notification intents are typed, request-private values returned to the
  caller on the command result. They never touch ORM objects, module
  globals or public responses, and nothing is sent before the caller's
  transaction commits. Recipients are resolved from real retailer contact
  data at dispatch time; no placeholder addresses or phone numbers exist
  anywhere in this module.

Transaction ownership: the caller (HTTP tenant middleware or test harness)
owns the transaction; every command here runs inside it and never commits.

Lock order: lock the order (and accepted proposal, if any) first. Before
inventory writes, lock all SKUs by UUID, then all products by UUID, then
all stock rows by SKU UUID. Confirm, fulfill and return derive that set
from order items. Cancel derives it from ACTIVE RESERVATIONS, then locks
the owned reservation rows FOR UPDATE ordered by (sku_code, id) — the
historical cancel inverse order (reservations before stocks) is closed.
A legacy DRAFT order (no active reservations) cancels as a pure status
transition. A full cross-order proof and its limits are documented in
the implementation report.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from functools import wraps
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.domain.order_state import (
    InvalidStateTransitionError,
    OrderInvariantViolation,
    OrderState,
    is_terminal_state,
    is_valid_transition,
)
from core.structured_logging import get_logger
from models.inventory_reservation import InventoryReservation
from models.order import Order
from models.order_credit_hold import OrderCreditHold

logger = get_logger(__name__)

# Temporary fail-closed policy (CTO frozen decision): refund / funds
# disposition is not implemented in this round.
REFUND_WORKFLOW_NOT_IMPLEMENTED = "REFUND_WORKFLOW_NOT_IMPLEMENTED"

# R2 integrity codes: hold-lifecycle/attribution corruption is a hard 409
# with ZERO persisted writes — never a silent repair or best-effort release.
CREDIT_HOLD_MISMATCH = "CREDIT_HOLD_MISMATCH"
BINDING_NOT_FOUND = "BINDING_NOT_FOUND"


def _uuid_or_none(value) -> Optional[uuid.UUID]:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None

# F1: the generic transition path must NEVER perform a bare-state write for
# these targets — each has an explicit command (confirm/cancel/fulfill/
# return) or the canonical payment service (PAID/PARTIALLY_PAID).
COMMAND_OWNED_TARGETS = frozenset(
    {OrderState.CONFIRMED, OrderState.CANCELLED, OrderState.PAID,
     OrderState.PARTIALLY_PAID, OrderState.FULFILLED, OrderState.RETURNED})


@dataclass(frozen=True)
class OrderNotificationIntent:
    """Request-private notification intent (typed, no recipient baked in).

    Recipients are resolved from real retailer contact data at dispatch
    time by the post-commit dispatcher.
    """

    event: str            # "order_confirmed" | "order_fulfilled"
    order_id: uuid.UUID
    retailer_id: uuid.UUID


@dataclass
class OrderCommandResult:
    """Typed command result; carries request-private notification intents."""

    order: Order
    released_reservations: list[InventoryReservation] = field(default_factory=list)
    credit_reserved: Optional[Decimal] = None
    notification_intents: list[OrderNotificationIntent] = field(default_factory=list)


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": code, "message": message},
    )


@dataclass(frozen=True)
class _DraftScope:
    wholesaler: uuid.UUID
    retailer: uuid.UUID
    actor: uuid.UUID


@dataclass(frozen=True)
class _NegotiatedScope(_DraftScope):
    proposal_id: uuid.UUID
    version: int
    digest: str


def _publish_confirmations(session):
    if not session.in_nested_transaction():
        for result, intents in session.info.pop('pending_pack_confirmations', ()):
            result.notification_intents.extend(intents)


def _discard_confirmations(session, transaction):
    if transaction.parent is None:
        session.info.pop('pending_pack_confirmations', None)


@dataclass(frozen=True)
class _AgreementScope:
    wholesaler: uuid.UUID


def _protect_legacy_agreement(command):
    """Give just legacy S3 a savepoint, leaving the single confirmation writer intact."""
    @wraps(command)
    async def guarded(self, order_id, *, updated_by=None, _scope=None):
        from services.order_negotiation_service import protect_confirmation_actor

        if _scope is not None:
            if not isinstance(_scope, _DraftScope):
                raise ValueError("Unexpected confirmation scope")
            return await command(self, order_id, updated_by=updated_by, _scope=_scope)

        actor = _uuid_or_none(updated_by)
        merchant = await protect_confirmation_actor(self.db, order_id, actor) if actor else None
        if merchant is None:
            return await command(self, order_id, updated_by=updated_by)

        # Permission protection precedes the order lock. Only this wrapper can
        # supply the discovered S3 identity. Recheck it against the locked row.
        async with self.db.begin_nested():
            result = await command(self, order_id, updated_by=updated_by,
                                   _scope=_AgreementScope(merchant))

        # HTTP retains the list itself until the outer transaction ends.
        session = self.db.sync_session
        if not event.contains(session, "after_commit", _publish_confirmations):
            event.listen(session, "after_commit", _publish_confirmations)
            event.listen(session, "after_transaction_end", _discard_confirmations)
        intents, result.notification_intents = result.notification_intents, []
        session.info.setdefault("pending_pack_confirmations", []).append((result, intents))
        return result

    return guarded


class OrderCommandService:
    """Single production writer of ``orders.status``.

    The one and only direct status-assignment statement lives in
    :meth:`_assign_status`. Static guard:
    ``tests/order_state_r1/test_static_guards.py``.
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self._locked_order: Optional[Order] = None

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def confirm_saved_draft(
        self, order_id: uuid.UUID, *, wholesaler: uuid.UUID, retailer: uuid.UUID, actor: uuid.UUID,
    ) -> OrderCommandResult:
        """Internal only. The authenticated caller owns a clean outer transaction.

        No notification is consumable until the actual outer commit. Exceptions
        must propagate to the caller. The savepoint also prevents a caller that
        catches a late refusal from committing just the reservations/status.
        """
        return await self._confirm_internal(order_id, _DraftScope(wholesaler, retailer, actor))

    async def confirm_negotiated_draft(
        self, order_id: uuid.UUID, *, wholesaler: uuid.UUID, retailer: uuid.UUID, actor: uuid.UUID,
        proposal_id: uuid.UUID, version: int, digest: str,
    ) -> OrderCommandResult:
        """Internal merchant decision. The intent identifies the agreement, never its price."""
        return await self._confirm_internal(
            order_id, _NegotiatedScope(wholesaler, retailer, actor, proposal_id, version, digest),
        )

    async def _confirm_internal(self, order_id, scope: _DraftScope) -> OrderCommandResult:
        db = self.db
        if (not db.in_transaction() or db.in_nested_transaction()
                or db.new or db.dirty or db.deleted):
            raise ValueError("A clean outer confirmation transaction is required")
        session = db.sync_session
        if not event.contains(session, "after_commit", _publish_confirmations):
            event.listen(session, "after_commit", _publish_confirmations)
            event.listen(session, "after_transaction_end", _discard_confirmations)

        async with db.begin_nested():
            result = await self.confirm_order(
                order_id, updated_by=str(scope.actor), _scope=scope,
            )
        intents, result.notification_intents = result.notification_intents, []
        session.info.setdefault("pending_pack_confirmations", []).append((result, intents))
        return result

    async def _decide_negotiated(self, order, proposal, parties, scope: _NegotiatedScope):
        from services.order_negotiation_service import decide_pack_confirmation

        stocks = await self._prelock_stocks(order.items, require_active=True)
        await decide_pack_confirmation(
            self.db, order, proposal, parties, version=scope.version, digest=scope.digest,
        )
        return stocks

    @_protect_legacy_agreement
    async def confirm_order(
        self,
        order_id: uuid.UUID,
        *,
        updated_by: Optional[str] = None,
        _scope: _DraftScope | _AgreementScope | None = None,
    ) -> OrderCommandResult:
        """Confirm a DRAFT order: reserve inventory, reserve credit, CONFIRMED.

        No ledger entries of any kind are posted (frozen business decision).
        """
        if not isinstance(_scope, _DraftScope):
            from services import order_negotiation_service as negotiation

            order = await self._load_locked(order_id)
            actor = _uuid_or_none(updated_by)
            if actor is None:
                raise _conflict(
                    "CONFIRM_ACTOR_REQUIRED",
                    "Confirming an order requires an acting user "
                    "(updated_by); synthetic no-actor holds are reserved for "
                    "the 039 migration backfill",
                )

            self._validate_transition(order, OrderState.CONFIRMED)
            self._validate_item_identities(order)

            proposal = await negotiation.lock_confirmation_proposal(self.db, order)
            merchant = _scope.wholesaler if _scope else None
            if merchant != (order.wholesaler_id if proposal is not None else None):
                raise _conflict("NEGOTIATION_CONTEXT_CHANGED", "Review the changed order")
            if proposal is not None:
                await negotiation._lock_items(self.db, order)

            items = sorted(order.items, key=lambda i: str(i.sellable_unit_id))
            for item in items:
                if item.sellable_unit_id is None:
                    raise _conflict(
                        "ORDER_ITEM_SELLABLE_ID_REQUIRED",
                        f"Order item '{item.id}' requires explicit legacy mapping",
                    )
            stocks = await self._prelock_stocks(items, require_active=True)

            # Quote refresh reuses the SKU and product locks already held.
            # Stock eligibility and quote consent both precede economic writes.
            from services.order_creation_service import validate_draft_for_confirmation
            await validate_draft_for_confirmation(self.db, order)
            if proposal is not None:
                await negotiation.decide_legacy_confirmation(self.db, order, proposal, actor)
        else:
            # Both internal commands use the same savepoint and outer commit hooks.
            actor = _scope.actor
            if not self.db.in_nested_transaction() or updated_by != str(actor):
                raise ValueError("Expected the internal confirmation transaction")
            if isinstance(_scope, _NegotiatedScope):
                from services import order_negotiation_service as negotiation

                order, proposal, parties = await negotiation._lock_accepted_draft(
                    self.db, order_id=order_id, proposal_id=_scope.proposal_id,
                    wholesaler_id=_scope.wholesaler, retailer_id=_scope.retailer, actor_id=actor,
                )
                self._validate_transition(order, OrderState.CONFIRMED)
                self._validate_item_identities(order)
                stocks = await self._decide_negotiated(order, proposal, parties, _scope)
            else:
                from services.pack_confirmation_guard import _checked_draft

                order, stocks = await _checked_draft(
                    self.db, wholesaler=_scope.wholesaler, retailer=_scope.retailer,
                    actor=actor, order_id=order_id,
                )
                self._validate_transition(order, OrderState.CONFIRMED)
                self._validate_item_identities(order)

        reservations = await self._reserve_inventory(order, stocks)

        self._assign_status(order, OrderState.CONFIRMED, updated_by)
        await self.db.flush()

        credit_reserved = await self._open_credit_hold(order, updated_by, actor=actor)

        return OrderCommandResult(
            order=order,
            released_reservations=[],
            credit_reserved=credit_reserved,
            notification_intents=[
                OrderNotificationIntent(
                    event="order_confirmed",
                    order_id=order.id,
                    retailer_id=order.retailer_id,
                ),
            ],
        )

    async def cancel_order(
        self,
        order_id: uuid.UUID,
        *,
        updated_by: Optional[str] = None,
    ) -> OrderCommandResult:
        """Cancel a DRAFT or CONFIRMED order, releasing owned reservations.

        Locked-fresh PAID/PARTIALLY_PAID are rejected 409
        REFUND_WORKFLOW_NOT_IMPLEMENTED (temporary fail-closed policy).
        VOIDED is deliberately NOT the ordinary cancel result.
        """
        order = await self._load_locked(order_id)

        self._validate_transition(order, OrderState.CANCELLED)

        # Frozen decision: fail-closed until refund/funds disposition exists.
        if order.status.value in ("paid", "partially_paid"):
            raise _conflict(
                REFUND_WORKFLOW_NOT_IMPLEMENTED,
                "Cancellation of paid or partially paid orders is not "
                "available because the refund/funds disposition workflow "
                "is not implemented",
            )

        # F3: the cancel stock set derives from the order's ACTIVE
        # RESERVATIONS, never from order.items — legacy DRAFT orders (no
        # reservations) cancel cleanly, and legacy orders WITH reservations
        # release exactly what was reserved, using the shared inventory lock order.
        stocks = await self._prelock_reservation_stocks(order)

        released = await self._release_reservations(order, stocks)

        # R2 C2 gate: verify the full reservation snapshot and release the
        # hold exactly once. Lock order: order -> stocks -> reservations ->
        # hold -> binding (the binding is touched last, inside the gate).
        credit_released = await self._settle_cancel_hold(order, updated_by)

        self._assign_status(order, OrderState.CANCELLED, updated_by)
        await self.db.flush()

        return OrderCommandResult(
            order=order,
            released_reservations=released,
            credit_reserved=credit_released,
            notification_intents=[],
        )

    async def apply_transition(
        self,
        order_id: uuid.UUID,
        target_state: OrderState,
        *,
        reason: Optional[str] = None,
        updated_by: Optional[str] = None,
        payment_method: Optional[str] = None,
    ) -> OrderCommandResult:
        """General locked-fresh transition used by pay/fulfill/return paths.

        Financial effects preserved from the former OrderService.transition:
        PAID (non-credit) posts the cash-settlement entries, PAID with
        method=credit deliberately posts none (credit exposure stays
        visible), RETURNED posts the reversal entries. CONFIRMED posts
        nothing (frozen decision — the former receivable/revenue posting
        was removed, and no switch exists to restore it).
        """
        if target_state in COMMAND_OWNED_TARGETS:
            raise InvalidStateTransitionError(
                from_state=target_state,
                to_state=target_state,
                reason=(
                    "Generic transition refuses command-owned targets; use "
                    "confirm_order/cancel_order/fulfill_order/return_order "
                    "or the canonical payment service"),
            )

        order = await self._load_locked(order_id)

        is_additional_partial_payment = (
            order.status.value == OrderState.PARTIALLY_PAID.value
            and target_state == OrderState.PARTIALLY_PAID
            and payment_method in {"cash", "transfer"}
        )
        if not is_valid_transition(
            OrderState(order.status.value), target_state
        ) and not is_additional_partial_payment:
            raise InvalidStateTransitionError(
                from_state=OrderState(order.status.value),
                to_state=target_state,
                reason="Transition not allowed by state machine",
            )

        self._locked_order = order
        self._check_invariants(OrderState(order.status.value), target_state)

        ledger_result = await self._post_transition_ledger(
            order, OrderState(order.status.value), target_state, payment_method
        )

        self._assign_status(order, target_state, updated_by)

        await self.db.flush()
        await self.db.refresh(order)

        intents: list[OrderNotificationIntent] = []
        if target_state == OrderState.CONFIRMED:
            intents.append(OrderNotificationIntent(
                event="order_confirmed",
                order_id=order.id,
                retailer_id=order.retailer_id,
            ))
        elif target_state == OrderState.FULFILLED:
            intents.append(OrderNotificationIntent(
                event="order_fulfilled",
                order_id=order.id,
                retailer_id=order.retailer_id,
            ))

        logger.info(
            f"Order state transition: {order.status.value if False else target_state.value}",
            extra={
                "order_id": str(order_id),
                "to_state": target_state.value,
                "reason": reason,
                "updated_by": str(updated_by) if updated_by else None,
            },
        )
        return OrderCommandResult(order=order, notification_intents=intents)

    async def fulfill_order(
        self,
        order_id: uuid.UUID,
        *,
        updated_by: Optional[str] = None,
    ) -> OrderCommandResult:
        """Fulfill a PAID order: prelock the inventory set before any
        inventory write, then consume reservations,
        deduct stock, journal movements, set FULFILLED."""
        from services.inventory_service import InventoryService

        order = await self._load_locked(order_id)
        self._locked_order = order
        self._validate_transition(order, OrderState.FULFILLED)
        self._check_invariants(OrderState(order.status.value), OrderState.FULFILLED)

        items = sorted(
            order.items,
            key=lambda i: str(i.sellable_unit_id or i.id),
        )
        missing = [i for i in items if i.sellable_unit_id is None]
        if missing:
            raise _conflict(
                "ORDER_ITEM_SELLABLE_ID_REQUIRED",
                f"Order item '{missing[0].id}' requires explicit legacy "
                "mapping before fulfillment",
            )
        stocks = await self._prelock_stocks(items)

        inventory = InventoryService()
        for item in items:
            await inventory.deduct_on_fulfillment(
                self.db,
                sellable_unit_id=item.sellable_unit_id,
                sku_code=item.sku_code,
                quantity=Decimal(str(item.quantity)),
                order_id=order.id,
                order_item_id=item.id,
                fulfilled_by=updated_by,
            )

        self._assign_status(order, OrderState.FULFILLED, updated_by)
        await self.db.flush()
        return OrderCommandResult(
            order=order,
            notification_intents=[OrderNotificationIntent(
                event="order_fulfilled",
                order_id=order.id,
                retailer_id=order.retailer_id)],
        )

    async def return_order(
        self,
        order_id: uuid.UUID,
        *,
        updated_by: Optional[str] = None,
    ) -> OrderCommandResult:
        """Return a FULFILLED order: ledger reversal first, prelock the
        inventory set before any inventory write, restock,
        journal movements, set RETURNED."""
        from services.inventory_service import InventoryService

        order = await self._load_locked(order_id)
        self._locked_order = order
        self._validate_transition(order, OrderState.RETURNED)
        self._check_invariants(OrderState(order.status.value), OrderState.RETURNED)

        items = sorted(
            order.items,
            key=lambda i: str(i.sellable_unit_id or i.id),
        )
        missing = [i for i in items if i.sellable_unit_id is None]
        if missing:
            raise _conflict(
                "ORDER_ITEM_SELLABLE_ID_REQUIRED",
                f"Order item '{missing[0].id}' requires explicit legacy "
                "mapping before return restock",
            )

        await self._post_transition_ledger(
            order, OrderState(order.status.value), OrderState.RETURNED, None)

        stocks = await self._prelock_stocks(items)

        inventory = InventoryService()
        for item in items:
            await inventory.restock_on_return(
                self.db,
                sellable_unit_id=item.sellable_unit_id,
                sku_code=item.sku_code,
                quantity=Decimal(str(item.quantity)),
                order_id=order.id,
                returned_by=updated_by,
            )

        self._assign_status(order, OrderState.RETURNED, updated_by)
        await self.db.flush()
        return OrderCommandResult(order=order)

    async def apply_payment_transition(
        self,
        order_id: uuid.UUID,
        target_state: OrderState,
        *,
        payment_method: Optional[str] = None,
        updated_by: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> OrderCommandResult:
        """EXPLICIT payment transition — the only writer for PAID /
        PARTIALLY_PAID.

        Public COMPATIBILITY entry: takes the order FOR UPDATE lock
        (locked-fresh) and delegates to the private locked-order
        implementation. CanonicalPaymentService's already-locked path
        calls that private implementation directly so a whole payment
        chain performs exactly ONE order FOR UPDATE.
        """
        order = await self._load_locked(order_id)
        return await self._apply_payment_transition_for_locked(
            order, target_state,
            payment_method=payment_method, updated_by=updated_by)

    async def _apply_payment_transition_for_locked(
        self,
        order: Order,
        target_state: OrderState,
        *,
        payment_method: Optional[str] = None,
        updated_by: Optional[str] = None,
    ) -> OrderCommandResult:
        """Private locked-order payment transition.

        PRECONDITION: the caller holds this order's FOR UPDATE lock in
        the same transaction (this public entry's own lock, or the
        canonical service's / declaration confirmation's). This method
        NEVER queries or locks the order row.
        """
        self._locked_order = order
        current = OrderState(order.status.value)

        is_additional_partial_payment = (
            current == OrderState.PARTIALLY_PAID
            and target_state == OrderState.PARTIALLY_PAID
            and payment_method in {"cash", "transfer"}
        )
        allowed = (
            (current == OrderState.CONFIRMED
             and target_state in (OrderState.PAID, OrderState.PARTIALLY_PAID))
            or (current == OrderState.PARTIALLY_PAID
                and target_state == OrderState.PAID)
            or is_additional_partial_payment
        )
        if not allowed:
            raise InvalidStateTransitionError(
                from_state=current,
                to_state=target_state,
                reason="Invalid payment transition",
            )

        ledger_result = await self._post_transition_ledger(
            order, current, target_state, payment_method)
        self._assign_status(order, target_state, updated_by)
        await self.db.flush()
        await self.db.refresh(order)
        return OrderCommandResult(order=order)

    async def _prelock_reservation_stocks(self, order: Order) -> dict:
        """Prelock the inventory set from the order's active reservations."""
        from services.inventory_service import InventoryService

        inventory = InventoryService()
        codes = (await self.db.execute(
            select(InventoryReservation.sku_id, InventoryReservation.sku_code)
            .where(InventoryReservation.order_id == order.id)
            .where(InventoryReservation.status == "reserved")
            .where(InventoryReservation.is_deleted.is_(False))
        )).all()
        return await inventory.lock_stocks(self.db, dict(codes))

    async def _prelock_stocks(self, items, *, require_active: bool = False) -> dict:
        """Prelock the complete inventory set from the order's items."""
        from services.inventory_service import InventoryService

        inventory = InventoryService()
        sku_codes = {}
        for item in items:
            sku_codes.setdefault(uuid.UUID(str(item.sellable_unit_id)), item.sku_code)
        return await inventory.lock_stocks(self.db, sku_codes, require_active=require_active)

    # ------------------------------------------------------------------
    # Internals — the single write point and shared discipline
    # ------------------------------------------------------------------

    async def _load_locked(self, order_id: uuid.UUID) -> Order:
        """Lock the order row and force-refresh the ORM state.

        populate_existing is REQUIRED: without it the identity map keeps
        stale attributes and the matrix check would validate pre-lock state
        (the D1 R3 defect).
        """
        result = await self.db.execute(
            select(Order)
            .where(Order.id == order_id)
            .where(Order.is_deleted == False)  # noqa: E712
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        order = result.scalar_one_or_none()
        if order is None:
            raise _conflict("ORDER_NOT_FOUND", f"Order {order_id} not found")
        return order

    def _validate_transition(self, order: Order, target: OrderState) -> None:
        current = OrderState(order.status.value)
        if is_terminal_state(current):
            raise OrderInvariantViolation(
                f"Cannot transition from terminal state {current.value}"
            )
        if not is_valid_transition(current, target):
            raise InvalidStateTransitionError(
                from_state=current,
                to_state=target,
                reason="Transition not allowed by state machine",
            )
        if target == OrderState.CONFIRMED and order.total_amount <= Decimal("0.00"):
            raise OrderInvariantViolation(
                "Cannot confirm order with zero or negative total amount"
            )

    def _validate_item_identities(self, order: Order) -> None:
        """Stable/legacy identity shapes must be intact before confirming."""
        for item in order.items:
            if item.identity_status == "legacy" and item.sellable_unit_id is not None:
                raise _conflict(
                    "ORDER_ITEM_IDENTITY_MISMATCH",
                    f"Order item '{item.id}' is legacy but carries a "
                    "sellable unit reference",
                )

    async def _reserve_inventory(
        self, order: Order, stocks: dict
    ) -> list[InventoryReservation]:
        """Create owned reservations from the ALREADY pre-locked stock rows
        (shared sorted-sku_id strategy — no inline locking here)."""
        from services.pack_inventory import find_groups, pack_stocks, require_pack_capacity

        pack = await pack_stocks(self.db, await find_groups(self.db, stocks), stocks)
        quantities: dict[uuid.UUID, Decimal] = {}
        for item in order.items:
            sku_id = item.sellable_unit_id
            quantities[sku_id] = quantities.get(sku_id, Decimal(0)) + Decimal(str(item.quantity))
        require_pack_capacity(pack, quantities, code="INSUFFICIENT_AVAILABLE_STOCK", status_code=409)

        reserved: list[InventoryReservation] = []
        for item in sorted(
            order.items,
            key=lambda i: str(i.sellable_unit_id),
        ):
            stock = stocks[item.sellable_unit_id]
            quantity = Decimal(str(item.quantity))
            available = stock.quantity_on_hand - stock.quantity_reserved
            view = pack.get(item.sellable_unit_id)
            can_split = view is not None and item.sellable_unit_id == view.group.bottle_sku_id
            if available < quantity and not can_split:
                raise _conflict(
                    "INSUFFICIENT_AVAILABLE_STOCK",
                    f"Insufficient available stock for '{item.sku_code}': "
                    f"requested {quantity}, available {available}",
                )
            pending_split = max(Decimal(0), quantity - available) if can_split else Decimal(0)
            reservation = InventoryReservation(
                order_id=order.id,
                order_item_id=item.id,
                sku_id=item.sellable_unit_id,
                sku_code=item.sku_code,
                quantity=quantity,
                pending_split=pending_split,
                status="reserved",
                reference_type="order",
                reference_id=order.id,
            )
            self.db.add(reservation)
            stock.quantity_reserved = stock.quantity_reserved + quantity - pending_split
            reserved.append(reservation)
        await self.db.flush()
        return reserved

    async def _release_reservations(
        self, order: Order, stocks: dict
    ) -> list[InventoryReservation]:
        """Release owned reservations, then reuse loose stock under the same locks."""
        from services.pack_inventory import reallocate_released_bottles

        result = await self.db.execute(
            select(InventoryReservation)
            .where(InventoryReservation.order_id == order.id)
            .where(InventoryReservation.status == "reserved")
            .where(InventoryReservation.is_deleted.is_(False))
            .order_by(InventoryReservation.sku_code.asc(), InventoryReservation.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        reservations = list(result.scalars().all())
        for reservation in reservations:
            stock = stocks[reservation.sku_id]
            backed = reservation.quantity - reservation.pending_split
            if stock.quantity_reserved < backed:
                raise _conflict(
                    "RESERVATION_AGGREGATE_MISMATCH",
                    f"Aggregate reserved stock for '{reservation.sku_code}' "
                    "is lower than owned reservation quantity",
                )
            stock.quantity_reserved = stock.quantity_reserved - backed
            reservation.status = "released"
        await self.db.flush()
        await reallocate_released_bottles(self.db, stocks, {
            row.sku_id for row in reservations if row.quantity > row.pending_split
        })
        return reservations

    async def _open_credit_hold(self, order: Order, updated_by: Optional[str], *, actor: uuid.UUID) -> Decimal:
        """R2: open the per-order credit hold and reserve the binding cache.

        Creates the single lifecycle row (active, amount=remaining=total)
        for the confirmed order and increments the binding cache with ONE
        atomic conditional update (rowcount 0 => no live binding => 409;
        the parent silently confirmed without a binding). No receivable,
        revenue, or payment ledger entries are written (frozen decision).
        """
        delta = Decimal(str(order.total_amount))
        if delta <= Decimal("0.00"):
            raise OrderInvariantViolation(
                "Cannot open a credit hold for a zero or negative total")

        existing = await self.db.execute(
            select(OrderCreditHold.order_id)
            .where(OrderCreditHold.order_id == order.id)
            .limit(1)
        )
        if existing.first() is not None:
            raise _conflict(
                CREDIT_HOLD_MISMATCH,
                f"Order {order.id} already carries a credit-hold lifecycle row",
            )

        self.db.add(OrderCreditHold(
            order_id=order.id,
            amount=delta,
            remaining_amount=delta,
            status="active",
            created_by=actor,
            updated_by=actor,
        ))
        await self.db.flush()

        result = await self.db.execute(
            text(
                """
                UPDATE public.wholesaler_retailer_bindings
                SET outstanding_balance = outstanding_balance + :delta,
                    updated_at = now()
                WHERE wholesaler_id = :wholesaler_id
                  AND retailer_id = :retailer_id
                  AND is_deleted IS FALSE
                  AND status = 'active'
                  AND outstanding_balance + :delta >= 0
                """
            ),
            {
                "delta": delta,
                "wholesaler_id": order.wholesaler_id,
                "retailer_id": order.retailer_id,
            },
        )
        if result.rowcount == 0:
            raise _conflict(
                BINDING_NOT_FOUND,
                "Order cannot be confirmed: the retailer binding is missing "
                "or inactive",
            )
        return delta

    async def _settle_cancel_hold(self, order: Order, updated_by: Optional[str]) -> Decimal:
        """R2 C2 gate: release the order's credit hold exactly once.

        DRAFT cancel requires ZERO lifecycle rows (any row is corruption).
        CONFIRMED cancel requires exactly one ACTIVE row whose remaining ==
        amount == order.total. The row flips to released/remaining=0 and the
        binding cache drops by the released amount in the same transaction.
        Every mismatch is a 409 with zero persisted writes (the caller's
        transaction rolls back).
        """
        holds = list((await self.db.execute(
            select(OrderCreditHold)
            .where(OrderCreditHold.order_id == order.id)
            .order_by(OrderCreditHold.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all())

        if order.status.value == "draft":
            if holds:
                raise _conflict(
                    CREDIT_HOLD_MISMATCH,
                    "DRAFT order carries a credit-hold lifecycle row: "
                    f"{[h.status for h in holds]}",
                )
            return Decimal("0.00")

        total = Decimal(str(order.total_amount))
        if len(holds) != 1 or holds[0].status != "active":
            raise _conflict(
                CREDIT_HOLD_MISMATCH,
                "CONFIRMED cancel requires exactly one active credit hold, "
                f"found "
                + str([(h.status, str(h.remaining_amount)) for h in holds]
                      or "none"),

            )
        hold = holds[0]
        if (Decimal(str(hold.amount)) != total
                or Decimal(str(hold.remaining_amount)) != total):
            raise _conflict(
                CREDIT_HOLD_MISMATCH,
                "Credit hold snapshot mismatch for cancel: "
                f"amount={hold.amount} remaining={hold.remaining_amount} "
                f"order.total={order.total_amount}",
            )

        hold.status = "released"
        hold.remaining_amount = Decimal("0.00")
        hold.updated_by = _uuid_or_none(updated_by)
        await self.db.flush()

        result = await self.db.execute(
            text(
                """
                UPDATE public.wholesaler_retailer_bindings
                SET outstanding_balance = outstanding_balance - :delta,
                    updated_at = now()
                WHERE wholesaler_id = :wholesaler_id
                  AND retailer_id = :retailer_id
                  AND is_deleted IS FALSE
                  AND outstanding_balance - :delta >= 0
                """
            ),
            {
                "delta": total,
                "wholesaler_id": order.wholesaler_id,
                "retailer_id": order.retailer_id,
            },
        )
        if result.rowcount == 0:
            raise _conflict(
                BINDING_NOT_FOUND,
                "Cannot release the credit hold: the retailer binding is "
                "missing, inactive, or the cache would underflow",
            )
        return total

    async def _post_transition_ledger(
        self,
        order: Order,
        from_state: OrderState,
        to_state: OrderState,
        payment_method: Optional[str],
    ) -> str:
        """Preserved financial effects for pay/return; NONE for CONFIRMED."""
        if to_state == OrderState.CONFIRMED:
            # Frozen decision: confirmation posts NO ledger entries. There
            # is intentionally no configuration switch to restore the
            # former receivable/revenue posting.
            return "none"

        # The canonical payment writer posts EACH receipt, keyed by payment
        # identity. A status transition cannot post the full order again.

        if to_state == OrderState.RETURNED:
            from services.ledger_service import LedgerService

            await LedgerService(self.db).post_order_return(
                order_id=order.id,
                amount=order.total_amount,
                description=(
                    f"Full return for order {order.id} - "
                    f"Refund: {order.total_amount}"
                ),
            )
            return "posted"

        return "none"

    def _check_invariants(self, from_state: OrderState, to_state: OrderState) -> None:
        if to_state == OrderState.CONFIRMED and self._locked_order is not None \
                and self._locked_order.total_amount <= Decimal("0.00"):
            raise OrderInvariantViolation(
                "Cannot confirm order with zero or negative total amount"
            )
        if to_state == OrderState.VOIDED and from_state in (
            OrderState.PAID,
            OrderState.PARTIALLY_PAID,
        ):
            raise OrderInvariantViolation(
                f"Cannot void order in {from_state.value} state."
            )
        if to_state == OrderState.FULFILLED and from_state != OrderState.PAID:
            raise OrderInvariantViolation(
                f"Cannot fulfill order in {from_state.value} state. "
                "Order must be PAID before fulfillment."
            )
        if to_state == OrderState.RETURNED and from_state != OrderState.FULFILLED:
            raise OrderInvariantViolation(
                f"Cannot return order in {from_state.value} state. "
                "Order must be FULFILLED before return."
            )

    def _assign_status(self, order: Order, target: OrderState, updated_by: Optional[str]) -> None:
        """THE single direct order-status assignment in production code."""
        from models.order import OrderStatus

        order.status = OrderStatus(target.value)
        if updated_by:
            try:
                order.updated_by = uuid.UUID(str(updated_by))
            except ValueError:
                pass
        # keep items loaded for the caller without a second query pattern change
        if not order.items:
            pass  # lazy selectin relationship; refreshed object already carries items
