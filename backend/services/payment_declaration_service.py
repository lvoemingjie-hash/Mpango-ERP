"""Payment declaration runtime service (DC-12R1-S3-S2B-I2B).

Encapsulates the three declaration lifecycle operations:

* ``submit_declaration`` — retailer submission, ZERO financial effect.
* ``confirm_declaration`` — cashier confirmation, delegates the entire financial
  write path to ``CanonicalPaymentService.confirm_payment`` with
  its own full prechecks (force_completed=True, allocate_receipt=True). This
  service performs NO financial-rule replication.
* ``reject_declaration`` — cashier rejection, terminal, zero financial effect.

Confirmation reuses the canonical payment service's full default precheck path
(payment idempotency, order lock, balance/state/duplicate-transfer checks). The
canonical idempotency key is derived deterministically as
``decl-confirm-{declaration_id.hex}`` and is in a reserved namespace isolated
from user-submitted direct-payment keys.

All financial mutation occurs inside the single caller-owned transaction; this
service never commits or rolls back. Confirmation replay returns the existing
declaration + payment + receipt with zero new writes.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Mapping

from fastapi import HTTPException, status

from core.domain.order_state import OrderState
from models.order import Order as OrderModel
from repositories.payment_declaration_repository import PaymentDeclarationRepository
from repositories.payment_repository import PaymentRepository
from services.canonical_payment_service import (
    CanonicalPaymentMutationHttpError,
    CanonicalPaymentResult,
    CanonicalPaymentService,
    _is_valid_receipt_number,
)
from services.pricing_quote_service import CURRENCY_SCALE, money
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession


DECLARATION_CONFIRMATION_KEY_PREFIX = "decl-confirm-"
ALLOWED_DECLARATION_METHODS = {"cash", "transfer"}
MAX_TRANSFER_REFERENCE_LENGTH = 128


def _declaration_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _is_invalid_amount(amount: Decimal) -> bool:
    """True when the amount must be rejected. Short-circuits so NaN's
    InvalidOperation on ``<= 0`` can never escape."""
    return amount.is_nan() or amount.is_infinite() or amount <= 0


class PaymentDeclarationService:
    def __init__(self) -> None:
        self._repo = PaymentDeclarationRepository()
        self._payment_repo = PaymentRepository()
        self._canonical = CanonicalPaymentService()

    # ------------------------------------------------------------------
    # Submission (zero financial effect)
    # ------------------------------------------------------------------
    async def submit_declaration(
        self,
        *,
        db: AsyncSession,
        order_id: str,
        retailer_id: uuid.UUID,
        wholesaler_id: uuid.UUID,
        submitted_by: uuid.UUID,
        declared_amount: Decimal,
        method: str,
        transfer_reference: str | None,
        idempotency_key: str,
    ) -> tuple[Mapping[str, Any], bool]:
        """Return ``(record, replayed)``. ``replayed`` is True when an existing
        declaration with the same (retailer, key, payload) was returned unchanged."""
        # Explicit amount guard BEFORE any SQL. NaN/Infinity/zero/negative
        # rejected with a controlled 400.
        if declared_amount is None or _is_invalid_amount(declared_amount):
            raise _declaration_error(
                status.HTTP_400_BAD_REQUEST,
                "INVALID_DECLARED_AMOUNT",
                "Declared amount must be a positive finite number",
            )

        if method not in ALLOWED_DECLARATION_METHODS:
            raise _declaration_error(
                status.HTTP_400_BAD_REQUEST,
                "DECLARATION_METHOD_INVALID",
                "Declaration method must be one of: cash, transfer",
            )

        # transfer_reference: trim, validate 1-128 for transfer, NULL for cash.
        normalized_ref: str | None = None
        if transfer_reference is not None:
            normalized_ref = transfer_reference.strip()
        if method == "transfer":
            if not normalized_ref:
                raise _declaration_error(
                    status.HTTP_400_BAD_REQUEST,
                    "DECLARATION_TRANSFER_REFERENCE_REQUIRED",
                    "Transfer reference is required for transfer declarations",
                )
            if len(normalized_ref) > MAX_TRANSFER_REFERENCE_LENGTH:
                raise _declaration_error(
                    status.HTTP_400_BAD_REQUEST,
                    "DECLARATION_TRANSFER_REFERENCE_TOO_LONG",
                    "Transfer reference must not exceed 128 characters",
                )
        else:
            # cash: reference must be NULL
            normalized_ref = None

        # Verify the order exists and belongs to this (retailer, wholesaler)
        # binding before anything is written. Malformed/unknown order_id -> 404.
        order = await self._get_order_for_declaration(
            db, order_id=order_id, retailer_id=retailer_id, wholesaler_id=wholesaler_id
        )
        if order is None:
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "ORDER_NOT_FOUND",
                f"Order with ID '{order_id}' not found for this relationship",
            )

        # Cancellation or replacement may have held the order while the
        # request waited. Recheck the relationship before returning even a
        # historical receipt. This is a plain read, not a second row lock.
        await self._verify_binding_exists(
            db, wholesaler_id=wholesaler_id, retailer_id=retailer_id
        )

        # Validate the original Decimal before either replay acceptance or the
        # first NUMERIC(12,2) INSERT can discard its currency precision.
        currency = getattr(order, "currency_snapshot", None)
        if currency in CURRENCY_SCALE:
            try:
                money(declared_amount, currency)
            except HTTPException as exc:
                precision = isinstance(exc.detail, dict) and exc.detail.get("code") == "MONEY_PRECISION"
                raise _declaration_error(
                    status.HTTP_400_BAD_REQUEST,
                    "DECLARATION_AMOUNT_PRECISION" if precision else "INVALID_DECLARED_AMOUNT",
                    "Declared amount exceeds the saved currency precision" if precision
                    else "Declared amount is outside the supported monetary range",
                ) from None

        # Idempotency: same (retailer, key) + same payload -> return existing.
        existing = await self._repo.get_by_retailer_idempotency(
            db, retailer_id=retailer_id, idempotency_key=idempotency_key
        )
        if existing is not None:
            if (
                str(existing.get("retailer_id")) == str(retailer_id)
                and str(existing.get("wholesaler_id")) == str(wholesaler_id)
                and existing.get("idempotency_key") == idempotency_key
                and self._same_declaration_request(
                    existing,
                    order_id=str(order.id),
                    declared_amount=declared_amount,
                    method=method,
                    transfer_reference=normalized_ref,
                )
            ):
                return existing, True
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_IDEMPOTENCY_KEY_CONFLICT",
                "Declaration idempotency key was already used with a different request",
            )

        # Only an exact committed replay above survives cancellation.
        if order.status == OrderState.CANCELLED:
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_ORDER_CANCELLED",
                "This order was cancelled. If you already paid, contact your supplier.",
            )

        # A legacy record may be replayed read-only without inventing its
        # currency. Unknown currency never authorizes a new declaration.
        if currency not in CURRENCY_SCALE:
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_CURRENCY_UNVERIFIED",
                "New declarations require a supported saved order currency",
            )

        record = await self._repo.create(
            db,
            order_id=order.id,
            retailer_id=retailer_id,
            wholesaler_id=wholesaler_id,
            declared_amount=declared_amount,
            method=method,
            transfer_reference=normalized_ref,
            idempotency_key=idempotency_key,
            submitted_by=submitted_by,
        )
        return record, False

    # ------------------------------------------------------------------
    # Confirmation (delegates financial write to the canonical service)
    # ------------------------------------------------------------------
    async def confirm_declaration(
        self,
        *,
        db: AsyncSession,
        declaration_id: uuid.UUID,
        wholesaler_id: uuid.UUID,
        confirmed_by: uuid.UUID,
    ) -> tuple[Mapping[str, Any], CanonicalPaymentResult]:
        # R2 C6 lock order: the ORDER row is the FIRST lock of this
        # transaction. Locate the declaration read-only, lock the order
        # fresh, and only then take the declaration row lock — the reverse
        # edge (declaration/binding held while waiting on the order) is
        # gone. A wrong wholesaler keeps getting a neutral 404.
        located = await self._repo.get_by_wholesaler_dual_key(
            db, declaration_id=declaration_id, wholesaler_id=wholesaler_id
        )
        if located is None:
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

        order = await self._get_order_by_id_for_update(
            db, uuid.UUID(str(located["order_id"]))
        )
        if (
            order is None
            or getattr(order, "wholesaler_id", None) != wholesaler_id
        ):
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

        declaration = await self._repo.get_for_update_by_wholesaler(
            db, declaration_id=declaration_id, wholesaler_id=wholesaler_id
        )
        if declaration is None:
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

        decl_status = declaration["status"]
        if decl_status == "confirmed":
            existing_result = await self._resolve_confirmed_replay(
                db, declaration, order=order)
            return declaration, existing_result
        if decl_status == "rejected":
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_NOT_PENDING",
                "Cannot confirm a declaration that has already been rejected",
            )

        # The binding must exist and be active; it is checked WITHOUT taking
        # a row lock — the binding row is locked LAST by the canonical
        # service's atomic conditional update.
        await self._verify_binding_exists(
            db,
            wholesaler_id=wholesaler_id,
            retailer_id=order.retailer_id,
        )

        # R2-R1 C6 re-verification: the SINGLE attribution seam. The
        # declaration POINTER and its retailer are re-checked against the
        # already-locked order AFTER the declaration row lock — a swapped
        # or corrupt pointer can never be confirmed from stale memory of
        # the read-only locate.
        self._verify_locked_attribution(declaration, order)

        # pending -> proceed. The canonical service's PRIVATE locked-order
        # implementation is entered directly: this transaction already holds
        # the order FOR UPDATE lock, so the canonical service MUST NOT
        # query or lock the order a second time. The private implementation
        # is not a public entry point — there is no bypass parameter and no
        # public locked-order keyword on ``confirm_payment``.
        canonical_key = f"{DECLARATION_CONFIRMATION_KEY_PREFIX}{declaration_id.hex}"
        transaction_id = declaration["transfer_reference"] or None

        result = await self._canonical._confirm_payment_for_locked_order(
            db=db,
            order=order,
            amount=declaration["declared_amount"],
            method=declaration["method"],
            transaction_id=transaction_id,
            idempotency_key=canonical_key,
            created_by=str(confirmed_by),
            force_completed=True,
            allocate_receipt=True,
        )

        payment_id = uuid.UUID(str(result.payment_record["id"]))
        await self._repo.mark_confirmed(
            db,
            declaration_id=declaration_id,
            wholesaler_id=wholesaler_id,
            confirmed_by=confirmed_by,
            confirmation_payment_id=payment_id,
        )
        declaration = await self._repo.get_by_wholesaler_dual_key(
            db, declaration_id=declaration_id, wholesaler_id=wholesaler_id
        )
        return declaration, result

    # ------------------------------------------------------------------
    # Rejection (terminal, zero financial effect)
    # ------------------------------------------------------------------
    async def reject_declaration(
        self,
        *,
        db: AsyncSession,
        declaration_id: uuid.UUID,
        wholesaler_id: uuid.UUID,
        rejected_by: uuid.UUID,
        reason: str,
    ) -> Mapping[str, Any]:
        declaration = await self._repo.get_for_update_by_wholesaler(
            db, declaration_id=declaration_id, wholesaler_id=wholesaler_id
        )
        if declaration is None:
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

        decl_status = declaration["status"]
        if decl_status != "pending":
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_NOT_PENDING",
                "Cannot reject a declaration that is no longer pending",
            )

        await self._repo.mark_rejected(
            db,
            declaration_id=declaration_id,
            wholesaler_id=wholesaler_id,
            rejected_by=rejected_by,
            reason=reason,
        )
        declaration = await self._repo.get_by_wholesaler_dual_key(
            db, declaration_id=declaration_id, wholesaler_id=wholesaler_id
        )
        return declaration

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _resolve_confirmed_replay(
        self,
        db: AsyncSession,
        declaration: Mapping[str, Any],
        *,
        order: OrderModel,
    ) -> CanonicalPaymentResult:
        """Build a CanonicalPaymentResult for an already-confirmed declaration.

        Zero new writes. R2-R1 SR1: the replay binds EVERY element of the
        confirmation — the linked payment's order, retailer, canonical
        decl-confirm idempotency key, amount, method and transaction
        reference, its receipt, and the declaration's own payment link —
        against the LOCKED declaration row and the LOCKED order row. Any
        mismatch is the named 409 with zero writes. The order row is the
        one this transaction already locked: no second order query and no
        second order lock.
        """
        def _refuse(message: str) -> None:
            raise _declaration_error(
                status.HTTP_409_CONFLICT,
                "DECLARATION_CONFIRMATION_KEY_CONFLICT",
                message,
            )

        payment_id_raw = declaration.get("confirmation_payment_id")
        if payment_id_raw is None:
            _refuse("Confirmed declaration is missing its canonical payment link")
        payment_id = uuid.UUID(str(payment_id_raw))
        payment = await self._payment_repo.get_by_id_with_receipt(
            db, payment_id=payment_id)
        if payment is None:
            _refuse("Confirmed declaration links to a missing payment")

        # The declaration POINTER must name the order this transaction
        # locked, and the missing/deleted order case is already impossible
        # (the locked row exists and is live).
        if str(declaration["order_id"]) != str(order.id):
            _refuse("Confirmed declaration pointer does not match its order")
        if getattr(order, "wholesaler_id", None) != uuid.UUID(
                str(declaration["wholesaler_id"])):
            _refuse("Order ownership does not match confirmed declaration")
        if str(getattr(order, "retailer_id", "")) != str(declaration["retailer_id"]):
            _refuse("Order retailer does not match confirmed declaration")

        # 1. payment.order_id  2. payment.retailer_id
        if str(payment["order_id"]) != str(declaration["order_id"]):
            _refuse("Confirmed declaration links to a payment on another order")
        if str(payment.get("retailer_id")) != str(declaration["retailer_id"]):
            _refuse("Confirmed declaration links to a payment for another retailer")

        # 3. the canonical declaration-confirmation idempotency key
        canonical_key = (
            f"{DECLARATION_CONFIRMATION_KEY_PREFIX}"
            f"{uuid.UUID(str(declaration['id'])).hex}")
        if str(payment.get("idempotency_key")) != canonical_key:
            _refuse(
                "Confirmed declaration's payment does not carry this "
                "declaration's canonical idempotency key")

        # 4./5./6. amount, method and transaction reference
        if Decimal(str(payment.get("amount"))) != Decimal(
                str(declaration["declared_amount"])):
            _refuse("Confirmed declaration amount does not match its payment")
        if str(payment.get("method")) != str(declaration["method"]):
            _refuse("Confirmed declaration method does not match its payment")
        if (payment.get("transaction_id") or None) != (
                declaration["transfer_reference"] or None):
            _refuse(
                "Confirmed declaration transfer reference does not match "
                "its payment")

        # 7. the receipt
        receipt = payment.get("receipt_number")
        if not _is_valid_receipt_number(receipt):
            _refuse(
                "Confirmed declaration links to a payment without a valid "
                "receipt")

        order_state = getattr(order.status, "value", "")
        return CanonicalPaymentResult(
            order=order,
            payment_record=payment,
            replayed=True,
            order_state=str(order_state),
        )

    async def _get_order_by_id_for_update(
        self, db: AsyncSession, order_id: uuid.UUID
    ) -> OrderModel | None:
        """Locked-fresh order read: the FIRST lock of the confirmation
        transaction (populate_existing keeps ORM state current)."""
        result = await db.execute(
            select(OrderModel)
            .where(OrderModel.id == order_id)
            .where(OrderModel.is_deleted == False)  # noqa: E712
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _verify_locked_attribution(
        declaration: Mapping[str, Any], order: OrderModel,
    ) -> None:
        """Neutral 404 on any pointer/attribution mismatch between the
        LOCKED declaration row and the LOCKED order row."""
        if str(declaration["order_id"]) != str(order.id):
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )
        if str(declaration["retailer_id"]) != str(order.retailer_id):
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND,
                "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

    async def _verify_binding_exists(
        self,
        db: AsyncSession,
        *,
        wholesaler_id: uuid.UUID,
        retailer_id: uuid.UUID,
    ) -> None:
        """Plain (lock-free) binding existence/activeness check. Neutral 404
        on mismatch. The authoritative binding row lock happens LAST inside
        the canonical service's atomic conditional update."""
        result = await db.execute(
            text(
                "SELECT status FROM public.wholesaler_retailer_bindings "
                "WHERE wholesaler_id = :wid AND retailer_id = :rid "
                "AND is_deleted IS FALSE LIMIT 1"
            ),
            {"wid": str(wholesaler_id), "rid": str(retailer_id)},
        )
        binding = result.fetchone()
        if binding is None or binding.status != "active":
            raise _declaration_error(
                status.HTTP_404_NOT_FOUND, "DECLARATION_NOT_FOUND",
                "Declaration not found",
            )

    async def _get_order_for_declaration(
        self,
        db: AsyncSession,
        *,
        order_id: str,
        retailer_id: uuid.UUID,
        wholesaler_id: uuid.UUID,
    ) -> OrderModel | None:
        try:
            order_uuid = uuid.UUID(order_id)
        except (TypeError, ValueError):
            return None
        result = await db.execute(
            select(OrderModel)
            .where(OrderModel.id == order_uuid)
            .where(OrderModel.is_deleted == False)  # noqa: E712
            .where(OrderModel.retailer_id == retailer_id)
            .where(OrderModel.wholesaler_id == wholesaler_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _same_declaration_request(
        existing: Mapping[str, Any],
        *,
        order_id: str,
        declared_amount: Decimal,
        method: str,
        transfer_reference: str | None,
    ) -> bool:
        return (
            str(existing["order_id"]) == str(order_id)
            and Decimal(str(existing["declared_amount"])) == declared_amount
            and str(existing["method"]) == method
            and (existing.get("transfer_reference") or None) == (transfer_reference or None)
        )
