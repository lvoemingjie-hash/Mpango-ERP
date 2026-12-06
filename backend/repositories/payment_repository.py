from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

import re

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

_TENANT_SCHEMA_RE = re.compile(r"^t_[0-9a-f]{32}$")


class TenantSchemaContextError(ValueError):
    """Named refusal raised BEFORE any payment query when the authenticated
    session is not bound to a valid tenant schema.  ``code`` is the existing
    401 wire code the API may map; every other exception keeps its own
    identity, so database faults are never turned into 401."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _require_tenant_schema(db: AsyncSession) -> str:
    """Read the tenant binding from the certified session itself and accept
    only tenant-format schemas (t_ + 32 lowercase hex).  R4R2 strict form:
    the RAW session value is used with no str() coercion — a missing binding
    stays TENANT_CONTEXT_MISSING; anything that is not a str, or that does
    not FULLY match the tenant format (no trimming, no fallback, trailing
    whitespace and other non-canonical values included), is
    INVALID_TENANT_SCHEMA.  Both refusals happen BEFORE a single payment
    query runs; a generic SQL identifier check is NOT a substitute for this."""
    schema = db.info.get("tenant_schema")
    if schema is None:
        raise TenantSchemaContextError(
            "TENANT_CONTEXT_MISSING",
            "Tenant schema unavailable for the payments list",
        )
    if not isinstance(schema, str) or _TENANT_SCHEMA_RE.fullmatch(schema) is None:
        raise TenantSchemaContextError(
            "INVALID_TENANT_SCHEMA",
            "Tenant schema is not a tenant-format identifier",
        )
    return schema


class PaymentRepository:
    async def get_by_idempotency_key(
        self,
        db: AsyncSession,
        *,
        idempotency_key: str,
    ) -> Mapping[str, Any] | None:
        result = await db.execute(
            text(
                """
                SELECT id, order_id, retailer_id, transaction_id, idempotency_key, amount, method, status, created_at, updated_at
                FROM payments
                WHERE idempotency_key = :idempotency_key AND is_deleted IS FALSE
                LIMIT 1
                """
            ),
            {"idempotency_key": idempotency_key},
        )
        row = result.mappings().first()
        return row

    async def get_by_idempotency_key_with_receipt(
        self,
        db: AsyncSession,
        *,
        idempotency_key: str,
    ) -> Mapping[str, Any] | None:
        result = await db.execute(
            text(
                """
                SELECT id, order_id, retailer_id, transaction_id, idempotency_key, amount, method, status, receipt_number, created_at, updated_at
                FROM payments
                WHERE idempotency_key = :idempotency_key AND is_deleted IS FALSE
                LIMIT 1
                """
            ),
            {"idempotency_key": idempotency_key},
        )
        return result.mappings().first()

    async def get_by_transaction_id(
        self,
        db: AsyncSession,
        *,
        transaction_id: str,
    ) -> Mapping[str, Any] | None:
        result = await db.execute(
            text(
                """
                SELECT id, order_id, retailer_id, transaction_id, idempotency_key, amount, method, status, created_at, updated_at
                FROM payments
                WHERE transaction_id = :transaction_id AND is_deleted IS FALSE
                LIMIT 1
                """
            ),
            {"transaction_id": transaction_id},
        )
        row = result.mappings().first()
        return row

    async def list_paginated(
        self,
        db: AsyncSession,
        *,
        page: int = 1,
        size: int = 20,
        order_id: str | None = None,
        method: str | None = None,
        status: str | None = None,
    ) -> tuple[list[Mapping[str, Any]], int]:
        # R4R1: the tenant binding is read from the authenticated session
        # itself (create_tenant_session stores it on db.info after validating
        # the token's tenant) and must be a tenant-format schema.  Missing or
        # non-tenant values are refused with a named context error before any
        # payment query; every relation — payments, orders, and the count —
        # stays schema-qualified in SQL text.  No public-schema fallback, and
        # the schema is never taken from request parameters.
        safe_schema = _require_tenant_schema(db).replace('"', '""')
        filters = ["p.is_deleted IS FALSE"]
        params: dict[str, Any] = {}
        if order_id:
            filters.append("p.order_id = :order_id")
            params["order_id"] = uuid.UUID(order_id)
        if method:
            filters.append("p.method = :method")
            params["method"] = method
        if status:
            filters.append("p.status = :pstatus")
            params["pstatus"] = status

        where = " AND ".join(filters)

        count_result = await db.execute(
            text(f'SELECT COUNT(*) FROM "{safe_schema}".payments p WHERE {where}'),
            params,
        )
        total = int(count_result.scalar() or 0)

        offset = (page - 1) * size
        params["limit"] = size
        params["offset"] = offset
        # The paying order's currency_snapshot (same validated tenant schema)
        # is the only currency authority.  LEFT JOIN on purpose: a missing
        # order or legacy NULL snapshot keeps the payment row and is surfaced
        # as unverified upstream — never drops the row, never guesses.
        result = await db.execute(
            text(
                f"SELECT p.id, p.order_id, p.retailer_id, p.transaction_id, "
                f"p.idempotency_key, p.amount, p.method, p.status, p.created_at, p.updated_at, "
                f"o.currency_snapshot "
                f'FROM "{safe_schema}".payments p '
                f'LEFT JOIN "{safe_schema}".orders o ON o.id = p.order_id '
                f"WHERE {where} "
                f"ORDER BY p.created_at DESC LIMIT :limit OFFSET :offset"
            ),
            params,
        )
        rows = [dict(r) for r in result.mappings().all()]
        completed_ids = [row["id"] for row in rows if row["status"] == "completed"]
        if completed_ids:
            # Resolve the page's receipt links from the actual confirmation FK.
            # A batch read preserves payment pagination; zero or multiple exact
            # matches mean no link. The receipt route still authorizes every GET.
            receipts = await db.execute(
                text(f"""
                    SELECT p.id, (array_agg(d.id))[1] AS declaration_id
                    FROM "{safe_schema}".payments p
                    JOIN "{safe_schema}".payment_declarations d
                      ON d.confirmation_payment_id = p.id
                     AND d.order_id = p.order_id AND d.retailer_id = p.retailer_id
                    JOIN "{safe_schema}".orders o
                      ON o.id = p.order_id AND o.retailer_id = p.retailer_id
                     AND o.wholesaler_id = d.wholesaler_id
                    WHERE p.id = ANY(:payment_ids)
                      AND d.wholesaler_id = :wholesaler_id
                      AND p.status = 'completed' AND d.status = 'confirmed'
                      AND p.is_deleted IS FALSE AND o.is_deleted IS FALSE
                      AND p.receipt_number ~ :receipt_pattern
                      AND EXISTS (
                          SELECT 1 FROM public.wholesaler_retailer_bindings b
                          WHERE b.wholesaler_id = d.wholesaler_id AND b.retailer_id = d.retailer_id
                            AND b.status = 'active' AND b.is_deleted IS FALSE
                      )
                    GROUP BY p.id HAVING COUNT(*) = 1
                """),
                {
                    "payment_ids": completed_ids,
                    "wholesaler_id": uuid.UUID(hex=safe_schema[2:]),
                    "receipt_pattern": r"^RCT-[0-9]{8}-[0-9]{6}$",
                },
            )
            receipt_by_payment = {pid: did for pid, did in receipts.all()}
            for row in rows:
                row["receipt_declaration_id"] = receipt_by_payment.get(row["id"])
        return rows, total

    async def get_by_id(
        self,
        db: AsyncSession,
        *,
        payment_id: uuid.UUID,
    ) -> Mapping[str, Any] | None:
        result = await db.execute(
            text(
                "SELECT id, order_id, retailer_id, transaction_id, "
                "idempotency_key, amount, method, status, created_at, updated_at "
                "FROM payments WHERE id = :pid AND is_deleted IS FALSE LIMIT 1"
            ),
            {"pid": payment_id},
        )
        return result.mappings().first()

    async def get_by_id_with_receipt(
        self,
        db: AsyncSession,
        *,
        payment_id: uuid.UUID,
    ) -> Mapping[str, Any] | None:
        """Like ``get_by_id`` but also selects ``receipt_number``.
        Safe to call ONLY when the column exists (post-037 schemas)."""
        result = await db.execute(
            text(
                "SELECT id, order_id, retailer_id, transaction_id, "
                "idempotency_key, amount, method, status, receipt_number, "
                "created_at, updated_at "
                "FROM payments WHERE id = :pid AND is_deleted IS FALSE LIMIT 1"
            ),
            {"pid": payment_id},
        )
        return result.mappings().first()

    async def count_order_payments(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
        method: str,
    ) -> int:
        """Return count of non-deleted payments for an order with the given method."""
        result = await db.execute(
            text(
                "SELECT COUNT(*) FROM payments "
                "WHERE order_id = :order_id AND is_deleted IS FALSE "
                "AND method = :method"
            ),
            {"order_id": order_id, "method": method},
        )
        return int(result.scalar() or 0)

    async def get_order_paid_total(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
    ) -> Decimal:
        """Return the sum of cash and transfer payments for an order.

        Credit payments are excluded because they represent receivable
        increases, not actual settlement.  Only cash and transfer count
        toward the paid-total used for order state calculations.
        """
        result = await db.execute(
            text(
                "SELECT COALESCE(SUM(amount), 0) "
                "FROM payments "
                "WHERE order_id = :order_id AND is_deleted IS FALSE "
                "AND method IN ('cash', 'transfer')"
            ),
            {"order_id": order_id},
        )
        return Decimal(str(result.scalar() or 0))

    async def get_order_method_total(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
        methods: tuple[str, ...],
    ) -> Decimal:
        """Return the sum of non-deleted payments for an order and methods."""
        if not methods:
            return Decimal("0")

        stmt = text(
            "SELECT COALESCE(SUM(amount), 0) "
            "FROM payments "
            "WHERE order_id = :order_id AND is_deleted IS FALSE "
            "AND method IN :methods"
        ).bindparams(
            bindparam("methods", expanding=True),
        )
        result = await db.execute(
            stmt,
            {"order_id": order_id, "methods": list(methods)},
        )
        return Decimal(str(result.scalar() or 0))

    async def get_order_credit_exposure(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
    ) -> Decimal:
        """RAW credit exposure: credit payments minus cash/transfer
        collections. R2-R1 C4: the value is NOT clamped — a negative result
        is corrupt (over-collected) history that callers must refuse with a
        named integrity error, never silently treat as zero."""
        credit_total = await self.get_order_method_total(
            db, order_id=order_id, methods=("credit",),
        )
        collection_total = await self.get_order_method_total(
            db, order_id=order_id, methods=("cash", "transfer"),
        )
        return credit_total - collection_total

    async def count_payments_with_status_outside(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
        statuses: tuple[str, ...],
    ) -> int:
        """Count non-deleted payment rows whose status is outside the given
        set. R2-R1: aggregation accepts only pending/completed; anything
        else is a named integrity refusal, not silent history."""
        stmt = text(
            "SELECT COUNT(*) FROM payments "
            "WHERE order_id = :order_id AND is_deleted IS FALSE "
            "AND status NOT IN :statuses"
        ).bindparams(
            bindparam("statuses", expanding=True),
        )
        result = await db.execute(stmt, {"order_id": order_id, "statuses": list(statuses)})
        return int(result.scalar() or 0)

    async def update_cash_transfer_to_completed(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
    ) -> int:
        """S5-D4B: Idempotently settle cash/transfer payments for a PAID order.

        Advances `payments.status` from 'pending' to 'completed' for all rows
        matching the order that are method IN ('cash', 'transfer') AND currently
        'pending'. This closes the lifecycle gap where a fully-paid order left
        its cash/transfer payments stuck at 'pending'.

        Contract:
          - Scoped to the single order_id (no cross-order side effects).
          - Only cash/transfer rows touched; credit rows are left unchanged.
          - Only 'pending' rows touched; already-'completed' rows are no-ops
            (idempotent: safe to call repeatedly).
          - Returns the number of rows actually updated.

        Args:
            db: AsyncSession (tenant schema).
            order_id: Order whose cash/transfer payments should be settled.

        Returns:
            Count of payment rows updated (0 if none were pending).
        """
        result = await db.execute(
            text(
                "UPDATE payments "
                "SET status = 'completed', updated_at = now() "
                "WHERE order_id = :order_id "
                "  AND is_deleted IS FALSE "
                "  AND method IN ('cash', 'transfer') "
                "  AND status = 'pending'"
            ),
            {"order_id": order_id},
        )
        return int(result.rowcount or 0)

    async def create(
        self,
        db: AsyncSession,
        *,
        order_id: uuid.UUID,
        retailer_id: uuid.UUID,
        transaction_id: str | None,
        idempotency_key: str | None,
        amount: Decimal,
        method: str,
        status: str,
        created_by: uuid.UUID | None,
        receipt_number: str | None = None,
    ) -> Mapping[str, Any]:
        now = datetime.now(timezone.utc)
        cols = [
            "order_id", "retailer_id", "transaction_id",
            "idempotency_key", "amount", "method", "status",
        ]
        vals = [
            ":order_id", ":retailer_id", ":transaction_id",
            ":idempotency_key", ":amount", ":method", ":status",
        ]
        returning = (
            "id, order_id, retailer_id, transaction_id, idempotency_key, "
            "amount, method, status, created_at, updated_at"
        )
        params: dict[str, Any] = {
            "order_id": order_id,
            "retailer_id": retailer_id,
            "transaction_id": transaction_id,
            "idempotency_key": idempotency_key,
            "amount": amount,
            "method": method,
            "status": status,
            "created_at": now,
            "updated_at": now,
            "created_by": created_by,
            "updated_by": created_by,
        }
        if receipt_number is not None:
            cols.append("receipt_number")
            vals.append(":receipt_number")
            returning = (
                "id, order_id, retailer_id, transaction_id, idempotency_key, "
                "amount, method, status, receipt_number, created_at, updated_at"
            )
            params["receipt_number"] = receipt_number

        cols.extend(["created_at", "updated_at", "is_deleted", "created_by", "updated_by"])
        vals.extend([":created_at", ":updated_at", "FALSE", ":created_by", ":updated_by"])

        result = await db.execute(
            text(
                f"INSERT INTO payments ({', '.join(cols)}) "
                f"VALUES ({', '.join(vals)}) "
                f"RETURNING {returning}"
            ),
            params,
        )
        return result.mappings().one()

    async def allocate_receipt_number(self, db: AsyncSession) -> str:
        """Atomically allocate the next tenant-local receipt number.

        Uses the ``receipt_sequences`` allocator table within the caller's
        transaction. The increment is rolled back together with the payment if
        the surrounding transaction fails, so a failed confirmation never leaks
        a receipt gap.

        Format: ``RCT-YYYYMMDD-NNNNNN`` where the date is the aware UTC business
        date at allocation time.
        """
        from datetime import datetime, timezone

        business_date = datetime.now(timezone.utc).strftime("%Y%m%d")
        result = await db.execute(
            text(
                """
                INSERT INTO receipt_sequences (business_date, next_seq)
                VALUES (:business_date, 1)
                ON CONFLICT (business_date) DO UPDATE
                SET next_seq = receipt_sequences.next_seq + 1
                RETURNING next_seq
                """
            ),
            {"business_date": business_date},
        )
        seq = int(result.scalar() or 1)
        return f"RCT-{business_date}-{seq:06d}"
