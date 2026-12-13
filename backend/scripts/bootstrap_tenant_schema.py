#!/usr/bin/env python3
"""
Bootstrap a tenant schema with all required tables (idempotent).

This script creates the tenant schema and all business tables using raw DDL.
It is called by docker-entrypoint.sh before Uvicorn starts to ensure the
default tenant schema (used by MockAuthStrategy in MPANGO_ENV=test) is ready.

Alembic migrations cannot be used for this purpose because the project uses
a single shared alembic_version table in public schema - running
`alembic -x tenant_schema=t_dev upgrade head` is a no-op when public
migrations are already at HEAD.

Usage:
    python scripts/bootstrap_tenant_schema.py t_dev
    python scripts/bootstrap_tenant_schema.py t_dev --database-url postgresql://...
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path


RETAILER_PRICES = "retailer_prices"
UQ_RETAILER_PRICES = "uq_retailer_prices_retailer_sku"
CK_RETAILER_PRICES = "ck_retailer_prices_positive_price"
IX_RETAILER_PRICES_RETAILER = "ix_retailer_prices_retailer_id"
IX_RETAILER_PRICES_SKU = "ix_retailer_prices_sku_id"
MV_SALES_DAILY = "mv_sales_daily"
IX_MV_SALES_DAILY = "idx_mv_sales_daily_u1"
REPORTING_ROLE = "reporting_role"
CK_PAYMENTS_METHOD = "ck_payments_method_canonical"
PUBLIC_BINDINGS = "wholesaler_retailer_bindings"
CK_BINDINGS_OUTSTANDING_NON_NEGATIVE = (
    "ck_wrb_outstanding_balance_non_negative"
)
CANONICAL_PAYMENT_METHODS = ("cash", "transfer", "credit")
CANONICAL_ORDER_STATUSES = (
    "draft",
    "confirmed",
    "partially_paid",
    "paid",
    "fulfilled",
    "cancelled",
    "voided",
    "returned",
)

# ---------------------------------------------------------------------------
# MPANGO-TENANT-BOOTSTRAP-DB-AUTHORITY-R1
#
# Frozen architectural decision: the migration authority owns the public
# schema and the shared security function public.prevent_ledger_modification().
# The runtime role must never own or replace it.  Tenant bootstrap may create
# tenant-owned objects (tables, triggers) and may only REFERENCE the existing
# migration-owned function.
#
# MPANGO_MIGRATION_AUTHORITY_ROLE (optional) declares the role EXPECTED to
# own the shared function.  The authoritative owner is always DERIVED from
# the live catalog - the owner of the current database (pg_database.datdba;
# on PG15+ that role also owns schema public) - never from the connected
# role.  When the env is declared it is a consistency assertion only: it must
# EQUAL the derived database owner or bootstrap refuses.  A single-role
# topology (connected role == authority) is always refused: there is
# deliberately NO connected-role fallback.
# ---------------------------------------------------------------------------
LEDGER_GUARD_SCHEMA = "public"
LEDGER_GUARD_FUNCTION = "prevent_ledger_modification"
LEDGER_GUARD_SIGNATURE = f"{LEDGER_GUARD_SCHEMA}.{LEDGER_GUARD_FUNCTION}()"
MIGRATION_AUTHORITY_ROLE_ENV = "MPANGO_MIGRATION_AUTHORITY_ROLE"


class LedgerGuardAuthorityError(RuntimeError):
    """Fail-closed refusal to bootstrap without an authoritative ledger guard.

    Raised before any tenant DDL is executed when the shared
    public.prevent_ledger_modification() function is missing, has an
    incompatible signature or owner, or is not executable by the connected
    (runtime) role.  No tenant schema is created and no tenant is activated.
    """


class PublicContractError(RuntimeError):
    """Fail-closed refusal on drifted migration-owned public contracts.

    Raised before any tenant DDL is executed when a public object that
    migrations own (e.g. the canonical wholesaler_retailer_bindings
    outstanding-balance constraint) is missing, legacy-named, duplicated or
    incompatible.  Bootstrap performs ZERO public DDL — the runtime role
    deliberately holds no CREATE on schema public — so the named refusal
    hands the repair to migrations/operator instead.
"""


async def _assert_ledger_guard_function_authority(db) -> None:
    """Fail closed unless the migration-owned ledger guard is exactly intact.

    Runs as the FIRST statement of every bootstrap, before CREATE SCHEMA, so a
    refusal leaves zero partial tenant objects and no tenant can be activated.

    Verified against the live catalog (never against assumptions):
    1. Existence: public.prevent_ledger_modification() resolves to one
       pg_proc entry.
    2. Exact signature: zero identity arguments, RETURNS trigger, LANGUAGE
       plpgsql, in the public schema.
    3. Ownership: the migration authority is DERIVED from the live catalog as
       the owner of the current database (pg_database.datdba; on PG15+ that
       role also owns schema public).  The function owner must equal that
       authority exactly.  There is deliberately NO fallback to the connected
       role: a runtime role that owns the function, or a single-role
       deployment where runtime == authority, is refused.
    4. Separation: the connected (runtime) role must differ from the
       authority, must not be a superuser, and must not hold membership
       (direct or indirect, usable or not) in the authority role — no SET
       ROLE escalation path may exist.
    5. Privilege: the connected role holds EXECUTE on the function, so the
       tenant trigger can fire at runtime, and holds NO CREATE on schema
       public (R1-R2: a runtime that could create objects in public could
       substitute the shared guard).

    MPANGO_MIGRATION_AUTHORITY_ROLE, when declared, is treated as a
    consistency assertion only: it must EQUAL the derived database owner or
    bootstrap refuses (mis-wired deployment).
    """
    from sqlalchemy import text

    row = (await db.execute(
        text(
            "SELECT to_regprocedure(:signature) IS NOT NULL AS function_exists, "
            "format_type(p.prorettype, NULL) AS return_type, "
            "pg_get_function_identity_arguments(p.oid) AS identity_arguments, "
            "l.lanname AS language_name, "
            "n.nspname AS function_schema, "
            "pg_get_userbyid(p.proowner) AS owner_name, "
            "current_user AS connected_role, "
            "(SELECT pg_get_userbyid(datdba) FROM pg_database "
            " WHERE datname = current_database()) AS database_owner, "
            "(SELECT rolsuper FROM pg_roles "
            " WHERE rolname = current_user) AS connected_is_superuser, "
            "COALESCE(pg_has_role("
            "    current_user, pg_get_userbyid(p.proowner), 'MEMBER'), "
            "    false) AS connected_member_of_owner, "
            "COALESCE(pg_has_role("
            "    current_user, pg_get_userbyid(p.proowner), 'USAGE'), "
            "    false) AS connected_usage_of_owner, "
            "COALESCE(has_schema_privilege("
            "    current_user, 'public', 'CREATE'), false) "
            "    AS can_create_in_public, "
            "has_function_privilege("
            "    current_user, probe.func_oid, 'EXECUTE') AS can_execute "
            "FROM (SELECT to_regprocedure(:signature) AS func_oid) probe "
            "LEFT JOIN pg_proc p ON p.oid = probe.func_oid "
            "LEFT JOIN pg_namespace n ON n.oid = p.pronamespace "
            "LEFT JOIN pg_language l ON l.oid = p.prolang"
        ),
        {"signature": LEDGER_GUARD_SIGNATURE},
    )).mappings().first()

    if row is None or not row["function_exists"]:
        raise LedgerGuardAuthorityError(
            "Bootstrap precondition failed: shared ledger guard function "
            f"{LEDGER_GUARD_SIGNATURE} does not exist. It is owned by the "
            "migration authority and must be created by migrations "
            "(010_s5_5_ledger_hardening), never by tenant bootstrap. "
            "Refusing to create a partial tenant."
        )

    violations: list[str] = []
    if _catalog_code(row["function_schema"]) != LEDGER_GUARD_SCHEMA:
        violations.append(
            f"function schema is {_catalog_code(row['function_schema'])!r}, "
            f"expected {LEDGER_GUARD_SCHEMA!r}"
        )
    if _catalog_code(row["identity_arguments"]).strip() != "":
        violations.append(
            "identity arguments are "
            f"{_catalog_code(row['identity_arguments'])!r}, expected none"
        )
    if _normalize_type(_catalog_code(row["return_type"]) or "") != "trigger":
        violations.append(
            f"return type is {_catalog_code(row['return_type'])!r}, "
            "expected 'trigger'"
        )
    if _catalog_code(row["language_name"]) != "plpgsql":
        violations.append(
            f"language is {_catalog_code(row['language_name'])!r}, "
            "expected 'plpgsql'"
        )

    authority = _catalog_code(row["database_owner"])
    owner_name = _catalog_code(row["owner_name"])
    connected_role = _catalog_code(row["connected_role"])
    if not authority:
        violations.append(
            "cannot derive the migration authority: the current database has "
            "no owner in pg_database"
        )
    else:
        if owner_name != authority:
            violations.append(
                f"owner is {owner_name!r}, expected migration authority "
                f"{authority!r} (the database owner)"
            )
        if connected_role == authority:
            violations.append(
                f"connected role {connected_role!r} IS the migration "
                f"authority {authority!r} (single-role topology). The "
                "runtime role must be a different, non-privileged role; "
                "refusing to bootstrap in place of the authority."
            )
    declared_authority = os.environ.get(MIGRATION_AUTHORITY_ROLE_ENV, "").strip()
    if declared_authority and declared_authority != authority:
        violations.append(
            f"declared {MIGRATION_AUTHORITY_ROLE_ENV}={declared_authority!r} "
            f"does not match the derived database owner {authority!r}"
        )
    if row["connected_is_superuser"]:
        violations.append(
            f"connected role {connected_role!r} is a superuser; the runtime "
            "role must be non-superuser"
        )
    if (
        owner_name != connected_role
        and (row["connected_member_of_owner"] or row["connected_usage_of_owner"])
    ):
        violations.append(
            f"connected role {connected_role!r} is a member of the function "
            f"owner {owner_name!r}; a SET ROLE escalation path must not exist"
        )

    if not row["can_execute"]:
        violations.append(
            f"connected role {connected_role!r} lacks EXECUTE on "
            f"{LEDGER_GUARD_SIGNATURE}"
        )

    # R1-R2 fix 6: the runtime must hold NO CREATE on the migration-owned
    # public schema — otherwise it could drop/recreate (substitute) the
    # shared guard function or plant shadow objects there.  Checked BEFORE
    # any tenant DDL so a wrong grant refuses with zero tenant objects.
    if row["can_create_in_public"]:
        violations.append(
            f"connected role {connected_role!r} holds CREATE on schema "
            "public; the runtime role must never be able to create or "
            "substitute objects in the migration-owned public schema"
        )

    if violations:
        violation_list = "\n  - ".join(violations)
        raise LedgerGuardAuthorityError(
            "Bootstrap precondition failed: shared ledger guard function "
            f"{LEDGER_GUARD_SIGNATURE} is incompatible with the migration "
            f"authority contract:\n  - {violation_list}\n"
            "Refusing to create a partial tenant. No DDL has been executed."
        )

RETAILER_PRICE_COLUMNS = {
    "id": ("uuid", True),
    "retailer_id": ("uuid", True),
    "sku_id": ("uuid", True),
    "price": ("numeric(12,2)", True),
    "created_at": ("timestamp with time zone", True),
    "updated_at": ("timestamp with time zone", True),
    "is_deleted": ("boolean", True),
    "deleted_at": ("timestamp with time zone", False),
    "created_by": ("uuid", False),
    "updated_by": ("uuid", False),
}


def _add_backend_to_path() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))


async def _column_exists(db, schema: str, table: str, column: str) -> bool:
    from sqlalchemy import text
    result = await db.execute(text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = :schema AND table_name = :table AND column_name = :column"
    ), {"schema": schema, "table": table, "column": column})
    return result.first() is not None


async def _table_exists(db, schema: str, table: str) -> bool:
    """Check whether a table exists in the given schema."""
    from sqlalchemy import text
    result = await db.execute(text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = :schema AND table_name = :table"
    ), {"schema": schema, "table": table})
    return result.first() is not None


async def _column_is_nullable(db, schema: str, table: str, column: str) -> bool | None:
    from sqlalchemy import text
    result = await db.execute(text(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = :schema AND table_name = :table AND column_name = :column"
    ), {"schema": schema, "table": table, "column": column})
    value = result.scalar()
    if value is None:
        return None
    return value == "YES"


async def _index_definition(db, schema: str, index_name: str) -> str | None:
    from sqlalchemy import text
    result = await db.execute(text(
        "SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = :schema AND indexname = :index_name"
    ), {"schema": schema, "index_name": index_name})
    return result.scalar()


async def _constraint_exists(db, schema: str, table: str, constraint_name: str) -> bool:
    from sqlalchemy import text
    result = await db.execute(text(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = c.connamespace "
        "WHERE n.nspname = :schema AND t.relname = :table "
        "AND c.conname = :constraint_name AND c.contype = 'c'"
    ), {"schema": schema, "table": table, "constraint_name": constraint_name})
    return result.first() is not None


async def _check_constraint_rows(db, schema: str, table: str) -> list[dict]:
    from sqlalchemy import text

    rows = (await db.execute(
        text(
            """
            SELECT c.conname,
                   c.contype,
                   c.convalidated,
                   pg_get_constraintdef(c.oid, true) AS constraint_def,
                   pg_get_expr(c.conbin, c.conrelid, true) AS check_expr,
                   COALESCE(array_agg(a.attname ORDER BY cols.ordinality)
                       FILTER (WHERE a.attname IS NOT NULL), ARRAY[]::name[]) AS column_names
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            LEFT JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS cols(attnum, ordinality)
                ON true
            LEFT JOIN pg_attribute a
                ON a.attrelid = c.conrelid AND a.attnum = cols.attnum
            WHERE n.nspname = :schema
              AND t.relname = :table
              AND c.contype = 'c'
            GROUP BY c.oid, c.conname, c.contype, c.convalidated, c.conbin, c.conrelid
            ORDER BY c.conname
            """
        ),
        {"schema": schema, "table": table},
    )).mappings()
    return [dict(row) for row in rows]


def _is_equivalent_payment_method_constraint(row: dict) -> bool:
    if _catalog_code(row.get("contype")) != "c" or not bool(row.get("convalidated")):
        return False
    if _catalog_column_names(row.get("column_names")) != ["method"]:
        return False
    expression = str(row.get("check_expr") or row.get("constraint_def") or "")
    normalized = _normalize_expression(expression)
    compact = _compact_sql(expression)
    if _has_forbidden_payment_method_semantics(normalized, compact):
        return False
    members = _positive_payment_method_members(normalized)
    return (
        members is not None
        and len(members) == len(CANONICAL_PAYMENT_METHODS)
        and set(members) == set(CANONICAL_PAYMENT_METHODS)
    )


def _is_payment_method_constraint_candidate(row: dict) -> bool:
    columns = _catalog_column_names(row.get("column_names"))
    expression = str(row.get("check_expr") or row.get("constraint_def") or "")
    literal_values = set(re.findall(r"'([^']+)'", expression))
    return "method" in columns or literal_values == set(CANONICAL_PAYMENT_METHODS)


def _is_outstanding_balance_non_negative_constraint(row: dict) -> bool:
    if _catalog_code(row.get("contype")) != "c" or not bool(row.get("convalidated")):
        return False
    if _catalog_column_names(row.get("column_names")) != ["outstanding_balance"]:
        return False
    expression = _compact_sql(
        str(row.get("check_expr") or row.get("constraint_def") or "")
    ).replace("(0)::numeric", "0").replace("0::numeric", "0")
    return expression in {
        "outstanding_balance>=0",
        "(outstanding_balance>=0)",
        "check(outstanding_balance>=0)",
        "check((outstanding_balance>=0))",
    }


def _is_outstanding_balance_constraint_candidate(row: dict) -> bool:
    columns = _catalog_column_names(row.get("column_names"))
    expression = str(row.get("check_expr") or row.get("constraint_def") or "")
    return "outstanding_balance" in columns or "outstanding_balance" in expression


def _has_forbidden_payment_method_semantics(normalized: str, compact: str) -> bool:
    return bool(
        re.search(r"\bor\b|\band\b|\bnot\b", normalized)
        or re.search(r"\bcurrent_user\b|\bcurrent_role\b", normalized)
        or "<>" in normalized
        or "!=" in normalized
        or "||" in normalized
        or "<>all" in compact
        or "notin" in compact
        or "isdistinctfrom" in compact
    )


def _positive_payment_method_members(normalized: str) -> list[str] | None:
    method_lhs = r"\(?method\)?(?:::[a-z_][a-z0-9_.]*(?:\s+[a-z_][a-z0-9_]*)?)?"
    in_match = re.fullmatch(method_lhs + r"\s+in\s*\((?P<members>.*)\)", normalized)
    if in_match:
        return _direct_string_literal_members(in_match.group("members"))

    any_match = re.fullmatch(
        method_lhs
        + r"\s*=\s*any\s*\(\s*array\[(?P<members>.*?)\]"
        + r"(?:::[a-z_][a-z0-9_.]*(?:\s+[a-z_][a-z0-9_]*)?\[\])?\s*\)",
        normalized,
    )
    if any_match:
        return _direct_string_literal_members(any_match.group("members"))

    return None


def _direct_string_literal_members(member_sql: str) -> list[str] | None:
    values: list[str] = []
    for member in _split_top_level_sql_members(member_sql):
        match = re.fullmatch(
            r"'([^']+)'(?:::[a-z_][a-z0-9_.]*(?:\s+[a-z_][a-z0-9_]*)?)?",
            member.strip(),
        )
        if not match:
            return None
        values.append(match.group(1))
    return values


def _split_top_level_sql_members(member_sql: str) -> list[str]:
    members: list[str] = []
    start = 0
    depth = 0
    in_quote = False
    index = 0
    while index < len(member_sql):
        char = member_sql[index]
        if char == "'":
            in_quote = not in_quote
        elif not in_quote:
            if char in "([":
                depth += 1
            elif char in ")]" and depth > 0:
                depth -= 1
            elif char == "," and depth == 0:
                members.append(member_sql[start:index].strip())
                start = index + 1
        index += 1
    members.append(member_sql[start:].strip())
    return members


def _normalize_sql(sql: str) -> str:
    return " ".join(sql.lower().split())


def _normalize_expression(sql: str) -> str:
    return " ".join(sql.lower().split())


def _compact_sql(sql: str) -> str:
    return "".join(sql.lower().split())


async def _ensure_index(
    db,
    schema: str,
    index_name: str,
    create_sql: str,
    required_fragments: tuple[str, ...],
) -> None:
    """Create an index or fail fast if an incompatible same-name index exists."""
    from sqlalchemy import text

    indexdef = await _index_definition(db, schema, index_name)
    if indexdef is not None:
        normalized = _normalize_sql(indexdef)
        missing = [
            fragment
            for fragment in required_fragments
            if _normalize_sql(fragment) not in normalized
        ]
        if missing:
            raise RuntimeError(
                f"Bootstrap reconcile: existing index {schema}.{index_name} "
                f"does not match expected contract. Missing fragments: {missing}. "
                "Manual review is required before continuing."
            )
        return

    await db.execute(text(create_sql))


async def _assert_public_binding_balance_contract(db) -> None:
    """Read-only assertion of the migration-owned public balance contract.

    ZERO DDL on schema public, fail closed on every drifted state, and it
    runs BEFORE CREATE SCHEMA so a refusal provably leaves zero tenant
    objects (refusal by precondition, not by transaction rollback).  The
    canonical constraint is owned by migrations (005 creates the column,
    035 canonicalizes the constraint name); the runtime role holds no
    CREATE on public, so bootstrap can neither repair nor rename:

      - bindings table or outstanding_balance column missing        -> refuse
      - canonical constraint missing                                -> refuse
      - canonical constraint present more than once (duplicate)     -> refuse
      - legacy-named equivalent constraint (rename owed to 035)     -> refuse
      - incompatible outstanding-balance-shaped constraint          -> refuse
    """
    from sqlalchemy import text

    if not await _table_exists(db, "public", PUBLIC_BINDINGS):
        raise PublicContractError(
            "Bootstrap public-contract refusal: public.wholesaler_retailer_bindings "
            "is missing — migrations own public objects and must create them "
            "before tenant bootstrap; bootstrap performs no public DDL"
        )
    if not await _column_exists(db, "public", PUBLIC_BINDINGS, "outstanding_balance"):
        raise PublicContractError(
            "Bootstrap public-contract refusal: public.wholesaler_retailer_bindings "
            "is missing outstanding_balance"
        )

    rows = await _check_constraint_rows(db, "public", PUBLIC_BINDINGS)
    canonical_rows = [
        row for row in rows
        if row["conname"] == CK_BINDINGS_OUTSTANDING_NON_NEGATIVE
    ]
    if len(canonical_rows) > 1:
        raise PublicContractError(
            "Bootstrap public-contract refusal: duplicate public binding "
            "outstanding balance constraints"
        )
    if canonical_rows:
        if not _is_outstanding_balance_non_negative_constraint(canonical_rows[0]):
            raise PublicContractError(
                "Bootstrap public-contract refusal: public binding outstanding "
                "balance check constraint is incompatible"
            )
        return

    equivalent_rows = [
        row for row in rows if _is_outstanding_balance_non_negative_constraint(row)
    ]
    if equivalent_rows:
        names = ", ".join(row["conname"] for row in equivalent_rows)
        raise PublicContractError(
            "Bootstrap public-contract refusal: legacy-named equivalent public "
            f"binding outstanding balance constraint(s) ({names}) — the rename "
            "to the canonical name is owned by migrations/operator repair; "
            "bootstrap performs no public DDL"
        )

    incompatible_rows = [
        row
        for row in rows
        if _is_outstanding_balance_constraint_candidate(row)
        and not _is_outstanding_balance_non_negative_constraint(row)
    ]
    if incompatible_rows:
        names = ", ".join(row["conname"] for row in incompatible_rows)
        raise PublicContractError(
            "Bootstrap public-contract refusal: incompatible public binding "
            f"outstanding balance constraints: {names}"
        )

    raise PublicContractError(
        "Bootstrap public-contract refusal: canonical public binding "
        f"outstanding balance constraint {CK_BINDINGS_OUTSTANDING_NON_NEGATIVE!r} "
        "is missing — migrations/operator repair owns public objects; "
        "bootstrap performs no public DDL"
    )


async def _quote_ident(db, identifier: str) -> str:
    from sqlalchemy import text

    return (await db.execute(
        text("SELECT quote_ident(:identifier)"), {"identifier": identifier}
    )).scalar_one()


async def _qualified_identifier(db, schema: str, object_name: str) -> str:
    quoted_schema = await _quote_ident(db, schema)
    quoted_object = await _quote_ident(db, object_name)
    return f"{quoted_schema}.{quoted_object}"


async def _reconcile_order_status(db, schema: str) -> None:
    """Add missing canonical enum labels and reject non-canonical live rows."""
    from sqlalchemy import text

    qualified_orders = await _qualified_identifier(db, schema, "orders")
    metadata = (await db.execute(
        text(
            """
            SELECT type_ns.nspname AS type_schema,
                   typ.typname AS type_name,
                   typ.typtype AS type_kind
            FROM pg_attribute attr
            JOIN pg_class rel ON rel.oid = attr.attrelid
            JOIN pg_namespace rel_ns ON rel_ns.oid = rel.relnamespace
            JOIN pg_type typ ON typ.oid = attr.atttypid
            JOIN pg_namespace type_ns ON type_ns.oid = typ.typnamespace
            WHERE rel_ns.nspname = :schema
              AND rel.relname = 'orders'
              AND attr.attname = 'status'
              AND attr.attnum > 0
              AND NOT attr.attisdropped
            """
        ),
        {"schema": schema},
    )).mappings().one_or_none()
    if metadata is None:
        raise RuntimeError(f"{schema}.orders.status column is missing")
    if (
        _catalog_code(metadata["type_schema"]) != schema
        or _catalog_code(metadata["type_name"]) != "order_status"
        or _catalog_code(metadata["type_kind"]) != "e"
    ):
        raise RuntimeError(
            f"{schema}.orders.status must use the schema-local order_status enum"
        )

    members = ", ".join(f"'{value}'" for value in CANONICAL_ORDER_STATUSES)
    invalid_count = int((await db.execute(text(
        f"SELECT COUNT(*) FROM {qualified_orders} "
        f"WHERE status IS NULL OR status::text NOT IN ({members})"
    ))).scalar() or 0)
    if invalid_count:
        raise RuntimeError(
            f"{schema}.orders.status contains {invalid_count} non-canonical rows"
        )

    qualified_type = await _qualified_identifier(db, schema, "order_status")
    for value in CANONICAL_ORDER_STATUSES:
        await db.execute(text(
            f"ALTER TYPE {qualified_type} ADD VALUE IF NOT EXISTS '{value}'"
        ))


def _normalize_type(type_name: str) -> str:
    return "".join(type_name.lower().split())


def _catalog_code(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


async def _regclass_oid(db, qualified_name: str) -> int | None:
    from sqlalchemy import text

    return (await db.execute(
        text("SELECT to_regclass(:qualified_name)::oid"),
        {"qualified_name": qualified_name},
    )).scalar()


async def _relation_kind(db, schema: str, object_name: str) -> str | None:
    from sqlalchemy import text

    return _catalog_code(
        (await db.execute(
            text(
                "SELECT c.relkind FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :object_name"
            ),
            {"schema": schema, "object_name": object_name},
        )).scalar()
    )


async def _relation_columns(db, relation_oid: int) -> dict[str, dict]:
    from sqlalchemy import text

    rows = (await db.execute(
        text(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS formatted_type, "
            "a.attnotnull "
            "FROM pg_attribute a "
            "WHERE a.attrelid = :relation_oid AND a.attnum > 0 AND NOT a.attisdropped"
        ),
        {"relation_oid": relation_oid},
    )).mappings()
    return {row["attname"]: dict(row) for row in rows}


async def _retailer_price_constraint_rows(db, table_oid: int) -> list[dict]:
    from sqlalchemy import text

    rows = (await db.execute(
        text(
            """
            SELECT c.oid AS constraint_oid,
                   c.conname,
                   c.contype,
                   c.convalidated,
                   c.conindid,
                   pg_get_constraintdef(c.oid, true) AS constraint_def,
                   i.indisunique,
                   i.indisvalid,
                   i.indpred IS NOT NULL AS has_predicate,
                   COALESCE(array_agg(a.attname ORDER BY cols.ordinality)
                       FILTER (WHERE a.attname IS NOT NULL), ARRAY[]::name[]) AS column_names
            FROM pg_constraint c
            LEFT JOIN pg_index i ON i.indexrelid = c.conindid
            LEFT JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS cols(attnum, ordinality)
                ON true
            LEFT JOIN pg_attribute a
                ON a.attrelid = c.conrelid AND a.attnum = cols.attnum
            WHERE c.conrelid = :table_oid
            GROUP BY c.oid, c.conname, c.contype, c.convalidated, c.conindid,
                     i.indisunique, i.indisvalid, i.indpred
            ORDER BY c.conname
            """
        ),
        {"table_oid": table_oid},
    )).mappings()
    return [dict(row) for row in rows]


def _catalog_column_names(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip("{}")
        return [part.strip().strip('"') for part in stripped.split(",") if part]
    return [str(part) for part in value]


def _constraint_type(value) -> str:
    normalized = _catalog_code(value)
    return normalized or ""


def _is_equivalent_retailer_unique(row: dict) -> bool:
    return (
        _constraint_type(row["contype"]) == "u"
        and bool(row["convalidated"])
        and row["indisunique"] is not False
        and row["indisvalid"] is not False
        and not bool(row["has_predicate"])
        and _catalog_column_names(row["column_names"]) == ["retailer_id", "sku_id"]
    )


def _check_constraint_is_canonical(row: dict) -> bool:
    definition = _normalize_sql(row["constraint_def"] or "")
    expression = (
        definition.replace("check", "")
        .replace("(", "")
        .replace(")", "")
        .replace("::numeric", "")
    )
    expression = "".join(expression.split())
    return (
        _constraint_type(row["contype"]) == "c"
        and bool(row["convalidated"])
        and expression == "price>0"
    )


async def _validate_retailer_price_columns(db, ts: str, table_oid: int) -> list[str]:
    columns = await _relation_columns(db, table_oid)
    violations: list[str] = []
    for column_name, (expected_type, expected_not_null) in RETAILER_PRICE_COLUMNS.items():
        column = columns.get(column_name)
        if column is None:
            violations.append(f"missing column '{column_name}'")
            continue
        actual_type = _normalize_type(column["formatted_type"])
        if actual_type != _normalize_type(expected_type):
            violations.append(
                f"column '{column_name}' has type {column['formatted_type']}, "
                f"expected {expected_type}"
            )
        if expected_not_null and not column["attnotnull"]:
            violations.append(f"column '{column_name}' is nullable, expected NOT NULL")
    return violations


async def _retailer_price_duplicate_count(db, qualified_table: str) -> int:
    from sqlalchemy import text

    return int((await db.execute(text(f"""
        SELECT COUNT(*) FROM (
            SELECT retailer_id, sku_id
            FROM {qualified_table}
            GROUP BY retailer_id, sku_id
            HAVING COUNT(*) > 1
        ) duplicates
    """))).scalar() or 0)


async def _retailer_price_violation_count(db, qualified_table: str) -> int:
    from sqlalchemy import text

    return int((await db.execute(text(
        f"SELECT COUNT(*) FROM {qualified_table} WHERE price IS NULL OR price <= 0"
    ))).scalar() or 0)


async def _has_unique_index_only_retailer_equivalent(db, table_oid: int) -> str | None:
    from sqlalchemy import text

    rows = (await db.execute(
        text(
            """
            SELECT idx.relname AS index_name,
                   i.indisunique,
                   COALESCE(array_agg(a.attname ORDER BY keys.ordinality)
                       FILTER (WHERE a.attname IS NOT NULL), ARRAY[]::name[]) AS column_names
            FROM pg_index i
            JOIN pg_class idx ON idx.oid = i.indexrelid
            LEFT JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS keys(attnum, ordinality)
                ON true
            LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = keys.attnum
            WHERE i.indrelid = :table_oid
              AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid)
            GROUP BY idx.relname, i.indisunique
            """
        ),
        {"table_oid": table_oid},
    )).mappings()
    for row in rows:
        if bool(row["indisunique"]) and _catalog_column_names(row["column_names"]) == ["retailer_id", "sku_id"]:
            return row["index_name"]
    return None



async def _reconcile_payments(db, ts: str) -> None:
    """Idempotent reconciliation of payments table to match 021 contract.

    Order matters: columns must exist before indexes that reference them.
    1. Add retailer_id (nullable) if missing
    2. Backfill from orders.retailer_id
    3. Fail fast if orphan payments exist (no matching order)
    4. Set retailer_id NOT NULL
    5. Add transaction_id if missing
    6. Create ix_payments_order_id if missing
    7. Ensure canonical payments.method check constraint
    8. Create uq_payments_transaction_id partial unique if missing
    """
    from sqlalchemy import text

    payments_exists = await _column_exists(db, ts, "payments", "id")
    if not payments_exists:
        return

    # --- Phase 1: columns (must complete before indexes) ---

    if not await _column_exists(db, ts, "payments", "retailer_id"):
        await db.execute(text(
            f'ALTER TABLE "{ts}".payments ADD COLUMN retailer_id UUID'
        ))

    # Always backfill/enforce retailer_id. A previous partial run may have
    # added the column but failed before NOT NULL was applied.
    await db.execute(text(
        f'UPDATE "{ts}".payments p SET retailer_id = o.retailer_id '
        f'FROM "{ts}".orders o WHERE p.order_id = o.id AND p.retailer_id IS NULL'
    ))
    orphan_count = (await db.execute(text(
        f'SELECT COUNT(*) FROM "{ts}".payments WHERE retailer_id IS NULL'
    ))).scalar()
    if orphan_count and int(orphan_count) > 0:
        raise RuntimeError(
            f"Bootstrap reconcile: {orphan_count} payments rows have NULL "
            "retailer_id after backfill from orders. Orphan payments require "
            "manual data resolution."
        )
    if await _column_is_nullable(db, ts, "payments", "retailer_id"):
        await db.execute(text(
            f'ALTER TABLE "{ts}".payments ALTER COLUMN retailer_id SET NOT NULL'
        ))
        print(f"[reconcile] {ts}.payments: added retailer_id (NOT NULL)")

    # --- transaction_id (S2B-I1: VARCHAR(128) to match declaration transfer_reference) ---
    if not await _column_exists(db, ts, "payments", "transaction_id"):
        await db.execute(text(
            f'ALTER TABLE "{ts}".payments ADD COLUMN transaction_id VARCHAR(128)'
        ))
        print(f"[reconcile] {ts}.payments: added transaction_id VARCHAR(128) (nullable)")
    else:
        ti_len = (await db.execute(text(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name = 'payments' AND column_name = 'transaction_id'"
        ), {"s": ts})).scalar()
        if ti_len is not None and ti_len < 128:
            await db.execute(text(
                f'ALTER TABLE "{ts}".payments ALTER COLUMN transaction_id TYPE VARCHAR(128)'
            ))
            print(f"[reconcile] {ts}.payments: widened transaction_id to VARCHAR(128)")

    invalid_method_count = (await db.execute(text(
        f'SELECT COUNT(*) FROM "{ts}".payments '
        "WHERE method IS NULL OR method NOT IN ('cash', 'transfer', 'credit')"
    ))).scalar()
    if invalid_method_count and int(invalid_method_count) > 0:
        raise RuntimeError(
            f"Bootstrap reconcile: {invalid_method_count} payments rows have "
            "non-canonical or NULL method values. Manual data resolution is required."
        )

    constraints = await _check_constraint_rows(db, ts, "payments")
    canonical_rows = [row for row in constraints if row["conname"] == CK_PAYMENTS_METHOD]
    if len(canonical_rows) > 1:
        raise RuntimeError(f"Bootstrap reconcile: duplicate {ts}.{CK_PAYMENTS_METHOD} constraints")

    equivalent_rows = [row for row in constraints if _is_equivalent_payment_method_constraint(row)]
    incompatible_rows = [
        row
        for row in constraints
        if not _is_equivalent_payment_method_constraint(row)
        and _is_payment_method_constraint_candidate(row)
    ]

    if canonical_rows:
        if not _is_equivalent_payment_method_constraint(canonical_rows[0]):
            raise RuntimeError(
                f"Bootstrap reconcile: existing {ts}.{CK_PAYMENTS_METHOD} "
                "does not match expected payment method contract."
            )
        duplicate_equivalent = [row for row in equivalent_rows if row["conname"] != CK_PAYMENTS_METHOD]
        if duplicate_equivalent:
            raise RuntimeError(
                f"Bootstrap reconcile: duplicate equivalent {ts}.payments method constraints"
            )
        if incompatible_rows:
            names = ", ".join(row["conname"] for row in incompatible_rows)
            raise RuntimeError(
                f"Bootstrap reconcile: incompatible {ts}.payments method constraints: {names}"
            )
    else:
        if incompatible_rows:
            names = ", ".join(row["conname"] for row in incompatible_rows)
            raise RuntimeError(
                f"Bootstrap reconcile: incompatible {ts}.payments method constraints: {names}"
            )
        if len(equivalent_rows) > 1:
            raise RuntimeError(
                f"Bootstrap reconcile: multiple equivalent {ts}.payments method constraints"
            )
        if equivalent_rows:
            legacy_name = equivalent_rows[0]["conname"]
            quoted_legacy_name = await _quote_ident(db, legacy_name)
            quoted_constraint_name = await _quote_ident(db, CK_PAYMENTS_METHOD)
            await db.execute(text(
                f'ALTER TABLE "{ts}".payments '
                f'RENAME CONSTRAINT {quoted_legacy_name} TO {quoted_constraint_name}'
            ))
        else:
            await db.execute(text(
                f'ALTER TABLE "{ts}".payments '
                f'ADD CONSTRAINT {CK_PAYMENTS_METHOD} '
                "CHECK (method IN ('cash', 'transfer', 'credit'))"
            ))
        print(f"[reconcile] {ts}.payments: ensured {CK_PAYMENTS_METHOD}")

    # --- Phase 2: indexes (require both columns to exist) ---

    await _ensure_index(
        db,
        ts,
        "ix_payments_order_id",
        f'CREATE INDEX ix_payments_order_id ON "{ts}".payments (order_id)',
        ("payments", "(order_id)"),
    )
    print(f"[reconcile] {ts}.payments: ensured ix_payments_order_id")

    await _ensure_index(
        db,
        ts,
        "uq_payments_transaction_id",
        f'CREATE UNIQUE INDEX IF NOT EXISTS uq_payments_transaction_id '
        f'ON "{ts}".payments (transaction_id) '
        f"WHERE transaction_id IS NOT NULL",
        ("unique index", "payments", "(transaction_id)", "transaction_id is not null"),
    )
    print(f"[reconcile] {ts}.payments: ensured uq_payments_transaction_id")


async def _reconcile_retailer_prices(db, ts: str) -> None:
    """Structural reconciliation for retailer_prices.

    Mirrors migration 017 plus DC-2M2 legacy compatibility: a single
    business-equivalent legacy UNIQUE CONSTRAINT on (retailer_id, sku_id) is
    renamed to the canonical name; unique-index-only equivalents and ambiguous
    structures fail closed.
    """
    from sqlalchemy import text

    if not await _table_exists(db, ts, RETAILER_PRICES):
        return

    violations: list[str] = []
    qualified_table = await _qualified_identifier(db, ts, RETAILER_PRICES)
    table_oid = await _regclass_oid(db, qualified_table)
    if table_oid is None:
        raise RuntimeError(f"Bootstrap reconcile: {ts}.{RETAILER_PRICES} is unresolved")

    violations.extend(await _validate_retailer_price_columns(db, ts, table_oid))
    duplicate_count = await _retailer_price_duplicate_count(db, qualified_table)
    if duplicate_count > 0:
        violations.append("duplicate (retailer_id, sku_id) rows")
    price_violation_count = await _retailer_price_violation_count(db, qualified_table)
    if price_violation_count > 0:
        violations.append("rows violate price > 0")
    index_only_equivalent = await _has_unique_index_only_retailer_equivalent(db, table_oid)
    if index_only_equivalent:
        violations.append(
            f"unique-index-only equivalent '{index_only_equivalent}' is not a constraint"
        )

    constraints = await _retailer_price_constraint_rows(db, table_oid)
    canonical_rows = [row for row in constraints if row["conname"] == UQ_RETAILER_PRICES]
    equivalent_legacy = [
        row
        for row in constraints
        if row["conname"] != UQ_RETAILER_PRICES and _is_equivalent_retailer_unique(row)
    ]
    unique_action: tuple[str, str | None] = ("none", None)

    if len(canonical_rows) > 1:
        violations.append(f"duplicate canonical constraint '{UQ_RETAILER_PRICES}'")
    elif canonical_rows:
        if not _is_equivalent_retailer_unique(canonical_rows[0]):
            violations.append(f"canonical constraint '{UQ_RETAILER_PRICES}' is incompatible")
    else:
        canonical_kind = await _relation_kind(db, ts, UQ_RETAILER_PRICES)
        if canonical_kind is not None:
            violations.append(
                f"canonical name '{UQ_RETAILER_PRICES}' is occupied by a non-constraint object"
            )
        elif len(equivalent_legacy) > 1:
            violations.append("ambiguous equivalent legacy unique constraints")
        elif len(equivalent_legacy) == 1:
            unique_action = ("rename", equivalent_legacy[0]["conname"])
        else:
            unique_action = ("add", None)

    check_rows = [row for row in constraints if row["conname"] == CK_RETAILER_PRICES]
    add_check_constraint = False
    if len(check_rows) > 1:
        violations.append(f"duplicate check constraint '{CK_RETAILER_PRICES}'")
    elif check_rows:
        if not _check_constraint_is_canonical(check_rows[0]):
            violations.append(f"check constraint '{CK_RETAILER_PRICES}' is incompatible")
    else:
        add_check_constraint = True

    if violations:
        violation_list = "\n  - ".join(violations)
        raise RuntimeError(
            f"Bootstrap reconcile: {ts}.{RETAILER_PRICES} exists but does NOT match "
            f"migration 017/DC-2M2 contract. Violations:\n  - {violation_list}\n"
            "Manual schema correction is required before continuing."
        )

    quoted_uq = await _quote_ident(db, UQ_RETAILER_PRICES)
    quoted_ck = await _quote_ident(db, CK_RETAILER_PRICES)
    if unique_action[0] == "rename":
        quoted_legacy = await _quote_ident(db, unique_action[1] or "")
        await db.execute(text(
            f"ALTER TABLE {qualified_table} RENAME CONSTRAINT {quoted_legacy} TO {quoted_uq}"
        ))
        print(
            f"[reconcile] {ts}.{RETAILER_PRICES}: renamed legacy unique constraint "
            f"to {UQ_RETAILER_PRICES}"
        )
    elif unique_action[0] == "add":
        await db.execute(text(
            f"ALTER TABLE {qualified_table} "
            f"ADD CONSTRAINT {quoted_uq} UNIQUE (retailer_id, sku_id)"
        ))
        print(f"[reconcile] {ts}.{RETAILER_PRICES}: added {UQ_RETAILER_PRICES}")

    if add_check_constraint:
        await db.execute(text(
            f"ALTER TABLE {qualified_table} ADD CONSTRAINT {quoted_ck} CHECK (price > 0)"
        ))
        print(f"[reconcile] {ts}.{RETAILER_PRICES}: added {CK_RETAILER_PRICES}")

    # --- Indexes ---
    await _ensure_index(
        db,
        ts,
        IX_RETAILER_PRICES_RETAILER,
        f'CREATE INDEX IF NOT EXISTS {IX_RETAILER_PRICES_RETAILER} '
        f'ON {qualified_table} (retailer_id)',
        (RETAILER_PRICES, "(retailer_id)"),
    )

    await _ensure_index(
        db,
        ts,
        IX_RETAILER_PRICES_SKU,
        f'CREATE INDEX IF NOT EXISTS {IX_RETAILER_PRICES_SKU} '
        f'ON {qualified_table} (sku_id)',
        (RETAILER_PRICES, "(sku_id)"),
    )

    print(f"[reconcile] {ts}.{RETAILER_PRICES}: contract validated, indexes ensured")


async def _reconcile_reporting(db, ts: str) -> None:
    """Idempotent reconciliation of reporting views and materialized views.

    Mirrors Alembic migrations 012 (read models) and 013 (materialize sales).
    These migrations discover tenant schemas dynamically at runtime; tenants
    created *after* those migrations ran (e.g. via bootstrap) would miss them.

    Requires reporting_role to exist (created by migration 011).
    Raises RuntimeError if reporting_role is absent - this indicates an
    incomplete migration state, not a tolerable condition.
    """
    from sqlalchemy import text

    # Check if ledger_entries exists (prerequisite for all reporting objects)
    le_exists = await _column_exists(db, ts, "ledger_entries", "id")
    if not le_exists:
        return

    # Verify reporting_role exists (migration 011 must have run)
    role_result = await db.execute(text(
        "SELECT 1 FROM pg_roles WHERE rolname = 'reporting_role'"
    ))
    if role_result.first() is None:
        raise RuntimeError(
            "Bootstrap reconcile: reporting_role does not exist. "
            "Migration 011_s6_p_reporting_role must run first. "
            "Cannot grant reporting permissions without this role."
        )

    # Grant schema-level USAGE so reporting_role can access the tenant schema
    await db.execute(text(
        f'GRANT USAGE ON SCHEMA "{ts}" TO reporting_role'
    ))
    print(f"[reconcile] {ts}: granted schema USAGE to reporting_role")

    # --- rpt_receivables_summary (from 012) ---
    await db.execute(text(f"""
        CREATE OR REPLACE VIEW "{ts}".rpt_receivables_summary AS
        SELECT
            reference_id                                    AS entity_id,
            reference_type                                  AS entity_type,
            'USD'::CHAR(3)                                  AS reporting_currency_code,
            SUM(amount)::NUMERIC(20, 4)                     AS outstanding_balance,
            COUNT(*)                                        AS entry_count,
            MIN(transaction_date)                           AS earliest_transaction,
            MAX(transaction_date)                           AS latest_transaction
        FROM "{ts}".ledger_entries
        WHERE account_type = 'receivable'
          AND is_deleted = false
        GROUP BY reference_id, reference_type
        ORDER BY outstanding_balance DESC
    """))
    await db.execute(text(
        f'GRANT SELECT ON "{ts}".rpt_receivables_summary TO reporting_role'
    ))

    # --- rpt_cash_flow_daily (from 012) ---
    await db.execute(text(f"""
        CREATE OR REPLACE VIEW "{ts}".rpt_cash_flow_daily AS
        SELECT
            transaction_date::DATE                          AS transaction_date,
            'USD'::CHAR(3)                                  AS reporting_currency_code,
            SUM(amount)::NUMERIC(20, 4)                     AS net_change,
            COUNT(*)                                        AS transaction_count,
            SUM(SUM(amount)) OVER (
                ORDER BY transaction_date::DATE
            )::NUMERIC(20, 4)                               AS running_balance
        FROM "{ts}".ledger_entries
        WHERE account_type = 'cash'
          AND is_deleted = false
        GROUP BY transaction_date::DATE
        ORDER BY transaction_date::DATE
    """))
    await db.execute(text(
        f'GRANT SELECT ON "{ts}".rpt_cash_flow_daily TO reporting_role'
    ))

    # --- mv_sales_daily (from 013, replaces rpt_sales_daily view) ---
    qualified_ledger_entries = await _qualified_identifier(db, ts, "ledger_entries")
    qualified_rpt_sales_daily = await _qualified_identifier(db, ts, "rpt_sales_daily")
    qualified_mv_sales_daily = await _qualified_identifier(db, ts, MV_SALES_DAILY)

    mv_kind = await _relation_kind(db, ts, MV_SALES_DAILY)
    if mv_kind is not None and mv_kind != "m":
        raise RuntimeError(
            f"Bootstrap reconcile: {ts}.{MV_SALES_DAILY} exists but is not a "
            "materialized view. Manual schema correction is required before continuing."
        )

    if mv_kind is None:
        rpt_kind = await _relation_kind(db, ts, "rpt_sales_daily")
        if rpt_kind is not None and rpt_kind != "v":
            raise RuntimeError(
                f"Bootstrap reconcile: {ts}.rpt_sales_daily exists but is not a view. "
                "Manual schema correction is required before continuing."
            )
        if rpt_kind == "v":
            await db.execute(text(f"DROP VIEW {qualified_rpt_sales_daily}"))
        await db.execute(text(f"""
            CREATE MATERIALIZED VIEW {qualified_mv_sales_daily} AS
            SELECT
                transaction_date::DATE                          AS transaction_date,
                'USD'::CHAR(3)                                  AS reporting_currency_code,
                ABS(SUM(amount))::NUMERIC(20, 4)                AS daily_revenue,
                COUNT(*)::INTEGER                               AS transaction_count
            FROM {qualified_ledger_entries}
            WHERE account_type = 'revenue'
              AND is_deleted = false
            GROUP BY transaction_date::DATE
            ORDER BY transaction_date::DATE
            WITH DATA
        """))
        print(f"[reconcile] {ts}: created mv_sales_daily")

    # Always ensure the unique index exists (even if mv was already present)
    await _ensure_index(
        db,
        ts,
        IX_MV_SALES_DAILY,
        f'CREATE UNIQUE INDEX {IX_MV_SALES_DAILY} '
        f'ON {qualified_mv_sales_daily} (transaction_date, reporting_currency_code)',
        ("unique index", MV_SALES_DAILY, "(transaction_date, reporting_currency_code)"),
    )
    print(f"[reconcile] {ts}: ensured {IX_MV_SALES_DAILY}")

    await db.execute(text(
        f'GRANT SELECT ON {qualified_mv_sales_daily} TO {REPORTING_ROLE}'
    ))

    # Mirror migration 011's reporting contract for tenants created after 011.
    await db.execute(text(
        f'GRANT SELECT ON ALL TABLES IN SCHEMA "{ts}" TO reporting_role'
    ))
    await db.execute(text(
        f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{ts}" '
        f'GRANT SELECT ON TABLES TO reporting_role'
    ))
    print(f"[reconcile] {ts}: ensured reporting_role table privileges")


async def _reconcile_import_runs(db, ts: str) -> None:
    """Idempotent reconciliation of import_runs indexes (mirrors migration 022).

    If the table does not exist, CREATE TABLE IF NOT EXISTS above handles it.
    If the table exists, ensure all 4 indexes match the migration 022 contract.
    """
    if not await _table_exists(db, ts, "import_runs"):
        return

    # ix_import_runs_import_id -- UNIQUE index on import_id
    await _ensure_index(
        db,
        ts,
        "ix_import_runs_import_id",
        f'CREATE UNIQUE INDEX IF NOT EXISTS ix_import_runs_import_id '
        f'ON "{ts}".import_runs (import_id)',
        ("unique index", "import_runs", "(import_id)"),
    )

    # ix_import_runs_status
    await _ensure_index(
        db,
        ts,
        "ix_import_runs_status",
        f'CREATE INDEX IF NOT EXISTS ix_import_runs_status '
        f'ON "{ts}".import_runs (status)',
        ("import_runs", "(status)"),
    )

    # ix_import_runs_tenant_id
    await _ensure_index(
        db,
        ts,
        "ix_import_runs_tenant_id",
        f'CREATE INDEX IF NOT EXISTS ix_import_runs_tenant_id '
        f'ON "{ts}".import_runs (tenant_id)',
        ("import_runs", "(tenant_id)"),
    )

    # ix_import_runs_created_at
    await _ensure_index(
        db,
        ts,
        "ix_import_runs_created_at",
        f'CREATE INDEX IF NOT EXISTS ix_import_runs_created_at '
        f'ON "{ts}".import_runs (created_at)',
        ("import_runs", "(created_at)"),
    )

    print(f"[reconcile] {ts}.import_runs: ensured indexes")


async def _reconcile_intake_tables(db, ts: str) -> None:
    """Idempotent reconciliation of U4 intake tables and indexes."""
    from sqlalchemy import text

    intake_indexes = [
        (
            "ix_intake_workspaces_tenant_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_workspaces_tenant_id '
            f'ON "{ts}".intake_workspaces (tenant_id)',
            ("intake_workspaces", "(tenant_id)"),
        ),
        (
            "ix_intake_workspaces_status",
            f'CREATE INDEX IF NOT EXISTS ix_intake_workspaces_status '
            f'ON "{ts}".intake_workspaces (status)',
            ("intake_workspaces", "(status)"),
        ),
        (
            "ix_intake_workspaces_created_at",
            f'CREATE INDEX IF NOT EXISTS ix_intake_workspaces_created_at '
            f'ON "{ts}".intake_workspaces (created_at)',
            ("intake_workspaces", "(created_at)"),
        ),
        (
            "ix_intake_workspaces_apply_status",
            f'CREATE INDEX IF NOT EXISTS ix_intake_workspaces_apply_status '
            f'ON "{ts}".intake_workspaces (apply_status)',
            ("intake_workspaces", "(apply_status)"),
        ),
        (
            "ix_intake_uploads_workspace_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_uploads_workspace_id '
            f'ON "{ts}".intake_uploads (workspace_id)',
            ("intake_uploads", "(workspace_id)"),
        ),
        (
            "ix_intake_uploads_tenant_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_uploads_tenant_id '
            f'ON "{ts}".intake_uploads (tenant_id)',
            ("intake_uploads", "(tenant_id)"),
        ),
        (
            "ix_intake_product_rows_workspace_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_product_rows_workspace_id '
            f'ON "{ts}".intake_product_rows (workspace_id)',
            ("intake_product_rows", "(workspace_id)"),
        ),
        (
            "ix_intake_product_rows_upload_order",
            f'CREATE INDEX IF NOT EXISTS ix_intake_product_rows_upload_order '
            f'ON "{ts}".intake_product_rows (upload_id, row_index)',
            ("intake_product_rows", "(upload_id, row_index)"),
        ),
        (
            "ix_intake_product_rows_review_status",
            f'CREATE INDEX IF NOT EXISTS ix_intake_product_rows_review_status '
            f'ON "{ts}".intake_product_rows (review_status)',
            ("intake_product_rows", "(review_status)"),
        ),
        (
            "ix_intake_product_rows_target_sku_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_product_rows_target_sku_id '
            f'ON "{ts}".intake_product_rows (target_sku_id)',
            ("intake_product_rows", "(target_sku_id)"),
        ),
        (
            "ix_intake_validation_issues_workspace_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_validation_issues_workspace_id '
            f'ON "{ts}".intake_validation_issues (workspace_id)',
            ("intake_validation_issues", "(workspace_id)"),
        ),
        (
            "ix_intake_validation_issues_row_id",
            f'CREATE INDEX IF NOT EXISTS ix_intake_validation_issues_row_id '
            f'ON "{ts}".intake_validation_issues (row_id)',
            ("intake_validation_issues", "(row_id)"),
        ),
        (
            "ix_intake_validation_issues_severity",
            f'CREATE INDEX IF NOT EXISTS ix_intake_validation_issues_severity '
            f'ON "{ts}".intake_validation_issues (severity)',
            ("intake_validation_issues", "(severity)"),
        ),
    ]

    for table_name in (
        "intake_workspaces",
        "intake_uploads",
        "intake_product_rows",
        "intake_validation_issues",
    ):
        if not await _table_exists(db, ts, table_name):
            return

    workspace_columns = [
        ("apply_status", "VARCHAR(32) NOT NULL DEFAULT 'not_applied'"),
        ("applied_at", "TIMESTAMPTZ"),
        ("applied_by", "UUID"),
        ("apply_result", "JSONB NOT NULL DEFAULT '{}'::jsonb"),
    ]
    for column_name, ddl in workspace_columns:
        if not await _column_exists(db, ts, "intake_workspaces", column_name):
            await db.execute(text(f'ALTER TABLE "{ts}".intake_workspaces ADD COLUMN {column_name} {ddl}'))

    row_columns = [
        ("target_sku_id", "UUID"),
        ("apply_status", "VARCHAR(32) NOT NULL DEFAULT 'not_applied'"),
        ("apply_error_code", "VARCHAR(64)"),
        ("apply_error_message", "TEXT"),
    ]
    for column_name, ddl in row_columns:
        if not await _column_exists(db, ts, "intake_product_rows", column_name):
            await db.execute(text(f'ALTER TABLE "{ts}".intake_product_rows ADD COLUMN {column_name} {ddl}'))

    if not await _constraint_exists(db, ts, "intake_workspaces", "ck_intake_workspaces_apply_status"):
        await db.execute(text(
            f'ALTER TABLE "{ts}".intake_workspaces '
            "ADD CONSTRAINT ck_intake_workspaces_apply_status "
            "CHECK (apply_status IN ('not_applied', 'applying', 'applied', 'failed'))"
        ))

    if not await _constraint_exists(db, ts, "intake_product_rows", "ck_intake_product_rows_apply_status"):
        await db.execute(text(
            f'ALTER TABLE "{ts}".intake_product_rows '
            "ADD CONSTRAINT ck_intake_product_rows_apply_status "
            "CHECK (apply_status IN ('not_applied', 'applied', 'failed', 'skipped'))"
        ))

    for index_name, create_sql, fragments in intake_indexes:
        await _ensure_index(db, ts, index_name, create_sql, fragments)

    print(f"[reconcile] {ts}: ensured U4 intake apply audit contract")


# ---------------------------------------------------------------------------
# DC-12R1-S1: retailer_operator RBAC + active-email index parity (mirrors 036)
# ---------------------------------------------------------------------------

async def _reconcile_rbac_s1(db, ts: str) -> None:
    """Ensure fresh and existing tenants carry the S1 RBAC + email-index contract.

    Idempotent: seeds the client:* permissions, the retailer_operator role
    (granted ONLY client:* codes), grants invitations:revoke to admin if it
    exists, and creates the partial unique ux_users_email_active index. Does
    NOT alter users.password_hash nullability (kept NOT NULL per CTO D).
    """
    from sqlalchemy import text
    from core.permission_registry import (
        ADMIN_MANAGEMENT_PERMISSIONS,
        ADMIN_ROLE,
        RETAILER_OPERATOR_PERMISSIONS,
        RETAILER_OPERATOR_ROLE,
    )

    required_tables = ("roles", "permissions", "role_permissions")
    for table_name in required_tables:
        if not await _table_exists(db, ts, table_name):
            return

    if not await _table_exists(db, ts, "roles"):
        return

    quoted_ts = ts.replace('"', '""')
    perms_t = f'"{quoted_ts}".permissions'
    roles_t = f'"{quoted_ts}".roles'
    role_perms_t = f'"{quoted_ts}".role_permissions'
    users_t = f'"{quoted_ts}".users'

    for code, description in RETAILER_OPERATOR_PERMISSIONS + ADMIN_MANAGEMENT_PERMISSIONS:
        await db.execute(text(
            f"INSERT INTO {perms_t} (code, description) VALUES (:code, :description) "
            "ON CONFLICT (code) DO NOTHING"
        ), {"code": code, "description": description})

    await db.execute(text(
        f"INSERT INTO {roles_t} (name, description) "
        "VALUES (:name, :description) ON CONFLICT (name) DO NOTHING"
    ), {
        "name": RETAILER_OPERATOR_ROLE,
        "description": "Retailer self-service operator (MVP)",
    })

    async def _grant(role_name: str, codes: tuple[str, ...]) -> None:
        role_exists = await db.execute(
            text(f"SELECT 1 FROM {roles_t} WHERE name = :name"), {"name": role_name}
        )
        if not role_exists.first():
            return
        for code in codes:
            await db.execute(text(
                f"""
                INSERT INTO {role_perms_t} (role_id, permission_id)
                SELECT r.id, p.id FROM {roles_t} r, {perms_t} p
                WHERE r.name = :role_name AND p.code = :code
                  AND NOT EXISTS (
                    SELECT 1 FROM {role_perms_t} rp
                    WHERE rp.role_id = r.id AND rp.permission_id = p.id
                  )
                """
            ), {"role_name": role_name, "code": code})

    await _grant(RETAILER_OPERATOR_ROLE,
                 tuple(c for c, _ in RETAILER_OPERATOR_PERMISSIONS))
    await _grant(ADMIN_ROLE, tuple(c for c, _ in ADMIN_MANAGEMENT_PERMISSIONS))

    # S2B-I1: seed payments:confirm_declaration permission BEFORE granting to admin
    from core.permission_registry import ADMIN_PERMISSION_CODES
    if "payments:confirm_declaration" in ADMIN_PERMISSION_CODES:
        await db.execute(text(
            f"INSERT INTO {perms_t} (code, description) "
            "VALUES ('payments:confirm_declaration', "
            "'Confirm or reject a retailer payment declaration') "
            "ON CONFLICT (code) DO NOTHING"
        ))
        await db.flush()
        await _grant(ADMIN_ROLE, ("payments:confirm_declaration",))
    # DC-12R1-MVP-L1-J1-H2-A-R1: seed retailers:deactivate and grant to
    # admin idempotently (same pattern as the S2B-I1 block below) so
    # re-running bootstrap on an EXISTING tenant delivers the dual-entry
    # post-hoc control without a migration.
    if "retailers:deactivate" in ADMIN_PERMISSION_CODES:
        await db.execute(text(
            f"INSERT INTO {perms_t} (code, description) "
            "VALUES ('retailers:deactivate', "
            "'Deactivate a retailer binding relationship') "
            "ON CONFLICT (code) DO NOTHING"
        ))
        await db.flush()
        await _grant(ADMIN_ROLE, ("retailers:deactivate",))
    # S2B-I1: remove stale client:payments:create from retailer_operator
    await db.execute(text(
        f"DELETE FROM {role_perms_t} "
        f"WHERE role_id IN (SELECT id FROM {roles_t} WHERE name = :role) "
        f"AND permission_id IN (SELECT id FROM {perms_t} WHERE code = :old_code)"
    ), {"role": RETAILER_OPERATOR_ROLE, "old_code": "client:payments:create"})
    # S2B-I1: remove payments:confirm_declaration from ALL non-admin roles
    await db.execute(text(
        f"DELETE FROM {role_perms_t} "
        f"WHERE role_id IN (SELECT id FROM {roles_t} WHERE name != :admin_role) "
        f"AND permission_id IN (SELECT id FROM {perms_t} WHERE code = :confirm_code)"
    ), {"admin_role": ADMIN_ROLE, "confirm_code": "payments:confirm_declaration"})

    if await _table_exists(db, ts, "users"):
        await _ensure_index(
            db, ts, "ux_users_email_active",
            f'CREATE UNIQUE INDEX ux_users_email_active ON {users_t} (email) '
            "WHERE is_deleted IS FALSE",
            ("users", "(email)", "is_deleted IS FALSE"),
        )

    print(f"[reconcile] {ts}: ensured DC-12R1-S1 retailer_operator RBAC + email index")


async def _reconcile_s2b_i1(db, ts: str) -> None:
    """DC-12R1-S3-S2B-I1: ensure payment_declarations, receipt_sequences,
    receipt_number column/index, and transaction_id VARCHAR(128)."""
    from sqlalchemy import text

    payments_t = f'"{ts}".payments'
    orders_t = f'"{ts}".orders'
    decl_t = f'"{ts}".payment_declarations'
    rs_t = f'"{ts}".receipt_sequences'

    # Ensure receipt_number column on payments
    has_receipt = (await db.execute(text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = :s AND table_name = 'payments' AND column_name = 'receipt_number'"
    ), {"s": ts})).first()
    if not has_receipt:
        await db.execute(text(f'ALTER TABLE {payments_t} ADD COLUMN receipt_number VARCHAR(32)'))

    # Ensure partial unique index on receipt_number
    await _ensure_index(
        db, ts, "ux_payments_receipt_number",
        f'CREATE UNIQUE INDEX ux_payments_receipt_number ON {payments_t} (receipt_number) '
        "WHERE receipt_number IS NOT NULL",
        ("payments", "(receipt_number)", "receipt_number IS NOT NULL"),
    )

    # Widen transaction_id to VARCHAR(128) if still VARCHAR(64)
    ti_type = (await db.execute(text(
        "SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_schema = :s AND table_name = 'payments' AND column_name = 'transaction_id'"
    ), {"s": ts})).scalar()
    if ti_type is not None and ti_type < 128:
        await db.execute(text(f'ALTER TABLE {payments_t} ALTER COLUMN transaction_id TYPE VARCHAR(128)'))

    # Create payment_declarations table
    await db.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {decl_t} (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL REFERENCES {orders_t}(id) ON DELETE RESTRICT,
            retailer_id UUID NOT NULL,
            wholesaler_id UUID NOT NULL,
            declared_amount NUMERIC(12,2) NOT NULL,
            method VARCHAR(16) NOT NULL,
            transfer_reference VARCHAR(128),
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            idempotency_key VARCHAR(64) NOT NULL,
            submitted_by UUID NOT NULL,
            submitted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            confirmed_by UUID,
            confirmed_at TIMESTAMPTZ,
            confirmation_payment_id UUID REFERENCES {payments_t}(id) ON DELETE RESTRICT,
            rejected_by UUID,
            rejected_at TIMESTAMPTZ,
            reason VARCHAR(256),
            CONSTRAINT ck_payment_declarations_method CHECK (method IN ('cash', 'transfer')),
            CONSTRAINT ck_payment_declarations_status CHECK (status IN ('pending', 'confirmed', 'rejected')),
            CONSTRAINT ck_payment_declarations_amount_positive CHECK (declared_amount > 0)
        )
    """))
    await _ensure_index(
        db, ts, "ux_payment_declarations_retailer_idem",
        f'CREATE UNIQUE INDEX ux_payment_declarations_retailer_idem ON {decl_t} (retailer_id, idempotency_key)',
        ("payment_declarations", "(retailer_id, idempotency_key)"),
    )
    await _ensure_index(
        db, ts, "ix_payment_declarations_retailer_status",
        f'CREATE INDEX ix_payment_declarations_retailer_status ON {decl_t} (retailer_id, status)',
        ("payment_declarations", "(retailer_id, status)"),
    )
    await _ensure_index(
        db, ts, "ix_payment_declarations_wholesaler_status",
        f'CREATE INDEX ix_payment_declarations_wholesaler_status ON {decl_t} (wholesaler_id, status)',
        ("payment_declarations", "(wholesaler_id, status)"),
    )

    # Create receipt_sequences table
    await db.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {rs_t} (
            business_date CHAR(8) PRIMARY KEY,
            next_seq INTEGER NOT NULL DEFAULT 1
        )
    """))

    print(f"[reconcile] {ts}: ensured DC-12R1-S3-S2B-I1 payment_declarations + receipt_sequences + receipt_number")


# ---------------------------------------------------------------------------
# R2 C5/C7: per-order credit hold contract (039-isomorphic, self-contained).
# The DDL text below is a byte-for-byte sibling of the frozen 039 DDL; the
# two files MUST NOT import each other — catalog parity is proven by test.
# Bootstrap NEVER backfills or rewrites lifecycle rows: migration 039 owns
# synthesis; bootstrap only creates the (empty) table for fresh tenants and
# verifies the contract + the four-way identity for already-migrated ones.
# ---------------------------------------------------------------------------

def _normalize_definition(definition: str) -> str:
    return " ".join(str(definition).upper().split())


HOLD_TABLE_COLUMNS = {
    "id": {"data_type": "uuid", "is_nullable": False, "column_default": "gen_random_uuid()"},
    "order_id": {"data_type": "uuid", "is_nullable": False, "column_default": None},
    "amount": {
        "data_type": "numeric", "is_nullable": False, "column_default": None,
        "numeric_precision": 12, "numeric_scale": 2},
    "remaining_amount": {
        "data_type": "numeric", "is_nullable": False, "column_default": None,
        "numeric_precision": 12, "numeric_scale": 2},
    "status": {
        "data_type": "character varying", "is_nullable": False,
        "column_default": "'active'::character varying",
        "character_maximum_length": 16},
    "created_at": {
        "data_type": "timestamp with time zone", "is_nullable": False,
        "column_default": "now()"},
    "updated_at": {
        "data_type": "timestamp with time zone", "is_nullable": False,
        "column_default": "now()"},
    "created_by": {"data_type": "uuid", "is_nullable": True, "column_default": None},
    "updated_by": {"data_type": "uuid", "is_nullable": True, "column_default": None},
}
# Exact pg_get_constraintdef output of the frozen DDL (schema placeholder
# normalized), verified against a real PG16 render of the 039 DDL. The PK
# constraint is part of the frozen contract: the comparison is a FULL SET
# comparison, so a table whose primary key was dropped or replaced is drift.
HOLD_TABLE_CONSTRAINTS = {
    "order_credit_holds_pkey": "PRIMARY KEY (ID)",
    "uq_order_credit_holds_order_id": "UNIQUE (ORDER_ID)",
    "ck_order_credit_holds_status": (
        "CHECK (STATUS::TEXT = ANY (ARRAY['ACTIVE'::CHARACTER VARYING, "
        "'RELEASED'::CHARACTER VARYING, 'SETTLED'::CHARACTER VARYING, "
        "'CONVERTED'::CHARACTER VARYING]::TEXT[]))"),
    "ck_order_credit_holds_amount_positive": "CHECK (AMOUNT > 0::NUMERIC)",
    "ck_order_credit_holds_remaining_cap": "CHECK (REMAINING_AMOUNT <= AMOUNT)",
    "ck_order_credit_holds_lifecycle_shape": (
        "CHECK (STATUS::TEXT = 'ACTIVE'::TEXT AND REMAINING_AMOUNT > 0::NUMERIC "
        "OR (STATUS::TEXT = ANY (ARRAY['RELEASED'::CHARACTER VARYING, "
        "'SETTLED'::CHARACTER VARYING, 'CONVERTED'::CHARACTER VARYING]::TEXT[])) "
        "AND REMAINING_AMOUNT = 0::NUMERIC)"),
    "fk_order_credit_holds_order": (
        "FOREIGN KEY (ORDER_ID) REFERENCES SCHEMA.ORDERS(ID) ON DELETE RESTRICT"),
}
# Full index set including the PK and UNIQUE auto-indexes PostgreSQL
# creates for the table constraints above — a conforming table produces
# exactly these three entries and nothing else.
HOLD_TABLE_INDEXES = {
    "order_credit_holds_pkey": (
        "CREATE UNIQUE INDEX ORDER_CREDIT_HOLDS_PKEY ON "
        "SCHEMA.ORDER_CREDIT_HOLDS USING BTREE (ID)"),
    "uq_order_credit_holds_order_id": (
        "CREATE UNIQUE INDEX UQ_ORDER_CREDIT_HOLDS_ORDER_ID ON "
        "SCHEMA.ORDER_CREDIT_HOLDS USING BTREE (ORDER_ID)"),
    "ix_order_credit_holds_active": (
        "CREATE INDEX IX_ORDER_CREDIT_HOLDS_ACTIVE ON "
        "SCHEMA.ORDER_CREDIT_HOLDS USING BTREE (ORDER_ID) "
        "WHERE ((STATUS)::TEXT = 'ACTIVE'::TEXT)"),
}

HOLD_TABLE_DDL = """
        CREATE TABLE IF NOT EXISTS {ts}.order_credit_holds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL
                CONSTRAINT fk_order_credit_holds_order
                REFERENCES {ts}.orders(id) ON DELETE RESTRICT,
            amount NUMERIC(12, 2) NOT NULL,
            remaining_amount NUMERIC(12, 2) NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            created_by UUID,
            updated_by UUID,
            CONSTRAINT uq_order_credit_holds_order_id UNIQUE (order_id),
            CONSTRAINT ck_order_credit_holds_status CHECK (
                status IN ('active', 'released', 'settled', 'converted')),
            CONSTRAINT ck_order_credit_holds_amount_positive CHECK (
                amount > 0),
            CONSTRAINT ck_order_credit_holds_remaining_cap CHECK (
                remaining_amount <= amount),
            CONSTRAINT ck_order_credit_holds_lifecycle_shape CHECK (
                (status = 'active' AND remaining_amount > 0)
                OR (status IN ('released', 'settled', 'converted')
                    AND remaining_amount = 0))
        )
"""
HOLD_ACTIVE_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS ix_order_credit_holds_active "
    "ON {ts}.order_credit_holds (order_id) WHERE status = 'active'"
)


async def _reconcile_credit_holds(db, ts: str) -> None:
    """Fresh tenants (NO business data): create the empty lifecycle table.
    Existing tenants: validate the frozen contract, the per-order history
    and hold legality, the registration-bound wholesaler attribution and
    the reverse binding coverage, then verify the four-way identity; NEVER
    regenerate, delete, or rewrite lifecycle rows."""
    from sqlalchemy import text

    if not await _table_exists(db, ts, "order_credit_holds"):
        # E1R1/F1: a missing lifecycle table is legal ONLY for a schema
        # with no human business data. A populated schema without the
        # table is a broken or partially-migrated tenant — fail closed
        # with ZERO DDL (an empty lifecycle must never be created over
        # existing history).
        populated = int((await db.execute(text(
            f'SELECT (SELECT COUNT(*) FROM "{ts}".orders) + '
            f'(SELECT COUNT(*) FROM "{ts}".payments)'))).scalar() or 0)
        if populated:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts} carries business history "
                f"({populated} order/payment row(s)) but has no "
                "order_credit_holds table — a populated tenant cannot be "
                "treated as fresh; zero DDL was performed (restore the "
                "lifecycle table from the authoritative history or re-run "
                "migration 039)")
        await db.execute(text(HOLD_TABLE_DDL.format(ts=f'"{ts}"')))
        await db.execute(text(HOLD_ACTIVE_INDEX_DDL.format(ts=f'"{ts}"')))
        print(f"[reconcile] {ts}: created empty order_credit_holds (fresh)")
        return

    # R2-R1 C5 + SR1: FULL SET catalog validation — the live catalog must
    # equal the frozen contract exactly. Names alone cannot detect a
    # same-named but wrong object, and a definition-only check cannot see
    # an EXTRA object; both directions are compared (columns, constraints
    # and indexes including the PK and UNIQUE auto-indexes), and every
    # missing, extra or mismatched object fails closed.
    column_rows = (await db.execute(
        text(
            "SELECT column_name, data_type, is_nullable, column_default, "
            "       numeric_precision, numeric_scale, "
            "       character_maximum_length, udt_name "
            "FROM information_schema.columns "
            "WHERE table_schema = :s AND table_name = 'order_credit_holds'"
        ), {"s": ts})).mappings()
    actual_columns = {r["column_name"]: dict(r) for r in column_rows}
    missing_columns = set(HOLD_TABLE_COLUMNS) - set(actual_columns)
    extra_columns = set(actual_columns) - set(HOLD_TABLE_COLUMNS)
    wrong_columns: dict[str, str] = {}
    for name, expected in HOLD_TABLE_COLUMNS.items():
        actual = actual_columns.get(name)
        if actual is None:
            continue
        if _catalog_code(actual["data_type"]) != _catalog_code(expected["data_type"]):
            wrong_columns[name] = (
                f"type {actual['data_type']} != {expected['data_type']}")
        elif bool(actual["is_nullable"] == "YES") != bool(expected["is_nullable"]):
            wrong_columns[name] = (
                f"nullability {actual['is_nullable']} != "
                f"{'YES' if expected['is_nullable'] else 'NO'}")
        elif _catalog_code(actual["column_default"] or "") != _catalog_code(expected["column_default"] or ""):
            wrong_columns[name] = (
                f"default {actual['column_default']!r} != "
                f"{expected['column_default']!r}")
        elif (expected.get("numeric_precision") is not None
              and (int(actual["numeric_precision"] or 0) != expected["numeric_precision"]
                   or int(actual["numeric_scale"] or 0) != expected["numeric_scale"])):
            wrong_columns[name] = (
                f"precision {actual['numeric_precision']},{actual['numeric_scale']} "
                f"!= {expected['numeric_precision']},{expected['numeric_scale']}")
        elif (expected.get("character_maximum_length") is not None
              and int(actual["character_maximum_length"] or 0)
              != expected["character_maximum_length"]):
            wrong_columns[name] = (
                f"length {actual['character_maximum_length']} != "
                f"{expected['character_maximum_length']}")
    if missing_columns or extra_columns or wrong_columns:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts}.order_credit_holds column contract "
            f"drift (missing={sorted(missing_columns)}, "
            f"extra={sorted(extra_columns)}, wrong={wrong_columns})")

    constraint_rows = (await db.execute(
        text(
            "SELECT c.conname, c.contype, "
            "       pg_get_constraintdef(c.oid, true) AS definition "
            "FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = :s AND t.relname = 'order_credit_holds'"
        ), {"s": ts})).mappings()
    actual_constraints: dict[str, str] = {}
    for row in constraint_rows:
        # PG omits the schema qualifier for same-schema FK targets, so the
        # comparison is schema-qualification-insensitive on both sides.
        actual_constraints[_catalog_code(row["conname"])] = (
            _normalize_definition(
                _catalog_code(row["definition"]).replace(ts, "SCHEMA"))
            .replace("SCHEMA.", ""))
    for name, expected in HOLD_TABLE_CONSTRAINTS.items():
        actual = actual_constraints.get(name)
        if actual is None:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts}.order_credit_holds is missing "
                f"constraint {name}")
        expected_normalized = _normalize_definition(expected).replace(
            "SCHEMA.", "")
        if actual != expected_normalized:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts}.order_credit_holds constraint "
                f"{name} has a wrong definition: {actual!r} != "
                f"{expected_normalized!r}")
    extra_constraints = sorted(
        set(actual_constraints) - set(HOLD_TABLE_CONSTRAINTS))
    if extra_constraints:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts}.order_credit_holds carries "
            f"constraint(s) outside the frozen contract: {extra_constraints} "
            "(the catalog must equal the contract exactly)")
    index_rows = (await db.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = :s AND tablename = 'order_credit_holds'"
        ), {"s": ts})).mappings()
    actual_indexes = {
        _catalog_code(r["indexname"]): _normalize_definition(
            _catalog_code(r["indexdef"]).replace(ts, "SCHEMA"))
        for r in index_rows
    }
    for name, expected in HOLD_TABLE_INDEXES.items():
        actual = actual_indexes.get(name)
        if actual is None:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts}.order_credit_holds is missing "
                f"index {name}")
        if actual != _normalize_definition(expected):
            raise RuntimeError(
                f"Bootstrap reconcile: {ts}.order_credit_holds index {name} "
                f"has a wrong definition: {actual!r} != "
                f"{_normalize_definition(expected)!r}")
    extra_indexes = sorted(set(actual_indexes) - set(HOLD_TABLE_INDEXES))
    if extra_indexes:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts}.order_credit_holds carries "
            f"index(es) outside the frozen contract: {extra_indexes} "
            "(the catalog must equal the contract exactly — the expected "
            "set already includes the PK and UNIQUE auto-indexes)")

    # E1/F1: per-order effective-history legality BEFORE any aggregate use.
    # Aggregate identity alone cannot prove history legal: a payment
    # attributed to ANOTHER retailer, or a hold snapshot inconsistent with
    # the order's own lifecycle, can still sum to the "right" totals. These
    # gates mirror the frozen 039 preflight contract (invalid effective
    # payment rows, duplicate credit sales, the C3 lifecycle state matrix)
    # plus the per-order hold lifecycle contract. Read-only and fail-closed:
    # bootstrap never repairs, backfills or rewrites an existing lifecycle
    # to make validation pass; a soft-deleted row is not effective history,
    # and a brand-new tenant's empty history is the legal positive control.
    bad_payment = (await db.execute(text(f"""
        SELECT p.id::text
          FROM "{ts}".payments p
          LEFT JOIN "{ts}".orders o ON o.id = p.order_id
         WHERE p.is_deleted IS FALSE
           AND (
               p.amount IS NULL OR p.amount <= 0
               OR p.amount IN ('NaN'::numeric, 'Infinity'::numeric,
                               '-Infinity'::numeric)
               OR p.method IS NULL
               OR p.method NOT IN ('cash', 'transfer', 'credit')
               OR p.status IS NULL
               OR p.status NOT IN ('pending', 'completed')
               OR o.id IS NULL OR o.is_deleted IS TRUE
               OR p.retailer_id IS DISTINCT FROM o.retailer_id
           )
         LIMIT 1
    """))).scalar()
    if bad_payment is not None:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts} effective payment {bad_payment} is "
            "illegal history (zero/negative/non-finite amount, unknown "
            "method or status, orphaned, or retailer-mismatched — totals "
            "cannot legalize attribution)")

    duplicate_credit = (await db.execute(text(f"""
        WITH effective_payments AS (
            SELECT p.order_id,
                   COUNT(*) FILTER (WHERE p.method = 'credit') AS credit_rows
              FROM "{ts}".payments p
             WHERE p.is_deleted IS FALSE
             GROUP BY p.order_id
        )
        SELECT order_id::text
          FROM effective_payments
         WHERE credit_rows > 1
         LIMIT 1
    """))).scalar()
    if duplicate_credit is not None:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts} order {duplicate_credit} carries "
            "duplicate effective credit sales (a split credit history is "
            "rejected even when the totals agree)")

    matrix_offender = (await db.execute(text(f"""
        WITH effective_payments AS (
            SELECT p.order_id,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method IN ('cash', 'transfer')), 0) AS cash_total,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method = 'credit'), 0) AS credit_total
              FROM "{ts}".payments p
             WHERE p.is_deleted IS FALSE
             GROUP BY p.order_id
        ),
        classified AS (
            SELECT o.id, o.status::text AS status, o.total_amount,
                   COALESCE(e.cash_total, 0) AS cash_total,
                   COALESCE(e.credit_total, 0) AS credit_total
              FROM "{ts}".orders o
              LEFT JOIN effective_payments e ON e.order_id = o.id
             WHERE o.is_deleted IS FALSE
        )
        SELECT id::text
          FROM classified
         WHERE (status = ANY(ARRAY['confirmed', 'partially_paid',
                                   'paid', 'fulfilled', 'returned'])
                AND total_amount <= 0)
            OR (status = 'confirmed'
                AND (cash_total <> 0 OR credit_total <> 0))
            OR (status = 'partially_paid'
                AND (credit_total <> 0
                     OR cash_total <= 0 OR cash_total >= total_amount))
            OR (status = ANY(ARRAY['paid', 'fulfilled', 'returned'])
                AND credit_total > 0
                AND (credit_total <> total_amount
                     OR cash_total < 0 OR cash_total > credit_total))
            OR (status = ANY(ARRAY['paid', 'fulfilled', 'returned'])
                AND credit_total = 0
                AND cash_total <> total_amount)
            OR (status = ANY(ARRAY['draft', 'cancelled', 'voided'])
                AND (cash_total <> 0 OR credit_total <> 0))
         LIMIT 1
    """))).scalar()
    if matrix_offender is not None:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts} order {matrix_offender} does not "
            "fit the frozen lifecycle state matrix (per-order history is "
            "rejected, never repaired)")

    hold_offender = (await db.execute(text(f"""
        WITH effective_payments AS (
            SELECT p.order_id,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method IN ('cash', 'transfer')), 0) AS cash_total,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method = 'credit'), 0) AS credit_total
              FROM "{ts}".payments p
             WHERE p.is_deleted IS FALSE
             GROUP BY p.order_id
        ),
        expected AS (
            SELECT o.id::text AS order_id,
                   o.status::text AS status,
                   o.total_amount,
                   CASE WHEN COALESCE(e.credit_total, 0) > 0
                        THEN 'converted'
                        WHEN o.status::text IN ('confirmed', 'partially_paid')
                            THEN 'active'
                        ELSE 'settled' END AS want_status,
                   CASE WHEN o.status::text IN ('confirmed', 'partially_paid')
                             AND COALESCE(e.credit_total, 0) = 0
                        THEN o.total_amount - COALESCE(e.cash_total, 0)
                        ELSE 0 END AS want_remaining
              FROM "{ts}".orders o
              LEFT JOIN effective_payments e ON e.order_id = o.id
             WHERE o.is_deleted IS FALSE
        ),
        actual AS (
            SELECT h.order_id::text AS order_id,
                   h.amount, h.remaining_amount, h.status::text AS status
              FROM "{ts}".order_credit_holds h
        )
        SELECT e.order_id
          FROM expected e
          LEFT JOIN actual a ON a.order_id = e.order_id
         WHERE (
               e.status IN ('confirmed', 'partially_paid', 'paid',
                            'fulfilled', 'returned')
               AND (a.order_id IS NULL
                    OR a.status <> e.want_status
                    OR a.remaining_amount <> e.want_remaining
                    OR a.amount <> e.total_amount))
            OR (e.status = 'draft' AND a.order_id IS NOT NULL)
            OR (e.status IN ('cancelled', 'voided')
                AND a.order_id IS NOT NULL
                AND NOT (a.status = 'released'
                         AND a.remaining_amount = 0
                         AND a.amount = e.total_amount))
         LIMIT 1
    """))).scalar()
    if hold_offender is not None:
        raise RuntimeError(
            f"Bootstrap reconcile: {ts} order {hold_offender} carries a "
            "credit-hold lifecycle row inconsistent with the order's own "
            "history and state (snapshot amount/remaining/status must "
            "match the per-order contract exactly)")

    # E1R1/F1: bind the schema to its AUTHORITATIVE wholesaler. The trust
    # anchor is the live tenant registration — the same one migration 039
    # resolves — and the registered schema name MUST equal the
    # wholesaler-derived name (t_ + wholesaler UUID hex, no dashes), the
    # identity 039 enforces. Attribution is required whenever the schema
    # retains ANY business history — soft-deleted orders and their
    # payments remain retained accounting history, so a live-order count
    # alone must not gate this. Cross-wholesaler orders, payments and
    # bindings that are self-consistent must not slide through on totals
    # alone. An entirely empty schema needs no attribution.
    ws: str | None = None
    retained_history = int((await db.execute(text(
        f'SELECT (SELECT COUNT(*) FROM "{ts}".orders) + '
        f'(SELECT COUNT(*) FROM "{ts}".payments)'))).scalar() or 0)
    if retained_history:
        ws = (await db.execute(text(
            "SELECT w.id::text "
            "FROM public.tenant_registrations tr "
            "JOIN public.wholesalers w ON w.id = tr.wholesaler_id "
            "WHERE tr.tenant_schema = :s AND tr.is_deleted IS FALSE "
            "  AND w.is_deleted IS FALSE "
            "  AND tr.status = ANY(ARRAY['pending_email_verification', "
            "                        'email_verified', 'provisioning', "
            "                        'active', 'failed']) "
            "  AND w.status IN ('active', 'provisioning') "
            "LIMIT 1"), {"s": ts})).scalar()
        if ws is None:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts} carries retained business "
                "history but has no live tenant registration to attribute "
                "a wholesaler — unattributable data is rejected, never "
                "aggregated")
        if ts != f"t_{ws.replace('-', '')}":
            raise RuntimeError(
                f"Bootstrap reconcile: {ts} is registered to wholesaler "
                f"{ws} but is not the wholesaler-derived schema name "
                f"(t_ + wholesaler UUID hex, no dashes) — a non-canonical "
                "schema mapping is rejected, never aggregated")
        foreign_order = (await db.execute(text(
            f'SELECT id::text FROM "{ts}".orders '
            "WHERE wholesaler_id::text <> :ws "
            "LIMIT 1"), {"ws": ws})).scalar()
        if foreign_order is not None:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts} order {foreign_order} belongs "
                f"to a wholesaler other than the live registration "
                f"({ws}) — cross-wholesaler data is rejected, never "
                "aggregated")

        # E1R1/F1: reverse binding coverage. The four-way drift query
        # starts FROM existing bindings, so a COMPLETELY MISSING binding
        # row would compare nothing and read as zero drift. Mirror the
        # 039 preflight: every retailer holding an ACTIVE hold or net
        # credit exposure under the attributed wholesaler must have a
        # live binding.
        binding_gap = (await db.execute(text(f"""
            WITH effective_payments AS (
                SELECT p.order_id,
                       COALESCE(SUM(p.amount) FILTER (
                           WHERE p.method = 'credit'), 0) AS credit_total
                  FROM "{ts}".payments p
                 WHERE p.is_deleted IS FALSE
                 GROUP BY p.order_id
            ),
            exposed AS (
                SELECT DISTINCT o.retailer_id::text AS retailer_id
                  FROM "{ts}".orders o
                  LEFT JOIN effective_payments e ON e.order_id = o.id
                 WHERE o.is_deleted IS FALSE
                   AND o.wholesaler_id::text = :ws
                   AND (o.status::text IN ('confirmed', 'partially_paid')
                        OR COALESCE(e.credit_total, 0) > 0)
            )
            SELECT retailer_id
              FROM exposed
             WHERE NOT EXISTS (
                   SELECT 1
                     FROM public.wholesaler_retailer_bindings wrb
                    WHERE wrb.retailer_id::text = exposed.retailer_id
                      AND wrb.wholesaler_id::text = :ws
                      AND wrb.is_deleted IS FALSE)
             LIMIT 1
        """), {"ws": ws})).scalar()
        if binding_gap is not None:
            raise RuntimeError(
                f"Bootstrap reconcile: {ts} retailer {binding_gap} holds "
                f"active credit exposure under wholesaler {ws} but has no "
                "live binding — a missing binding row is not zero drift")

    # Four-way identity verification (read-only; drift fails closed —
    # bootstrap never "repairs" a migrated tenant's financial state).
    drift = (await db.execute(text(f"""
        WITH effective_payments AS (
            SELECT p.order_id,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method IN ('cash', 'transfer')), 0) AS cash_total,
                   COALESCE(SUM(p.amount) FILTER (
                       WHERE p.method = 'credit'), 0) AS credit_total
            FROM "{ts}".payments p
            WHERE p.is_deleted IS FALSE
            GROUP BY p.order_id
        ),
        holds AS (
            SELECT o.retailer_id::text AS retailer_id,
                   SUM(h.remaining_amount) AS hold_total
            FROM "{ts}".order_credit_holds h
            JOIN "{ts}".orders o ON o.id = h.order_id
                AND o.is_deleted IS FALSE
            WHERE h.status = 'active'
            GROUP BY o.retailer_id
        ),
        exposure AS (
            SELECT o.retailer_id::text AS retailer_id,
                   SUM(e.credit_total - e.cash_total) AS exposure_total
            FROM "{ts}".orders o
            JOIN effective_payments e ON e.order_id = o.id
            WHERE o.is_deleted IS FALSE AND e.credit_total > 0
            GROUP BY o.retailer_id
        )
        SELECT COUNT(*)
        FROM public.wholesaler_retailer_bindings wrb
        LEFT JOIN holds h ON h.retailer_id = wrb.retailer_id::text
        LEFT JOIN exposure x ON x.retailer_id = wrb.retailer_id::text
        WHERE wrb.is_deleted IS FALSE
          AND wrb.wholesaler_id::text IN (
              SELECT DISTINCT o.wholesaler_id::text
              FROM "{ts}".orders o WHERE o.is_deleted IS FALSE)
          AND wrb.outstanding_balance
              <> (COALESCE(h.hold_total, 0)
                  + COALESCE(x.exposure_total, 0))::numeric(12, 2)
    """))).scalar()
    if int(drift or 0):
        raise RuntimeError(
            f"Bootstrap reconcile: {ts} binding cache drift detected for "
            f"{int(drift)} binding(s) (cache != active holds + net credit "
            "exposure); bootstrap never repairs financial state — restore "
            "from the authoritative history or re-run migration 039.")
    print(f"[reconcile] {ts}: order_credit_holds contract verified")


async def _reconcile_catalog_identity(db, ts: str) -> None:
    """Bring pre-038 bootstrap-only tenants to the SKU-M1 schema contract."""
    from sqlalchemy import text

    q = f'"{ts}"'
    required_tables = (
        "skus",
        "orders",
        "order_items",
        "inventory_stocks",
        "inventory_movements",
        "inventory_reservations",
        "catalog_products",
    )
    for table in required_tables:
        if not await _table_exists(db, ts, table):
            raise RuntimeError(f"{ts}.{table} is required for catalog identity reconciliation")

    # Fail before changing identity or stock when existing inventory evidence
    # cannot be represented by one live stock row.
    unsafe_missing_stock = (await db.execute(text(f"""
        SELECT s.id
          FROM {q}.skus s
          LEFT JOIN {q}.inventory_stocks stock ON stock.sku_id = s.id
         WHERE s.is_deleted IS FALSE
           AND stock.id IS NULL
           AND (
               EXISTS (
                   SELECT 1 FROM {q}.inventory_movements movement
                    WHERE movement.sku_id = s.id AND movement.is_deleted IS FALSE
               ) OR EXISTS (
                   SELECT 1 FROM {q}.inventory_reservations reservation
                    WHERE reservation.sku_id = s.id AND reservation.is_deleted IS FALSE
               )
           )
         LIMIT 1
    """))).scalar()
    if unsafe_missing_stock is not None:
        raise RuntimeError(f"{ts}: active SKU has inventory evidence but no stock row")

    deleted_stock = (await db.execute(text(f"""
        SELECT s.id
          FROM {q}.skus s
          JOIN {q}.inventory_stocks stock ON stock.sku_id = s.id
         WHERE s.is_deleted IS FALSE AND stock.is_deleted IS TRUE
         LIMIT 1
    """))).scalar()
    if deleted_stock is not None:
        raise RuntimeError(f"{ts}: active SKU has only a soft-deleted stock row")

    await db.execute(text(f"""
        ALTER TABLE {q}.skus
            ADD COLUMN IF NOT EXISTS catalog_product_id UUID,
            ADD COLUMN IF NOT EXISTS package_quantity NUMERIC(12,3) NOT NULL DEFAULT 1.000
    """))
    await db.execute(text(f"""
        INSERT INTO {q}.catalog_products
            (id, name, description, category, is_active, created_at, updated_at,
             is_deleted, deleted_at, created_by, updated_by)
        SELECT id, name, description, category, is_active, created_at, updated_at,
               is_deleted, deleted_at, created_by, updated_by
          FROM {q}.skus
         WHERE catalog_product_id IS NULL
        ON CONFLICT (id) DO NOTHING
    """))
    await db.execute(text(f"""
        UPDATE {q}.skus sku
           SET catalog_product_id = sku.id
         WHERE sku.catalog_product_id IS NULL
           AND EXISTS (SELECT 1 FROM {q}.catalog_products product WHERE product.id = sku.id)
    """))
    unresolved_identity = (await db.execute(text(
        f"SELECT id FROM {q}.skus WHERE catalog_product_id IS NULL LIMIT 1"
    ))).scalar()
    if unresolved_identity is not None:
        raise RuntimeError(f"{ts}: existing SKU cannot be mapped by stable UUID")

    await db.execute(text(f"""
        ALTER TABLE {q}.skus ALTER COLUMN catalog_product_id SET NOT NULL
    """))
    await db.execute(text(f"""
        DO $$ BEGIN
            ALTER TABLE {q}.skus ADD CONSTRAINT fk_skus_catalog_product
                FOREIGN KEY (catalog_product_id) REFERENCES {q}.catalog_products(id) ON DELETE RESTRICT;
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    """))
    await db.execute(text(f"""
        DO $$ BEGIN
            ALTER TABLE {q}.skus ADD CONSTRAINT ck_skus_package_quantity_positive
                CHECK (package_quantity > 0);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    """))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_skus_catalog_product_id ON {q}.skus (catalog_product_id)"
    ))

    await db.execute(text(f"""
        INSERT INTO {q}.inventory_stocks (sku_id)
        SELECT sku.id
          FROM {q}.skus sku
          LEFT JOIN {q}.inventory_stocks stock ON stock.sku_id = sku.id
         WHERE sku.is_deleted IS FALSE AND stock.id IS NULL
    """))

    await db.execute(text(f"""
        ALTER TABLE {q}.order_items
            ADD COLUMN IF NOT EXISTS sellable_unit_id UUID,
            ADD COLUMN IF NOT EXISTS identity_status VARCHAR(32) NOT NULL DEFAULT 'legacy',
            ADD COLUMN IF NOT EXISTS unit_snapshot VARCHAR(32)
    """))
    await db.execute(text(f"""
        WITH reservation_proof AS (
            SELECT order_item_id, min(sku_id::text)::uuid AS sku_id
              FROM {q}.inventory_reservations
             WHERE is_deleted IS FALSE
             GROUP BY order_item_id
            HAVING count(DISTINCT sku_id) = 1
        )
        UPDATE {q}.order_items item
           SET sellable_unit_id = proof.sku_id,
               identity_status = 'linked_legacy'
          FROM reservation_proof proof
          JOIN {q}.skus sku ON sku.id = proof.sku_id
         WHERE item.id = proof.order_item_id
           AND item.sellable_unit_id IS NULL
           AND item.identity_status = 'legacy'
    """))
    await db.execute(text(f"""
        DO $$ BEGIN
            ALTER TABLE {q}.order_items ADD CONSTRAINT fk_order_items_sellable_unit
                FOREIGN KEY (sellable_unit_id) REFERENCES {q}.skus(id) ON DELETE RESTRICT;
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    """))
    await db.execute(text(f"""
        DO $$ BEGIN
            ALTER TABLE {q}.order_items ADD CONSTRAINT ck_order_items_identity_status
                CHECK (identity_status IN ('legacy', 'linked_legacy', 'stable'));
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    """))
    await db.execute(text(f"""
        DO $$ BEGIN
            ALTER TABLE {q}.order_items ADD CONSTRAINT ck_order_items_identity_shape CHECK (
                (identity_status = 'legacy' AND sellable_unit_id IS NULL) OR
                (identity_status = 'linked_legacy' AND sellable_unit_id IS NOT NULL) OR
                (identity_status = 'stable' AND sellable_unit_id IS NOT NULL AND unit_snapshot IS NOT NULL)
            );
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    """))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_order_items_sellable_unit_id ON {q}.order_items (sellable_unit_id)"
    ))


async def _require_alembic_revision(db, required_revision: str) -> str:
    """C5: bootstrap runs ONLY after `alembic upgrade head`. The current
    public.alembic_version must be EXACTLY the required revision (the sole
    head); anything else — older, newer, multi-row, or a missing version
    table — is refused BEFORE any tenant object is created. bootstrap-first
    deployment is not supported."""
    from sqlalchemy import text

    rows = (await db.execute(
        text("SELECT version_num FROM public.alembic_version")
    )).fetchall()
    versions = [str(r[0]) for r in rows]
    if versions != [required_revision]:
        raise RuntimeError(
            "bootstrap-first is not supported: run `alembic upgrade head` "
            f"before bootstrapping tenant schemas (database is at "
            f"{versions!r}, requires exactly [{required_revision!r}])")
    return required_revision


S1_COLUMN_TYPES = {
    'skus': {'base_price': 'numeric(12,2)', 'pricing_revision': 'integer',
             'display_label': 'character varying(32)'},
    'orders': {'country_snapshot': 'character varying(2)', 'currency_snapshot': 'character varying(3)',
               'registration_snapshot_id': 'uuid', 'creation_operation': 'character varying(32)',
               'creation_key_digest': 'character varying(64)', 'creation_fingerprint': 'character varying(64)',
               'quote_seen': 'jsonb', 'quote_resolved': 'jsonb', 'replaces_order_id': 'uuid'},
    'order_items': {'package_quantity_snapshot': 'numeric(12,3)',
                    'display_label_snapshot': 'character varying(32)'},
}

S1_CONSTRAINT_DEFINITIONS = {
    'ck_skus_base_price_positive': 'CHECK (((base_price IS NULL) OR (base_price > (0)::numeric)))',
    'ck_skus_pricing_revision': 'CHECK ((pricing_revision >= 0))',
    'ck_orders_s1_currency': "CHECK (((currency_snapshot IS NULL) OR ((currency_snapshot)::text = ANY ((ARRAY['KES'::character varying, 'UGX'::character varying])::text[]))))",
    'ck_orders_creation_intent': 'CHECK ((((creation_key_digest IS NULL) AND (creation_fingerprint IS NULL) AND (creation_operation IS NULL)) OR ((creation_key_digest IS NOT NULL) AND (creation_fingerprint IS NOT NULL) AND (creation_operation IS NOT NULL) AND (created_by IS NOT NULL) AND (currency_snapshot IS NOT NULL))))',
    'orders_replaces_order_id_fkey': 'FOREIGN KEY (replaces_order_id) REFERENCES orders(id) ON DELETE RESTRICT',
}


async def _assert_s1_pricing_contract(db, ts: str) -> None:
    """Read-only S1 types and durable intent/price constraint checks."""
    from sqlalchemy import text
    rows = (await db.execute(text(
        'SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod) AS typ, '
        'a.attnotnull,pg_get_expr(d.adbin,d.adrelid) AS default_value '
        'FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid '
        'JOIN pg_namespace n ON n.oid=c.relnamespace '
        'LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum '
        'WHERE n.nspname=:s AND a.attnum>0 AND NOT a.attisdropped'
    ), {'s': ts})).mappings().all()
    actual = {(r['relname'], r['attname']): r['typ'] for r in rows}
    shapes = {(r['relname'], r['attname']): (r['attnotnull'], r['default_value']) for r in rows}
    for table, columns in S1_COLUMN_TYPES.items():
        for name, typ in columns.items():
            if actual.get((table, name)) != typ:
                raise RuntimeError('S1_SCHEMA_COLUMN_MISMATCH')
            expected_shape = (True, '0') if name == 'pricing_revision' else (False, None)
            if shapes[(table, name)] != expected_shape:
                raise RuntimeError('S1_SCHEMA_COLUMN_SHAPE_MISMATCH')
    constraints = {(table, name): definition for table, name, definition in
        (await db.execute(text(
            'SELECT t.relname,c.conname,pg_get_constraintdef(c.oid) FROM pg_constraint c '
            'JOIN pg_class t ON t.oid=c.conrelid '
            'JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname=:s'
        ), {'s': ts})).all()}
    for name, definition in S1_CONSTRAINT_DEFINITIONS.items():
        table = 'skus' if name.startswith('ck_skus_') else 'orders'
        observed = constraints.get((table, name), '').replace('"', '').replace(ts + '.', '')
        if observed != definition:
            raise RuntimeError('S1_SCHEMA_CONSTRAINT_MISMATCH')
    for name, columns, predicate in (
        ('ux_orders_creation_intent', ['wholesaler_id','retailer_id','created_by',
                                      'creation_operation','creation_key_digest'], 'creation_key_digest IS NOT NULL'),
        ('ux_orders_replacement', ['replaces_order_id'], 'replaces_order_id IS NOT NULL'),
    ):
        row = (await db.execute(text(
            'SELECT i.indisunique, i.indisvalid, pg_get_expr(i.indpred,i.indrelid) AS predicate, '
            'ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(num,ord) '
            'JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num ORDER BY k.ord) AS columns '
            'FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid '
            'JOIN pg_class t ON t.oid=i.indrelid '
            'JOIN pg_namespace n ON n.oid=c.relnamespace '
            'WHERE n.nspname=:s AND c.relname=:name AND t.relname=\'orders\' '
            'AND t.relnamespace=n.oid'
        ), {'s': ts, 'name': name})).mappings().one_or_none()
        if (row is None or not row['indisunique'] or not row['indisvalid']
                or row['columns'] != columns or (row['predicate'] or '').strip('()') != predicate):
            raise RuntimeError('S1_SCHEMA_INTENT_INDEX_MISMATCH')


async def _reconcile_s1_pricing(db, ts: str) -> None:
    """Fresh tenant DDL only; never repair a populated divergent 040 schema."""
    from sqlalchemy import text
    existing = (await db.execute(text(
        "SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:s "
        "AND c.relname='skus' AND a.attnum>0 AND NOT a.attisdropped"
    ), {'s': ts})).scalars().all()
    if 'base_price' in existing:
        await _assert_s1_pricing_contract(db, ts)
        return
    q = '"' + ts + '"'
    retained = (await db.execute(text(
        f'SELECT (SELECT count(*) FROM {q}.skus) + (SELECT count(*) FROM {q}.orders) '
        f'+ (SELECT count(*) FROM {q}.order_items)'))).scalar_one()
    if retained:
        raise RuntimeError('S1_POPULATED_SCHEMA_REQUIRES_MIGRATION')
    # Frozen independently from migration 040: no runtime/historical import.
    statements = (
        'ALTER TABLE {q}.skus ADD COLUMN base_price NUMERIC(12,2), ADD COLUMN pricing_revision INTEGER NOT NULL DEFAULT 0, ADD COLUMN display_label VARCHAR(32)',
        'ALTER TABLE {q}.skus ADD CONSTRAINT ck_skus_base_price_positive CHECK (base_price IS NULL OR base_price > 0), ADD CONSTRAINT ck_skus_pricing_revision CHECK (pricing_revision >= 0)',
        'ALTER TABLE {q}.orders ADD COLUMN country_snapshot VARCHAR(2), ADD COLUMN currency_snapshot VARCHAR(3), ADD COLUMN registration_snapshot_id UUID, ADD COLUMN creation_operation VARCHAR(32), ADD COLUMN creation_key_digest VARCHAR(64), ADD COLUMN creation_fingerprint VARCHAR(64), ADD COLUMN quote_seen JSONB, ADD COLUMN quote_resolved JSONB, ADD COLUMN replaces_order_id UUID REFERENCES {q}.orders(id) ON DELETE RESTRICT',
        "ALTER TABLE {q}.orders ADD CONSTRAINT ck_orders_s1_currency CHECK (currency_snapshot IS NULL OR currency_snapshot IN ('KES','UGX')), ADD CONSTRAINT ck_orders_creation_intent CHECK ((creation_key_digest IS NULL AND creation_fingerprint IS NULL AND creation_operation IS NULL) OR (creation_key_digest IS NOT NULL AND creation_fingerprint IS NOT NULL AND creation_operation IS NOT NULL AND created_by IS NOT NULL AND currency_snapshot IS NOT NULL))",
        'CREATE UNIQUE INDEX ux_orders_creation_intent ON {q}.orders (wholesaler_id, retailer_id, created_by, creation_operation, creation_key_digest) WHERE creation_key_digest IS NOT NULL',
        'CREATE UNIQUE INDEX ux_orders_replacement ON {q}.orders (replaces_order_id) WHERE replaces_order_id IS NOT NULL',
        'ALTER TABLE {q}.order_items ADD COLUMN package_quantity_snapshot NUMERIC(12,3), ADD COLUMN display_label_snapshot VARCHAR(32)',
    )
    for statement in statements:
        await db.execute(text(statement.format(q=q)))
    await _assert_s1_pricing_contract(db, ts)


async def _reconcile_product_images(db, ts: str) -> None:
    """Independently frozen 041 DDL; never repair a populated missing table."""
    from sqlalchemy import text

    q = '"' + ts + '"'
    exists = (await db.execute(text('SELECT to_regclass(:name)'),
                              {'name': ts + '.catalog_product_images'})).scalar()
    if exists is None:
        history = (await db.execute(text(
            f'SELECT (SELECT count(*) FROM {q}.orders) + (SELECT count(*) FROM {q}.payments)'))).scalar_one()
        if history:
            raise RuntimeError('IMAGE_POPULATED_SCHEMA_MISSING_TABLE')
        await db.execute(text(f'''CREATE TABLE {q}.catalog_product_images (
            product_id UUID CONSTRAINT catalog_product_images_pkey PRIMARY KEY,
            image_revision BIGINT NOT NULL CONSTRAINT ck_product_image_revision CHECK (image_revision >= 1),
            current_version UUID,
            variants JSONB,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT fk_product_image_product FOREIGN KEY (product_id) REFERENCES {q}.catalog_products(id) ON DELETE RESTRICT,
            CONSTRAINT ck_product_image_shape CHECK ((current_version IS NULL) = (variants IS NULL))
        )'''))
    columns = (await db.execute(text(
        'SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,pg_get_expr(d.adbin,d.adrelid) '
        'FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace '
        'LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum '
        "WHERE n.nspname=:s AND c.relname='catalog_product_images' AND a.attnum>0 AND NOT a.attisdropped"), {'s': ts})).all()
    expected = {
        ('product_id', 'uuid', True, None), ('image_revision', 'bigint', True, None),
        ('current_version', 'uuid', False, None), ('variants', 'jsonb', False, None),
        ('created_by', 'uuid', False, None), ('updated_by', 'uuid', False, None),
        ('created_at', 'timestamp with time zone', True, 'now()'),
        ('updated_at', 'timestamp with time zone', True, 'now()'),
    }
    if set(map(tuple, columns)) != expected:
        raise RuntimeError('IMAGE_CATALOG_COLUMNS_MISMATCH')
    constraints = (await db.execute(text(
        'SELECT c.conname,pg_get_constraintdef(c.oid) FROM pg_constraint c '
        'JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace '
        "WHERE n.nspname=:s AND t.relname='catalog_product_images'"), {'s': ts})).all()
    def normalize(value):
        return ''.join(value.replace('"', '').replace(ts + '.', '').split())
    actual = {(name, normalize(value)) for name, value in constraints}
    wanted = {
        ('catalog_product_images_pkey', normalize('PRIMARY KEY (product_id)')),
        ('fk_product_image_product', normalize('FOREIGN KEY (product_id) REFERENCES catalog_products(id) ON DELETE RESTRICT')),
        ('ck_product_image_revision', normalize('CHECK ((image_revision >= 1))')),
        ('ck_product_image_shape', normalize('CHECK (((current_version IS NULL) = (variants IS NULL)))')),
    }
    indexes = (await db.execute(text(
        "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=:s AND tablename='catalog_product_images'"), {'s': ts})).all()
    expected_index = 'CREATE UNIQUE INDEX catalog_product_images_pkey ON catalog_product_images USING btree (product_id)'
    if actual != wanted or {(name, normalize(value)) for name, value in indexes} != {('catalog_product_images_pkey', normalize(expected_index))}:
        raise RuntimeError('IMAGE_CATALOG_CONSTRAINTS_MISMATCH')


async def _reconcile_order_negotiations(db, ts: str) -> None:
    """Independent 042 contract; populated missing tables require migration."""
    from sqlalchemy import text

    q = '"' + ts + '"'
    exists = (await db.execute(text('SELECT to_regclass(:name)'),
                              {'name': ts + '.order_negotiation_proposals'})).scalar()
    if exists is None:
        history = (await db.execute(text(
            f'SELECT (SELECT count(*) FROM {q}.orders) + (SELECT count(*) FROM {q}.payments)'))).scalar_one()
        if history:
            raise RuntimeError('NEGOTIATION_POPULATED_SCHEMA_REQUIRES_MIGRATION')
        # Deliberately independent from migration/runtime modules.
        statements = (
            '''CREATE TABLE {q}.order_negotiation_proposals (
                id UUID CONSTRAINT order_negotiation_proposals_pkey PRIMARY KEY,
                source_order_id UUID NOT NULL CONSTRAINT fk_negotiation_source REFERENCES {q}.orders(id) ON DELETE RESTRICT,
                wholesaler_id UUID NOT NULL, retailer_id UUID NOT NULL, created_by UUID NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(), version INTEGER NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL, payload JSONB NOT NULL, digest VARCHAR(64) NOT NULL,
                status VARCHAR(16) NOT NULL, decided_by UUID, decided_at TIMESTAMPTZ,
                accepted_order_id UUID CONSTRAINT fk_negotiation_accepted REFERENCES {q}.orders(id) ON DELETE RESTRICT,
                accept_key_digest VARCHAR(64), accepted_intent_digest VARCHAR(64),
                CONSTRAINT uq_negotiation_source_version UNIQUE (source_order_id,version),
                CONSTRAINT uq_negotiation_accepted_order UNIQUE (accepted_order_id),
                CONSTRAINT ck_negotiation_version CHECK (version > 0),
                CONSTRAINT ck_negotiation_status CHECK (status IN ('pending','accepted','rejected','withdrawn')),
                CONSTRAINT ck_negotiation_decision_shape CHECK (
                    (status='pending' AND decided_by IS NULL AND decided_at IS NULL AND accepted_order_id IS NULL
                        AND accept_key_digest IS NULL AND accepted_intent_digest IS NULL) OR
                    (status IN ('rejected','withdrawn') AND decided_by IS NOT NULL AND decided_at IS NOT NULL
                        AND accepted_order_id IS NULL AND accept_key_digest IS NULL AND accepted_intent_digest IS NULL) OR
                    (status='accepted' AND decided_by IS NOT NULL AND decided_at IS NOT NULL AND accepted_order_id IS NOT NULL
                        AND accept_key_digest IS NOT NULL AND accepted_intent_digest IS NOT NULL))
            )''',
            "CREATE UNIQUE INDEX ux_negotiation_pending_source ON {q}.order_negotiation_proposals (source_order_id) WHERE status='pending'",
            'CREATE UNIQUE INDEX ux_negotiation_accept_key ON {q}.order_negotiation_proposals (wholesaler_id,retailer_id,decided_by,accept_key_digest) WHERE accept_key_digest IS NOT NULL',
            '''CREATE FUNCTION {q}.prevent_negotiation_rewrite() RETURNS trigger
            LANGUAGE plpgsql SET search_path=pg_catalog AS $s3$
            BEGIN
                IF TG_OP='DELETE' THEN
                    RAISE EXCEPTION 'NEGOTIATION_HISTORY_IMMUTABLE';
                END IF;
                IF OLD.status <> 'pending' OR NEW.status='pending' OR
                    ROW(NEW.id,NEW.source_order_id,NEW.wholesaler_id,NEW.retailer_id,NEW.created_by,
                        NEW.created_at,NEW.version,NEW.expires_at,NEW.payload,NEW.digest) IS DISTINCT FROM
                    ROW(OLD.id,OLD.source_order_id,OLD.wholesaler_id,OLD.retailer_id,OLD.created_by,
                        OLD.created_at,OLD.version,OLD.expires_at,OLD.payload,OLD.digest) THEN
                    RAISE EXCEPTION 'NEGOTIATION_HISTORY_IMMUTABLE';
                END IF;
                RETURN NEW;
            END;
            $s3$''',
            '''CREATE TRIGGER negotiation_history_immutable BEFORE UPDATE OR DELETE
               ON {q}.order_negotiation_proposals FOR EACH ROW EXECUTE FUNCTION {q}.prevent_negotiation_rewrite()''',
        )
        for statement in statements:
            await db.execute(text(statement.format(q=q)))
    owner = (await db.execute(text(
        'SELECT c.relkind::text,pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace '
        "WHERE n.nspname=:s AND c.relname='order_negotiation_proposals'"), {'s': ts})).one()
    if tuple(owner) != ('r', 'mpango_app'):
        raise RuntimeError('NEGOTIATION_CATALOG_OWNER_MISMATCH')
    columns = (await db.execute(text(
        'SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,pg_get_expr(d.adbin,d.adrelid) '
        'FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace '
        'LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum '
        "WHERE n.nspname=:s AND c.relname='order_negotiation_proposals' AND a.attnum>0 AND NOT a.attisdropped"), {'s': ts})).all()
    expected = {
        ('id', 'uuid', True, None), ('source_order_id', 'uuid', True, None),
        ('wholesaler_id', 'uuid', True, None), ('retailer_id', 'uuid', True, None),
        ('created_by', 'uuid', True, None), ('created_at', 'timestamp with time zone', True, 'now()'),
        ('version', 'integer', True, None), ('expires_at', 'timestamp with time zone', True, None),
        ('payload', 'jsonb', True, None), ('digest', 'character varying(64)', True, None),
        ('status', 'character varying(16)', True, None), ('decided_by', 'uuid', False, None),
        ('decided_at', 'timestamp with time zone', False, None), ('accepted_order_id', 'uuid', False, None),
        ('accept_key_digest', 'character varying(64)', False, None),
        ('accepted_intent_digest', 'character varying(64)', False, None),
    }
    if set(map(tuple, columns)) != expected:
        raise RuntimeError('NEGOTIATION_CATALOG_COLUMNS_MISMATCH')
    constraints = (await db.execute(text(
        'SELECT c.conname,c.contype::text,pg_get_constraintdef(c.oid) FROM pg_constraint c '
        'JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace '
        "WHERE n.nspname=:s AND t.relname='order_negotiation_proposals'"), {'s': ts})).all()
    expected_names = {
        ('order_negotiation_proposals_pkey', 'p'), ('fk_negotiation_source', 'f'),
        ('fk_negotiation_accepted', 'f'), ('uq_negotiation_source_version', 'u'),
        ('uq_negotiation_accepted_order', 'u'), ('ck_negotiation_version', 'c'),
        ('ck_negotiation_status', 'c'), ('ck_negotiation_decision_shape', 'c'),
    }
    if {(name, kind) for name, kind, definition in constraints} != expected_names:
        raise RuntimeError('NEGOTIATION_CATALOG_CONSTRAINTS_MISMATCH')
    def normalize(definition):
        return ''.join(definition.replace('"', '').replace(ts + '.', '').split())
    definitions = {
        'order_negotiation_proposals_pkey': 'PRIMARY KEY (id)',
        'fk_negotiation_source': 'FOREIGN KEY (source_order_id) REFERENCES orders(id) ON DELETE RESTRICT',
        'fk_negotiation_accepted': 'FOREIGN KEY (accepted_order_id) REFERENCES orders(id) ON DELETE RESTRICT',
        'uq_negotiation_source_version': 'UNIQUE (source_order_id, version)',
        'uq_negotiation_accepted_order': 'UNIQUE (accepted_order_id)',
        'ck_negotiation_version': 'CHECK ((version > 0))',
        'ck_negotiation_status': "CHECK (((status)::text = ANY ((ARRAY['pending'::character varying, 'accepted'::character varying, 'rejected'::character varying, 'withdrawn'::character varying])::text[])))",
        'ck_negotiation_decision_shape': "CHECK (((((status)::text = 'pending'::text) AND (decided_by IS NULL) AND (decided_at IS NULL) AND (accepted_order_id IS NULL) AND (accept_key_digest IS NULL) AND (accepted_intent_digest IS NULL)) OR (((status)::text = ANY ((ARRAY['rejected'::character varying, 'withdrawn'::character varying])::text[])) AND (decided_by IS NOT NULL) AND (decided_at IS NOT NULL) AND (accepted_order_id IS NULL) AND (accept_key_digest IS NULL) AND (accepted_intent_digest IS NULL)) OR (((status)::text = 'accepted'::text) AND (decided_by IS NOT NULL) AND (decided_at IS NOT NULL) AND (accepted_order_id IS NOT NULL) AND (accept_key_digest IS NOT NULL) AND (accepted_intent_digest IS NOT NULL))))",
    }
    if {(name, normalize(definition)) for name, kind, definition in constraints} != {
            (name, normalize(definition)) for name, definition in definitions.items()}:
        raise RuntimeError('NEGOTIATION_CATALOG_DEFINITIONS_MISMATCH')
    indexes = (await db.execute(text(
        "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=:s AND tablename='order_negotiation_proposals'"), {'s': ts})).all()
    index_definitions = {
        'order_negotiation_proposals_pkey': '(id)',
        'uq_negotiation_accepted_order': '(accepted_order_id)',
        'uq_negotiation_source_version': '(source_order_id, version)',
        'ux_negotiation_accept_key': '(wholesaler_id, retailer_id, decided_by, accept_key_digest) WHERE (accept_key_digest IS NOT NULL)',
        'ux_negotiation_pending_source': "(source_order_id) WHERE ((status)::text = 'pending'::text)",
    }
    if {(name, normalize(definition)) for name, definition in indexes} != {
            (name, normalize(f'CREATE UNIQUE INDEX {name} ON order_negotiation_proposals USING btree {tail}'))
            for name, tail in index_definitions.items()}:
        raise RuntimeError('NEGOTIATION_CATALOG_INDEXES_MISMATCH')
    trigger = (await db.execute(text(
        'SELECT t.tgname,t.tgenabled::text,t.tgtype,p.proname,p.prosecdef,p.proconfig,p.prosrc, '
        'pg_get_triggerdef(t.oid),pg_get_userbyid(p.proowner),p.pronargs,p.prorettype::regtype::text,l.lanname '
        'FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace '
        'JOIN pg_proc p ON p.oid=t.tgfoid AND p.pronamespace=n.oid '
        'JOIN pg_language l ON l.oid=p.prolang '
        "WHERE n.nspname=:s AND c.relname='order_negotiation_proposals' AND NOT t.tgisinternal"), {'s': ts})).all()
    if (len(trigger) != 1 or trigger[0][0:6] != (
            'negotiation_history_immutable', 'O', 27, 'prevent_negotiation_rewrite', False, ['search_path=pg_catalog'])):
        raise RuntimeError('NEGOTIATION_CATALOG_TRIGGER_MISMATCH')
    if (normalize(trigger[0][7]) != normalize('CREATE TRIGGER negotiation_history_immutable BEFORE DELETE OR UPDATE ON order_negotiation_proposals FOR EACH ROW EXECUTE FUNCTION prevent_negotiation_rewrite()')
            or tuple(trigger[0][8:12]) != ('mpango_app', 0, 'trigger', 'plpgsql')):
        raise RuntimeError('NEGOTIATION_CATALOG_TRIGGER_DEFINITION_MISMATCH')
    body = '''BEGIN
        IF TG_OP='DELETE' THEN RAISE EXCEPTION 'NEGOTIATION_HISTORY_IMMUTABLE'; END IF;
        IF OLD.status <> 'pending' OR NEW.status='pending' OR
            ROW(NEW.id,NEW.source_order_id,NEW.wholesaler_id,NEW.retailer_id,NEW.created_by,
                NEW.created_at,NEW.version,NEW.expires_at,NEW.payload,NEW.digest) IS DISTINCT FROM
            ROW(OLD.id,OLD.source_order_id,OLD.wholesaler_id,OLD.retailer_id,OLD.created_by,
                OLD.created_at,OLD.version,OLD.expires_at,OLD.payload,OLD.digest) THEN
            RAISE EXCEPTION 'NEGOTIATION_HISTORY_IMMUTABLE'; END IF;
        RETURN NEW; END;'''
    if ''.join(trigger[0][6].split()) != ''.join(body.split()):
        raise RuntimeError('NEGOTIATION_CATALOG_HISTORY_GUARD_MISMATCH')



STOCK_APPROVAL_DDL = (
    """ALTER TABLE {q}.staff_authority
       ADD COLUMN policy_version BIGINT NOT NULL DEFAULT 1 CHECK (policy_version>0),
       ADD COLUMN owner_direct_enabled BOOLEAN NOT NULL DEFAULT true""",
    """ALTER TABLE {q}.inventory_stocks ADD COLUMN stock_revision BIGINT NOT NULL DEFAULT 1
       CONSTRAINT ck_stock_revision CHECK (stock_revision>0)""",
    """CREATE TABLE {q}.inventory_adjustment_approvers (
       user_id UUID PRIMARY KEY REFERENCES {q}.users(id) ON DELETE RESTRICT)""",
    """CREATE TABLE {q}.inventory_adjustment_requests (
       id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
       requester_id UUID NOT NULL REFERENCES {q}.users(id) ON DELETE RESTRICT,
       sellable_unit_id UUID NOT NULL REFERENCES {q}.skus(id) ON DELETE RESTRICT,
       stock_id UUID NOT NULL REFERENCES {q}.inventory_stocks(id) ON DELETE RESTRICT,
       payload JSONB NOT NULL, delta NUMERIC(12,2) NOT NULL,
       policy_version BIGINT NOT NULL CHECK (policy_version>0),
       create_key_digest VARCHAR(64) NOT NULL, create_fingerprint VARCHAR(64) NOT NULL,
       version BIGINT NOT NULL DEFAULT 1 CHECK (version>0),
       status VARCHAR(24) NOT NULL DEFAULT 'pending',
       decision_actor_id UUID REFERENCES {q}.users(id) ON DELETE RESTRICT,
       decision_key_digest VARCHAR(64), decision_fingerprint VARCHAR(64),
       result JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), decided_at TIMESTAMPTZ,
       CONSTRAINT uq_adjustment_request_key UNIQUE(requester_id,create_key_digest),
       CONSTRAINT ck_adjustment_delta CHECK (delta <> 0 AND delta > '-Infinity'::numeric AND delta < 'Infinity'::numeric),
       CONSTRAINT ck_adjustment_state CHECK (
           (status='pending' AND version=1 AND decision_actor_id IS NULL AND decided_at IS NULL
            AND decision_key_digest IS NULL AND decision_fingerprint IS NULL AND result IS NULL) OR
           (status IN ('approved_applied','rejected','withdrawn','applied_direct') AND version=2
            AND decision_actor_id IS NOT NULL AND decided_at IS NOT NULL
            AND decision_key_digest IS NOT NULL AND decision_fingerprint IS NOT NULL AND result IS NOT NULL)),
       CONSTRAINT ck_adjustment_no_self_approval CHECK (status <> 'approved_applied' OR decision_actor_id <> requester_id),
       CONSTRAINT ck_adjustment_direct_actor CHECK (status <> 'applied_direct' OR decision_actor_id=requester_id))""",
    """ALTER TABLE {q}.inventory_movements ADD COLUMN manual_adjustment_id UUID
       CONSTRAINT fk_movement_manual_adjustment REFERENCES {q}.inventory_adjustment_requests(id) ON DELETE RESTRICT,
       ADD CONSTRAINT uq_movement_manual_adjustment UNIQUE(manual_adjustment_id)""",
    """CREATE FUNCTION {q}.advance_stock_revision() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $m2$
       BEGIN
         IF TG_OP='INSERT' THEN NEW.stock_revision := 1;
         ELSIF ROW(NEW.quantity_on_hand,NEW.quantity_reserved,NEW.is_deleted)
             IS DISTINCT FROM ROW(OLD.quantity_on_hand,OLD.quantity_reserved,OLD.is_deleted)
         THEN NEW.stock_revision := OLD.stock_revision+1;
         ELSE NEW.stock_revision := OLD.stock_revision;
         END IF;
         RETURN NEW;
       END; $m2$""",
    """CREATE TRIGGER stock_revision_monotonic BEFORE INSERT OR UPDATE ON {q}.inventory_stocks
       FOR EACH ROW EXECUTE FUNCTION {q}.advance_stock_revision()""",
    """CREATE FUNCTION {q}.protect_adjustment_request() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $m2$
       BEGIN
         IF TG_OP='DELETE' THEN RAISE EXCEPTION 'ADJUSTMENT_IMMUTABLE'; END IF;
         IF OLD.status <> 'pending' OR NEW.status='pending' OR
           ROW(NEW.id,NEW.requester_id,NEW.sellable_unit_id,NEW.stock_id,NEW.payload,NEW.delta,
               NEW.policy_version,NEW.create_key_digest,NEW.create_fingerprint,NEW.created_at)
           IS DISTINCT FROM
           ROW(OLD.id,OLD.requester_id,OLD.sellable_unit_id,OLD.stock_id,OLD.payload,OLD.delta,
               OLD.policy_version,OLD.create_key_digest,OLD.create_fingerprint,OLD.created_at)
         THEN RAISE EXCEPTION 'ADJUSTMENT_IMMUTABLE'; END IF;
         RETURN NEW;
       END; $m2$""",
    """CREATE TRIGGER adjustment_request_immutable BEFORE UPDATE OR DELETE ON {q}.inventory_adjustment_requests
       FOR EACH ROW EXECUTE FUNCTION {q}.protect_adjustment_request()""",
    """CREATE FUNCTION {q}.protect_manual_movement() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $m2$
       BEGIN
         IF OLD.manual_adjustment_id IS NOT NULL THEN RAISE EXCEPTION 'MANUAL_MOVEMENT_IMMUTABLE'; END IF;
         IF TG_OP='UPDATE' AND NEW.manual_adjustment_id IS NOT NULL THEN RAISE EXCEPTION 'MANUAL_MOVEMENT_IMMUTABLE'; END IF;
         IF TG_OP='DELETE' THEN RETURN OLD; END IF;
         RETURN NEW;
       END; $m2$""",
    """CREATE TRIGGER manual_movement_immutable BEFORE UPDATE OR DELETE ON {q}.inventory_movements
       FOR EACH ROW EXECUTE FUNCTION {q}.protect_manual_movement()""",
    """INSERT INTO {q}.inventory_adjustment_approvers(user_id)
       SELECT owner_user_id FROM {q}.staff_authority WHERE state='verified'""",
)


async def _reconcile_stock_approval(db, ts):
    """Independent 044 bootstrap; repeat checks, never rewrites approval history."""
    from sqlalchemy import text
    q = '"' + ts + '"'
    tables = ('inventory_adjustment_approvers', 'inventory_adjustment_requests')
    present = [await _table_exists(db, ts, name) for name in tables]
    if any(present) and not all(present):
        raise RuntimeError('ADJUSTMENT_BOOTSTRAP_PARTIAL_SCHEMA')
    if not any(present):
        if await db.scalar(text(f'SELECT EXISTS(SELECT 1 FROM {q}.users)')):
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_MIGRATION_REQUIRED')
        if not await _column_exists(db, ts, 'inventory_stocks', 'stock_revision'):
            await db.execute(text(STOCK_APPROVAL_DDL[1].format(q=q)))
        for statement in STOCK_APPROVAL_DDL[2:]:
            await db.execute(text(statement.format(q=q)))
    expected_columns = {
        'inventory_adjustment_approvers': {'user_id'},
        'inventory_adjustment_requests': {'id','requester_id','sellable_unit_id','stock_id','payload','delta',
            'policy_version','create_key_digest','create_fingerprint','version','status','decision_actor_id',
            'decision_key_digest','decision_fingerprint','result','created_at','decided_at'},
    }
    for name, expected in expected_columns.items():
        rows = await _relation_columns(db, await _regclass_oid(db, ts+'.'+name))
        if set(rows) != expected:
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CATALOG_MISMATCH')
        uuid_fields={'id','requester_id','sellable_unit_id','stock_id','decision_actor_id','user_id'}
        nullable={'decision_actor_id','decision_key_digest','decision_fingerprint','result','decided_at'}
        for column, spec in rows.items():
            typename=('uuid' if column in uuid_fields else 'bigint' if column in {'policy_version','version'}
                else 'numeric(12,2)' if column=='delta' else 'jsonb' if column in {'payload','result'}
                else 'timestamp with time zone' if column in {'created_at','decided_at'}
                else 'character varying(24)' if column=='status' else 'character varying(64)')
            if spec['formatted_type'] != typename or spec['attnotnull'] != (column not in nullable):
                raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CATALOG_MISMATCH')
    for table, column, typename, required in (
        ('inventory_stocks','stock_revision','bigint',True),
        ('inventory_movements','manual_adjustment_id','uuid',False),
        ('staff_authority','policy_version','bigint',True),
        ('staff_authority','owner_direct_enabled','boolean',True),
    ):
        rows = await _relation_columns(db, await _regclass_oid(db, ts+'.'+table))
        found = rows.get(column)
        if not found or found['formatted_type'] != typename or found['attnotnull'] != required:
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CATALOG_MISMATCH')
    # Bind trigger definitions to their actual functions and canonical source,
    # rather than accepting any trigger merely bearing the expected name.
    for trigger, table, function in (
        ('stock_revision_monotonic','inventory_stocks','advance_stock_revision'),
        ('adjustment_request_immutable','inventory_adjustment_requests','protect_adjustment_request'),
        ('manual_movement_immutable','inventory_movements','protect_manual_movement'),
    ):
        row = (await db.execute(text(
            "SELECT t.tgtype,t.tgenabled::text AS tgenabled,p.prosrc,p.prosecdef,p.proconfig,p.proname FROM pg_trigger t "
            "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace pn ON pn.oid=p.pronamespace "
            "WHERE n.nspname=:s AND pn.nspname=:s AND c.relname=:table AND t.tgname=:trigger AND NOT t.tgisinternal"),
            {'s':ts,'table':table,'trigger':trigger})).mappings().one_or_none()
        statement = next(s for s in STOCK_APPROVAL_DDL if s.startswith('CREATE FUNCTION {q}.'+function+'('))
        body = statement.split('$m2$')[1]
        expected_type = 23 if table == 'inventory_stocks' else 27
        if (not row or row['proname'] != function or row['tgtype'] != expected_type or row['tgenabled'] != 'O'
                or row['prosecdef'] or row['proconfig'] != ['search_path=pg_catalog']
                or ' '.join(row['prosrc'].split()) != ' '.join(body.split())):
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_TRIGGER_MISMATCH')
    constraints = (await db.execute(text(
        "SELECT c.relname,con.conname,con.contype::text AS contype,con.convalidated,con.condeferrable,"
        "pg_get_expr(con.conbin,con.conrelid) AS expression,pg_get_constraintdef(con.oid) AS definition FROM pg_constraint con "
        "JOIN pg_class c ON c.oid=con.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname=:s AND c.relname=ANY(:tables)"),
        {'s':ts,'tables':list(tables)})).mappings().all()
    required_names = {
        'inventory_adjustment_approvers': {'inventory_adjustment_approvers_pkey','inventory_adjustment_approvers_user_id_fkey'},
        'inventory_adjustment_requests': {'inventory_adjustment_requests_pkey','inventory_adjustment_requests_requester_id_fkey',
            'inventory_adjustment_requests_sellable_unit_id_fkey','inventory_adjustment_requests_stock_id_fkey',
            'inventory_adjustment_requests_policy_version_check','inventory_adjustment_requests_version_check',
            'inventory_adjustment_requests_decision_actor_id_fkey','uq_adjustment_request_key','ck_adjustment_delta',
            'ck_adjustment_state','ck_adjustment_no_self_approval','ck_adjustment_direct_actor'},
    }
    for table, names in required_names.items():
        if {r['conname'] for r in constraints if r['relname']==table} != names:
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
    checks={'inventory_adjustment_requests_policy_version_check':'policy_version>0',
            'inventory_adjustment_requests_version_check':'version>0'}
    # Extract only this frozen DDL's named CHECK expressions, preserving nested
    # boolean grouping. No runtime module or migration import supplies authority.
    request_ddl=STOCK_APPROVAL_DDL[3]
    for match in re.finditer(r'CONSTRAINT (ck_adjustment_[a-z_]+) CHECK \(',request_ddl):
        begin=match.end();depth=1;cursor=begin;quoted=False
        while depth:
            char=request_ddl[cursor]
            if char=="'":quoted=not quoted
            elif not quoted:depth+=(char=='(')-(char==')')
            cursor+=1
        checks[match.group(1)]=request_ddl[begin:cursor-1]
    key_definitions={
        'inventory_adjustment_approvers_pkey':'PRIMARY KEY (user_id)',
        'inventory_adjustment_approvers_user_id_fkey':f'FOREIGN KEY (user_id) REFERENCES {q}.users(id) ON DELETE RESTRICT',
        'inventory_adjustment_requests_pkey':'PRIMARY KEY (id)',
        'inventory_adjustment_requests_requester_id_fkey':f'FOREIGN KEY (requester_id) REFERENCES {q}.users(id) ON DELETE RESTRICT',
        'inventory_adjustment_requests_sellable_unit_id_fkey':f'FOREIGN KEY (sellable_unit_id) REFERENCES {q}.skus(id) ON DELETE RESTRICT',
        'inventory_adjustment_requests_stock_id_fkey':f'FOREIGN KEY (stock_id) REFERENCES {q}.inventory_stocks(id) ON DELETE RESTRICT',
        'inventory_adjustment_requests_decision_actor_id_fkey':f'FOREIGN KEY (decision_actor_id) REFERENCES {q}.users(id) ON DELETE RESTRICT',
        'uq_adjustment_request_key':'UNIQUE (requester_id, create_key_digest)',
    }
    def check_tree(value):return _staff_check_tree(re.sub(r'::numeric','',value))
    for row in constraints:
        if not row['convalidated'] or row['condeferrable']:
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
        if row['contype']=='c':
            if row['conname'] not in checks or check_tree(row['expression']) != check_tree(checks[row['conname']]):
                raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
        elif _compact_sql(row['definition'].replace(ts+'.','').replace(q+'.','')) != _compact_sql(key_definitions[row['conname']].replace(q+'.','')):
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
    additional=(await db.execute(text(
        "SELECT con.conname,con.convalidated,con.condeferrable,pg_get_expr(con.conbin,con.conrelid) AS expression,"
        "pg_get_constraintdef(con.oid) AS definition FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:s AND "
        "((c.relname='inventory_stocks' AND con.conname='ck_stock_revision') OR "
        "(c.relname='inventory_movements' AND con.conname IN ('fk_movement_manual_adjustment','uq_movement_manual_adjustment')))"),
        {'s':ts})).mappings().all()
    expected={'ck_stock_revision':'stock_revision>0',
        'fk_movement_manual_adjustment':f'FOREIGN KEY (manual_adjustment_id) REFERENCES {q}.inventory_adjustment_requests(id) ON DELETE RESTRICT',
        'uq_movement_manual_adjustment':'UNIQUE (manual_adjustment_id)'}
    if {row['conname'] for row in additional} != set(expected):
        raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
    for row in additional:
        if not row['convalidated'] or row['condeferrable']:
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
        if row['conname']=='ck_stock_revision':
            if check_tree(row['expression']) != check_tree(expected[row['conname']]):
                raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')
        elif _compact_sql(row['definition'].replace(ts+'.','').replace(q+'.','')) != _compact_sql(expected[row['conname']].replace(q+'.','')):
            raise RuntimeError('ADJUSTMENT_BOOTSTRAP_CONSTRAINT_MISMATCH')


async def _reconcile_staff_authority(db, ts: str) -> None:
    """Independent M1 schema installer. Never claim an existing user as Owner."""
    from sqlalchemy import text

    q = '"' + ts + '"'
    names = ('staff_authority', 'staff_role_templates', 'staff_memberships')
    present = [(await db.execute(text('SELECT to_regclass(:name)'),
                                {'name': ts + '.' + name})).scalar() is not None for name in names]
    if any(present) and not all(present):
        raise RuntimeError('STAFF_BOOTSTRAP_PARTIAL_SCHEMA')
    if not any(present):
        if (await db.execute(text(f'SELECT EXISTS (SELECT 1 FROM {q}.users)'))).scalar_one():
            raise RuntimeError('STAFF_BOOTSTRAP_MIGRATION_REQUIRED')
        statements = (
            '''CREATE TABLE {q}.staff_authority (
                singleton INTEGER PRIMARY KEY DEFAULT 1 CONSTRAINT ck_staff_authority_singleton CHECK (singleton=1),
                tenant_id UUID, registration_id UUID,
                owner_user_id UUID UNIQUE REFERENCES {q}.users(id) ON DELETE RESTRICT,
                state VARCHAR(16) NOT NULL DEFAULT 'unmapped', source VARCHAR(32), evidence_digest VARCHAR(64),
                authz_revision BIGINT NOT NULL DEFAULT 1 CONSTRAINT ck_staff_authority_revision CHECK (authz_revision>0),
                policy_version BIGINT NOT NULL DEFAULT 1 CHECK (policy_version>0),
                owner_direct_enabled BOOLEAN NOT NULL DEFAULT true,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT ck_staff_authority_shape CHECK (
                    (state='unmapped' AND owner_user_id IS NULL AND source IS NULL AND evidence_digest IS NULL) OR
                    (state='verified' AND owner_user_id IS NOT NULL AND tenant_id IS NOT NULL AND registration_id IS NOT NULL
                     AND source IS NOT NULL AND evidence_digest IS NOT NULL
                     AND source IN ('owner_setup','approved_mapping') AND evidence_digest ~ '^[0-9a-f]{{64}}$'))
            )''',
            '''CREATE TABLE {q}.staff_role_templates (
                template_key VARCHAR(16) PRIMARY KEY CONSTRAINT ck_staff_template_key CHECK (template_key IN ('warehouse','sales','finance')),
                role_id UUID NOT NULL UNIQUE REFERENCES {q}.roles(id) ON DELETE RESTRICT,
                version BIGINT NOT NULL DEFAULT 1 CONSTRAINT ck_staff_template_version CHECK (version>0)
            )''',
            '''CREATE TABLE {q}.staff_memberships (
                user_id UUID PRIMARY KEY REFERENCES {q}.users(id) ON DELETE RESTRICT,
                template_key VARCHAR(16) NOT NULL REFERENCES {q}.staff_role_templates(template_key) ON DELETE RESTRICT,
                credential_state VARCHAR(16) NOT NULL DEFAULT 'pending' CONSTRAINT ck_staff_membership_state CHECK (credential_state IN ('pending','ready')),
                employment_state VARCHAR(16) NOT NULL DEFAULT 'invited' CONSTRAINT ck_staff_employment_state CHECK (employment_state IN ('invited','active','disabled')),
                version BIGINT NOT NULL DEFAULT 1 CONSTRAINT ck_staff_membership_version CHECK (version>0),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT ck_staff_ready_active CHECK (employment_state<>'active' OR credential_state='ready')
            )''',
            '''CREATE FUNCTION {q}.protect_staff_owner() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $m1$
            BEGIN
                IF TG_OP='DELETE' OR (OLD.state='verified' AND
                    ROW(NEW.owner_user_id,NEW.tenant_id,NEW.registration_id,NEW.state,NEW.source,NEW.evidence_digest)
                    IS DISTINCT FROM ROW(OLD.owner_user_id,OLD.tenant_id,OLD.registration_id,OLD.state,OLD.source,OLD.evidence_digest)) THEN
                    RAISE EXCEPTION 'OWNER_PROTECTED';
                END IF;
                RETURN NEW;
            END; $m1$''',
            '''CREATE TRIGGER staff_owner_immutable BEFORE UPDATE OR DELETE ON {q}.staff_authority
               FOR EACH ROW EXECUTE FUNCTION {q}.protect_staff_owner()''',
        )
        for statement in statements:
            await db.execute(text(statement.format(q=q)))
        registration = (await db.execute(text(
            'SELECT id,wholesaler_id FROM public.tenant_registrations '
            'WHERE tenant_schema=:s AND is_deleted IS FALSE'), {'s': ts})).one_or_none()
        await db.execute(text(f'INSERT INTO {q}.staff_authority (tenant_id,registration_id) VALUES (:t,:r)'),
                         {'t': registration.wholesaler_id if registration else None,
                          'r': registration.id if registration else None})
    await _assert_staff_catalog(db, ts)
    if (await db.execute(text(f'SELECT count(*) FROM {q}.staff_authority WHERE singleton=1'))).scalar_one() != 1:
        raise RuntimeError('STAFF_BOOTSTRAP_AUTHORITY_MISSING')


def _staff_check_tree(expression: str):
    """Compare only M1's fixed CHECK vocabulary, preserving AND/OR grouping."""
    expression = re.sub(r'::(?:character varying|text|bigint|integer|jsonb)(?:\[\])?', '', expression)
    tokens = re.findall(r"'(?:''|[^'])*'|[A-Za-z_]+|\d+|<>|\S", expression)
    tokens = [token.lower() if not token.startswith("'") else token for token in tokens]

    def parse(parts):
        while parts and parts[0] == '(':
            depth = 0
            end = None
            for i, token in enumerate(parts):
                depth += (token == '(') - (token == ')')
                if depth == 0:
                    end = i
                    break
            if end != len(parts) - 1:
                break
            parts = parts[1:-1]
        for operator in ('or', 'and'):
            depth, start, children = 0, 0, []
            for i, token in enumerate(parts):
                depth += (token in ('(', '[')) - (token in (')', ']'))
                if token == operator and depth == 0:
                    children.append(parse(parts[start:i]))
                    start = i + 1
            if children:
                return (operator, *children, parse(parts[start:]))
        # Cast/parenthesis differences inside atomic comparisons do not alter
        # this closed vocabulary; boolean parentheses were handled above.
        atom = ''.join(token for token in parts if token not in ('(', ')'))
        atom = atom.replace('notlike', '!~~')
        if 'in' in parts:
            i = parts.index('in')
            column = ''.join(parts[:i])
            values = ''.join(token for token in parts[i+1:] if token not in ('(', ')'))
            atom = column + '=anyarray[' + values + ']'
        return ('atom', atom)
    return parse(tokens)


async def _assert_staff_catalog(db, ts: str) -> None:
    """Exact M1 objects only. A repeat verifies, never repairs existing state."""
    from sqlalchemy import text
    u, i, b, dt = 'uuid', 'integer', 'bigint', 'timestamp with time zone'
    # Each column includes type, NOT NULL and default; missing/extra columns fail.
    columns = {
        'staff_authority': {
            'singleton': (i, True, '1'), 'tenant_id': (u, False, None), 'registration_id': (u, False, None),
            'owner_user_id': (u, False, None), 'state': ('character varying(16)', True, "'unmapped'"),
            'source': ('character varying(32)', False, None), 'evidence_digest': ('character varying(64)', False, None),
            'authz_revision': (b, True, '1'), 'policy_version': (b, True, '1'),
            'owner_direct_enabled': ('boolean', True, 'true'),
            'created_at': (dt, True, 'now()'), 'updated_at': (dt, True, 'now()')},
        'staff_role_templates': {'template_key': ('character varying(16)', True, None), 'role_id': (u, True, None), 'version': (b, True, '1')},
        'staff_memberships': {'user_id': (u, True, None), 'template_key': ('character varying(16)', True, None),
            'credential_state': ('character varying(16)', True, "'pending'"), 'employment_state': ('character varying(16)', True, "'invited'"),
            'version': (b, True, '1'), 'created_at': (dt, True, 'now()'), 'updated_at': (dt, True, 'now()')},
        'staff_credential_setup_tokens': {'id': (u, True, 'gen_random_uuid()'), 'tenant_id': (u, True, None),
            'user_id': (u, True, None), 'email': ('character varying(255)', True, None), 'membership_version': (b, True, None),
            'token_hash': ('character varying(128)', True, None), 'purpose': ('character varying(32)', True, "'staff_credential_setup'"),
            'created_at': (dt, True, 'now()'), 'expires_at': (dt, True, None), 'used_at': (dt, False, None), 'revoked_at': (dt, False, None)},
        'staff_stock_audit_events': {'id': (u, True, 'gen_random_uuid()'), 'tenant_id': (u, True, None),
            'actor_id': (u, True, None), 'event_type': ('character varying(48)', True, None), 'subject_id': (u, False, None),
            'details': ('jsonb', True, "'{}'"), 'created_at': (dt, True, 'now()')},
    }
    checks = {
        'staff_authority': {'ck_staff_authority_singleton': 'singleton=1', 'ck_staff_authority_revision': 'authz_revision>0',
            'staff_authority_policy_version_check': 'policy_version>0',
            'ck_staff_authority_shape': "(state='unmapped' AND owner_user_id IS NULL AND source IS NULL AND evidence_digest IS NULL) OR "
            "(state='verified' AND owner_user_id IS NOT NULL AND tenant_id IS NOT NULL AND registration_id IS NOT NULL "
            "AND source IS NOT NULL AND evidence_digest IS NOT NULL AND source IN ('owner_setup','approved_mapping') AND evidence_digest ~ '^[0-9a-f]{64}$')"},
        'staff_role_templates': {'ck_staff_template_key': "template_key IN ('warehouse','sales','finance')", 'ck_staff_template_version': 'version>0'},
        'staff_memberships': {'ck_staff_membership_state': "credential_state IN ('pending','ready')",
            'ck_staff_employment_state': "employment_state IN ('invited','active','disabled')", 'ck_staff_membership_version': 'version>0',
            'ck_staff_ready_active': "employment_state<>'active' OR credential_state='ready'"},
        'staff_credential_setup_tokens': {'ck_staff_token_version': 'membership_version>0', 'ck_staff_token_terminal': 'used_at IS NULL OR revoked_at IS NULL',
            'ck_staff_token_expiry': 'expires_at>created_at', 'ck_staff_token_purpose': "purpose='staff_credential_setup'",
            'ck_staff_token_email': "email=lower(btrim(email)) AND email NOT LIKE '% %'"},
        'staff_stock_audit_events': {},
    }
    # The standalone 043 historical-upgrade probe remains a 043 probe.
    # Full current bootstrap admits only 044 and checks the M2 objects below.
    if not await _column_exists(db, ts, 'staff_authority', 'policy_version'):
        columns['staff_authority'].pop('policy_version')
        columns['staff_authority'].pop('owner_direct_enabled')
        checks['staff_authority'].pop('staff_authority_policy_version_check')
    # PK/UNIQUE and FK targets are compared structurally, including delete policy.
    keys = {
        'staff_authority': {'staff_authority_pkey': ('p', ('singleton',)), 'staff_authority_owner_user_id_key': ('u', ('owner_user_id',)),
            'staff_authority_owner_user_id_fkey': ('f', ('owner_user_id',), ts, 'users', ('id',), 'r')},
        'staff_role_templates': {'staff_role_templates_pkey': ('p', ('template_key',)), 'staff_role_templates_role_id_key': ('u', ('role_id',)),
            'staff_role_templates_role_id_fkey': ('f', ('role_id',), ts, 'roles', ('id',), 'r')},
        'staff_memberships': {'staff_memberships_pkey': ('p', ('user_id',)), 'staff_memberships_user_id_fkey': ('f', ('user_id',), ts, 'users', ('id',), 'r'),
            'staff_memberships_template_key_fkey': ('f', ('template_key',), ts, 'staff_role_templates', ('template_key',), 'r')},
        'staff_credential_setup_tokens': {'staff_credential_setup_tokens_pkey': ('p', ('id',)),
            'staff_credential_setup_tokens_token_hash_key': ('u', ('token_hash',)),
            'staff_credential_setup_tokens_tenant_id_fkey': ('f', ('tenant_id',), 'public', 'wholesalers', ('id',), 'r')},
        'staff_stock_audit_events': {'staff_stock_audit_events_pkey': ('p', ('id',)),
            'staff_stock_audit_events_tenant_id_fkey': ('f', ('tenant_id',), 'public', 'wholesalers', ('id',), 'r')},
    }
    authority = (await db.execute(text("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid='public.prevent_ledger_modification()'::regprocedure"))).scalar_one()
    normalize_default = lambda value: re.sub(r'::(?:character varying|text|jsonb)', '', value) if value else None
    for table, expected_columns in columns.items():
        schema = 'public' if table in ('staff_credential_setup_tokens','staff_stock_audit_events') else ts
        meta = (await db.execute(text(
            'SELECT c.oid,c.relkind::text AS kind,pg_get_userbyid(c.relowner) AS owner,c.relrowsecurity,c.relforcerowsecurity '
            'FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:s AND c.relname=:t'),
            {'s': schema, 't': table})).mappings().one_or_none()
        if not meta or (meta['kind'],meta['owner'],meta['relrowsecurity'],meta['relforcerowsecurity']) != ('r',authority if schema=='public' else 'mpango_app',False,False):
            raise RuntimeError('STAFF_BOOTSTRAP_RELATION_MISMATCH')
        oid = meta['oid']
        attrs = (await db.execute(text(
            'SELECT a.attnum,a.attname,format_type(a.atttypid,a.atttypmod) AS type,a.attnotnull,pg_get_expr(d.adbin,d.adrelid) AS default '
            'FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum '
            'WHERE a.attrelid=:oid AND a.attnum>0 AND NOT a.attisdropped'), {'oid':oid})).mappings().all()
        actual = {r['attname']:(r['type'],r['attnotnull'],normalize_default(r['default'])) for r in attrs}
        if actual != expected_columns:
            raise RuntimeError('STAFF_BOOTSTRAP_COLUMN_MISMATCH')
        names = {r['attnum']:r['attname'] for r in attrs}
        constraints = (await db.execute(text(
            'SELECT k.*,k.contype::text AS kind,pg_get_expr(k.conbin,k.conrelid) AS expression, '
            'n.nspname AS target_schema,c.relname AS target_table '
            'FROM pg_constraint k LEFT JOIN pg_class c ON c.oid=k.confrelid LEFT JOIN pg_namespace n ON n.oid=c.relnamespace '
            'WHERE k.conrelid=:oid'), {'oid':oid})).mappings().all()
        actual_keys, actual_checks = {}, {}
        for row in constraints:
            if row['condeferrable'] or row['condeferred'] or not row['convalidated']:
                raise RuntimeError('STAFF_BOOTSTRAP_CONSTRAINT_MISMATCH')
            if row['kind']=='c':
                actual_checks[row['conname']] = _staff_check_tree(row['expression'])
            elif row['kind'] in ('p','u'):
                actual_keys[row['conname']] = (row['kind'],tuple(names[k] for k in row['conkey']))
            elif row['kind']=='f':
                targets = (await db.execute(text('SELECT attnum,attname FROM pg_attribute WHERE attrelid=:oid'), {'oid':row['confrelid']})).all()
                lookup = dict(targets)
                if _catalog_code(row['confupdtype']) != 'a' or _catalog_code(row['confmatchtype']) != 's':
                    raise RuntimeError('STAFF_BOOTSTRAP_CONSTRAINT_MISMATCH')
                actual_keys[row['conname']] = ('f',tuple(names[k] for k in row['conkey']),row['target_schema'],row['target_table'],
                    tuple(lookup[k] for k in row['confkey']),_catalog_code(row['confdeltype']))
            else:
                raise RuntimeError('STAFF_BOOTSTRAP_CONSTRAINT_MISMATCH')
        if actual_keys != keys[table] or actual_checks != {k:_staff_check_tree(v) for k,v in checks[table].items()}:
            raise RuntimeError('STAFF_BOOTSTRAP_CONSTRAINT_MISMATCH')
        indexes = (await db.execute(text(
            'SELECT ic.relname,x.indisunique,x.indisvalid,x.indisready,x.indnullsnotdistinct,x.indnatts,x.indnkeyatts, '
            'x.indkey::smallint[] AS keys,x.indexprs,pg_get_expr(x.indpred,x.indrelid) AS predicate,am.amname '
            'FROM pg_index x JOIN pg_class ic ON ic.oid=x.indexrelid JOIN pg_am am ON am.oid=ic.relam WHERE x.indrelid=:oid'),
            {'oid':oid})).mappings().all()
        expected_indexes = {name:(spec[1],None) for name,spec in keys[table].items() if spec[0] in ('p','u')}
        if table=='staff_credential_setup_tokens':
            expected_indexes['ux_staff_token_active'] = (('tenant_id','user_id'),_staff_check_tree('used_at IS NULL AND revoked_at IS NULL'))
        actual_indexes = {}
        for row in indexes:
            if not(row['indisunique'] and row['indisvalid'] and row['indisready']) or row['indnullsnotdistinct'] or row['indexprs'] or row['amname']!='btree' or row['indnatts']!=row['indnkeyatts']:
                raise RuntimeError('STAFF_BOOTSTRAP_INDEX_MISMATCH')
            actual_indexes[row['relname']] = (tuple(names[k] for k in row['keys']), _staff_check_tree(row['predicate']) if row['predicate'] else None)
        if actual_indexes != expected_indexes:
            raise RuntimeError('STAFF_BOOTSTRAP_INDEX_MISMATCH')
        triggers = (await db.execute(text(
            'SELECT t.tgname,t.tgtype,t.tgenabled::text AS enabled,t.tgnargs,t.tgqual,t.tgfoid,p.prosrc,p.prosecdef, '
            'p.proconfig,p.provolatile::text AS volatility,p.pronargs,format_type(p.prorettype,NULL) AS returns, '
            'p.proname,pg_get_userbyid(p.proowner) AS owner,l.lanname,n.nspname AS function_schema '
            'FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_language l ON l.oid=p.prolang '
            'JOIN pg_namespace n ON n.oid=p.pronamespace WHERE t.tgrelid=:oid AND NOT t.tgisinternal'), {'oid':oid})).mappings().all()
        if table not in ('staff_authority','staff_stock_audit_events'):
            if triggers:
                raise RuntimeError('STAFF_BOOTSTRAP_TRIGGER_MISMATCH')
            continue
        name, function, body = ('staff_owner_immutable','protect_staff_owner', """
            BEGIN
                IF TG_OP='DELETE' OR (OLD.state='verified' AND
                    ROW(NEW.owner_user_id,NEW.tenant_id,NEW.registration_id,NEW.state,NEW.source,NEW.evidence_digest)
                    IS DISTINCT FROM ROW(OLD.owner_user_id,OLD.tenant_id,OLD.registration_id,OLD.state,OLD.source,OLD.evidence_digest)) THEN
                    RAISE EXCEPTION 'OWNER_PROTECTED';
                END IF;
                RETURN NEW;
            END;
        """) if table=='staff_authority' else ('staff_audit_immutable','prevent_staff_audit_rewrite',"BEGIN RAISE EXCEPTION 'STAFF_AUDIT_IMMUTABLE'; END;")
        if len(triggers)!=1:
            raise RuntimeError('STAFF_BOOTSTRAP_TRIGGER_MISMATCH')
        row = triggers[0]
        if ((row['tgname'],row['tgtype'],row['enabled'],row['tgnargs'],row['tgqual'],row['proname'],row['function_schema'],row['owner'],
             row['prosecdef'],row['proconfig'],row['volatility'],row['pronargs'],row['returns'],row['lanname']) !=
            (name,27,'O',0,None,function,schema,authority if schema=='public' else 'mpango_app',False,['search_path=pg_catalog'],'v',0,'trigger','plpgsql')
            or ' '.join(row['prosrc'].split()) != ' '.join(body.split())):
            raise RuntimeError('STAFF_BOOTSTRAP_TRIGGER_MISMATCH')


CREDENTIAL_EPOCH_DDL = (
    """ALTER TABLE {q}.users ADD COLUMN credential_epoch BIGINT NOT NULL DEFAULT 1
       CONSTRAINT ck_users_credential_epoch CHECK (credential_epoch>0)""",
    """CREATE FUNCTION {q}.advance_credential_epoch() RETURNS trigger LANGUAGE plpgsql
       SET search_path=pg_catalog AS $epoch$
       BEGIN
         IF TG_OP='INSERT' THEN NEW.credential_epoch := 1;
         ELSIF ROW(NEW.password_hash,NEW.email,NEW.is_active,NEW.is_deleted)
             IS DISTINCT FROM ROW(OLD.password_hash,OLD.email,OLD.is_active,OLD.is_deleted)
         THEN NEW.credential_epoch := OLD.credential_epoch+1;
         ELSE NEW.credential_epoch := OLD.credential_epoch;
         END IF;
         RETURN NEW;
       END; $epoch$""",
    """CREATE TRIGGER credential_epoch_monotonic BEFORE INSERT OR UPDATE ON {q}.users
       FOR EACH ROW EXECUTE FUNCTION {q}.advance_credential_epoch()""",
)


async def _assert_credential_epoch_catalog(db, ts: str) -> None:
    """Read-only validation, including the exact guard body and enabled event."""
    from sqlalchemy import text

    column = (await db.execute(text(
        "SELECT format_type(a.atttypid,a.atttypmod) AS type,a.attnotnull,"
        "pg_get_userbyid(n.nspowner) AS schema_owner,pg_get_userbyid(c.relowner) AS table_owner,"
        "pg_get_expr(d.adbin,d.adrelid) AS default_expr FROM pg_attribute a "
        "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum "
        "WHERE n.nspname=:s AND c.relname='users' AND a.attname='credential_epoch' AND NOT a.attisdropped"
    ), {"s": ts})).mappings().one_or_none()
    check = (await db.execute(text(
        "SELECT pg_get_constraintdef(co.oid) FROM pg_constraint co "
        "JOIN pg_class c ON c.oid=co.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname=:s AND c.relname='users' AND co.conname='ck_users_credential_epoch' "
        "AND co.contype='c' AND co.convalidated"
    ), {"s": ts})).scalar_one_or_none()
    if (not column or column["type"] != "bigint" or not column["attnotnull"]
            or column["schema_owner"] != "mpango_app" or column["table_owner"] != "mpango_app"
            or column["default_expr"] not in {"1", "1::bigint"}
            or re.sub(r"[\s()]", "", check or "").lower() not in
            {"checkcredential_epoch>0", "checkcredential_epoch>0::bigint"}):
        raise RuntimeError("CREDENTIAL_EPOCH_COLUMN_CONTRACT_MISMATCH")
    guard = (await db.execute(text(
        "SELECT p.prosrc,p.prosecdef,p.proconfig,p.provolatile::text AS provolatile,pg_get_userbyid(p.proowner) AS owner,"
        "p.pronargs,p.prorettype='trigger'::regtype AS returns_trigger,l.lanname,"
        "t.tgtype,t.tgenabled::text AS tgenabled,t.tgconstraint,t.tgqual,t.tgnargs "
        "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON p.oid=t.tgfoid "
        "JOIN pg_namespace pn ON pn.oid=p.pronamespace JOIN pg_language l ON l.oid=p.prolang "
        "WHERE n.nspname=:s AND c.relname='users' AND t.tgname='credential_epoch_monotonic' "
        "AND NOT t.tgisinternal AND pn.nspname=:s AND p.proname='advance_credential_epoch'"
    ), {"s": ts})).mappings().one_or_none()
    expected_body = CREDENTIAL_EPOCH_DDL[1].split("$epoch$")[1]
    if (not guard or guard["prosecdef"] or guard["proconfig"] != ["search_path=pg_catalog"]
            or guard["owner"] != "mpango_app" or guard["pronargs"] != 0
            or not guard["returns_trigger"] or guard["lanname"] != "plpgsql"
            or guard["provolatile"] != "v"
            or guard["tgtype"] != 23 or guard["tgenabled"] != "O"
            or guard["tgconstraint"] != 0 or guard["tgqual"] is not None or guard["tgnargs"] != 0
            or re.sub(r"\s+", " ", guard["prosrc"]).strip()
            != re.sub(r"\s+", " ", expected_body).strip()):
        raise RuntimeError("CREDENTIAL_EPOCH_GUARD_CONTRACT_MISMATCH")


async def _reconcile_credential_epoch(db, ts: str) -> None:
    from sqlalchemy import text

    q = '"' + ts + '"'
    column = await _column_exists(db, ts, "users", "credential_epoch")
    function = (await db.execute(text("SELECT to_regprocedure(:f)"),
                                {"f": ts + ".advance_credential_epoch()"})).scalar() is not None
    trigger = (await db.execute(text(
        "SELECT EXISTS(SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=:s "
        "AND c.relname='users' AND t.tgname='credential_epoch_monotonic')"
    ), {"s": ts})).scalar_one()
    if not any((column, function, trigger)):
        if (await db.execute(text(f"SELECT EXISTS(SELECT 1 FROM {q}.users)"))).scalar_one():
            raise RuntimeError("CREDENTIAL_EPOCH_MIGRATION_REQUIRED")
        for statement in CREDENTIAL_EPOCH_DDL:
            await db.execute(text(statement.format(q=q)))
    elif not all((column, function, trigger)):
        raise RuntimeError("CREDENTIAL_EPOCH_PARTIAL_SCHEMA")
    await _assert_credential_epoch_catalog(db, ts)


async def _assert_staff_recovery_contract(db) -> None:
    """Read-only public recovery ownership, shape and privilege admission."""
    from sqlalchemy import text
    row=(await db.execute(text(
        "SELECT pg_get_userbyid(c.relowner) AS owner,pg_get_userbyid(p.proowner) AS authority,"
        "(has_table_privilege('mpango_app',c.oid,'SELECT') AND "
        "has_table_privilege('mpango_app',c.oid,'INSERT') AND has_table_privilege('mpango_app',c.oid,'UPDATE')) AS usable,"
        "has_table_privilege('mpango_app',c.oid,'DELETE,TRUNCATE,REFERENCES,TRIGGER') AS excessive,"
        "has_table_privilege('reporting_user',c.oid,'SELECT') AS reporting_read,"
        "has_schema_privilege('mpango_app','public','CREATE') AS public_create,"
        "EXISTS(SELECT 1 FROM aclexplode(c.relacl) WHERE grantee=0) AS public_grant "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace CROSS JOIN pg_proc p "
        "WHERE n.nspname='public' AND c.relname='staff_credential_recovery_tokens' "
        "AND p.oid='public.prevent_ledger_modification()'::regprocedure"
    ))).mappings().one_or_none()
    columns=set((await db.execute(text(
        "SELECT attname FROM pg_attribute WHERE attrelid='public.staff_credential_recovery_tokens'::regclass "
        "AND attnum>0 AND NOT attisdropped"))).scalars())
    required={'id','tenant_id','user_id','initiator_user_id','email','membership_version',
              'target_credential_epoch','token_hash','purpose','created_at','expires_at','used_at','revoked_at'}
    index=(await db.execute(text(
        "SELECT i.indisunique AND i.indisvalid AS valid,pg_get_expr(i.indpred,i.indrelid) AS predicate "
        "FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='ux_staff_recovery_active'"
    ))).one_or_none()
    if (not row or row['owner']!=row['authority'] or row['owner']=='mpango_app' or not row['usable']
            or row['excessive'] or row['reporting_read'] or row['public_create'] or row['public_grant'] or columns!=required
            or not index or not index.valid or index.predicate!='((used_at IS NULL) AND (revoked_at IS NULL))'):
        raise RuntimeError('STAFF_RECOVERY_PUBLIC_CONTRACT_MISMATCH')


async def bootstrap(tenant_schema: str, database_url: str) -> None:
    """Create tenant schema and all required tables."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import NullPool

    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    # A refused bootstrap must not retain idle connections after its caller's
    # loop closes. This one-shot command does not need a reusable pool.
    engine = create_async_engine(database_url, echo=False, poolclass=NullPool)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    ts = tenant_schema

    async with async_session() as db:
        # MPANGO-TENANT-BOOTSTRAP-DB-AUTHORITY-R1 (combined-candidate resolution:
        # both streams' preconditions retained; order = pure-Python allowlist,
        # then the two DB preconditions, all BEFORE any tenant object exists):
        # the shared migration-owned ledger guard function must exist, match
        # its exact signature, be owned by the migration authority and be
        # executable BEFORE any tenant DDL runs.  Raising here leaves zero
        # partial tenant objects and no tenant registration can be activated.
        #
        # R1-R1: the tenant schema identifier is allowlist-validated here as
        # defense in depth (callers validate too); interpolation of a
        # rejected identifier must be impossible regardless of caller.
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", ts):
            raise LedgerGuardAuthorityError(
                f"Bootstrap precondition failed: tenant schema identifier "
                f"{ts!r} is not a plain [A-Za-z0-9_] identifier "
                "(quotes, semicolons, comments and other SQL syntax are "
                "rejected)"
            )
        await _assert_ledger_guard_function_authority(db)
        await _assert_public_binding_balance_contract(db)

        # C5 deployment-order gate (Order stream): refuse BEFORE creating ANY
        # tenant object.
        from core.opening_stock_ddl import OPENING_STOCK_DDL, opening_stock_catalog_present
        from core.pack_inventory_ddl import PACK_INVENTORY_DDL, pack_inventory_catalog_present
        from core.pack_pricing_ddl import PACK_PRICING_DDL, PACK_PRICING_REVISION, pack_pricing_catalog_present
        await _require_alembic_revision(db, PACK_PRICING_REVISION)
        await _assert_staff_recovery_contract(db)

        await db.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{ts}"'))
        await db.execute(text(f'SET LOCAL search_path TO "{ts}", public'))

        # Enums (idempotent)
        for enum_ddl in [
            "DO $$ BEGIN CREATE TYPE order_status AS ENUM "
            "('draft','confirmed','partially_paid','paid','fulfilled','cancelled','voided','returned'); "
            "EXCEPTION WHEN duplicate_object THEN null; END $$",
            "DO $$ BEGIN CREATE TYPE account_type AS ENUM "
            "('receivable','revenue','cash','liability'); "
            "EXCEPTION WHEN duplicate_object THEN null; END $$",
        ]:
            await db.execute(text(enum_ddl))

        # Core business tables (idempotent via CREATE TABLE IF NOT EXISTS)
        tables = [
            f'CREATE TABLE IF NOT EXISTS "{ts}".users ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "email VARCHAR(255) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL,"
            "full_name TEXT, is_active BOOLEAN NOT NULL DEFAULT true,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".roles ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "name VARCHAR(100) NOT NULL UNIQUE, description TEXT,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".permissions ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "code VARCHAR(100) NOT NULL UNIQUE, description TEXT,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".user_roles ('
            f'user_id UUID NOT NULL REFERENCES "{ts}".users(id) ON DELETE CASCADE,'
            f'role_id UUID NOT NULL REFERENCES "{ts}".roles(id) ON DELETE CASCADE,'
            "PRIMARY KEY (user_id, role_id))",

            f'CREATE TABLE IF NOT EXISTS "{ts}".role_permissions ('
            f'role_id UUID NOT NULL REFERENCES "{ts}".roles(id) ON DELETE CASCADE,'
            f'permission_id UUID NOT NULL REFERENCES "{ts}".permissions(id) ON DELETE CASCADE,'
            "PRIMARY KEY (role_id, permission_id))",

            f'CREATE TABLE IF NOT EXISTS "{ts}".catalog_products ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "name VARCHAR(255) NOT NULL, description TEXT, category VARCHAR(64),"
            "is_active BOOLEAN NOT NULL DEFAULT true,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",
            f'CREATE INDEX IF NOT EXISTS ix_catalog_products_name ON "{ts}".catalog_products (name)',
            f'CREATE INDEX IF NOT EXISTS ix_catalog_products_is_active ON "{ts}".catalog_products (is_active)',

            f'CREATE TABLE IF NOT EXISTS "{ts}".skus ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'catalog_product_id UUID NOT NULL CONSTRAINT fk_skus_catalog_product '
            f'REFERENCES "{ts}".catalog_products(id) ON DELETE RESTRICT,'
            "sku_code VARCHAR(64) NOT NULL UNIQUE, name VARCHAR(255) NOT NULL,"
            "description TEXT, unit VARCHAR(32) NOT NULL DEFAULT 'unit',"
            "package_quantity NUMERIC(12,3) NOT NULL DEFAULT 1.000 "
            "CONSTRAINT ck_skus_package_quantity_positive CHECK (package_quantity > 0),"
            "category VARCHAR(64), is_active BOOLEAN NOT NULL DEFAULT true,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".inventory_stocks ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'sku_id UUID NOT NULL UNIQUE REFERENCES "{ts}".skus(id) ON DELETE CASCADE,'
            "quantity_on_hand NUMERIC(12,2) NOT NULL DEFAULT 0,"
            "quantity_reserved NUMERIC(12,2) NOT NULL DEFAULT 0,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".inventory_movements ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'sku_id UUID NOT NULL REFERENCES "{ts}".skus(id) ON DELETE CASCADE,'
            "movement_type VARCHAR(32) NOT NULL,"
            "quantity NUMERIC(12,2) NOT NULL,"
            "quantity_before NUMERIC(12,2) NOT NULL,"
            "quantity_after NUMERIC(12,2) NOT NULL,"
            "reason TEXT,"
            "reference_type VARCHAR(50),"
            "reference_id UUID,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".orders ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "wholesaler_id UUID NOT NULL, retailer_id UUID NOT NULL,"
            "status order_status NOT NULL DEFAULT 'draft',"
            "total_amount NUMERIC(12,2) NOT NULL DEFAULT 0, notes TEXT,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            f'CREATE TABLE IF NOT EXISTS "{ts}".order_items ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'order_id UUID NOT NULL REFERENCES "{ts}".orders(id) ON DELETE CASCADE,'
            f'sellable_unit_id UUID CONSTRAINT fk_order_items_sellable_unit '
            f'REFERENCES "{ts}".skus(id) ON DELETE RESTRICT,'
            "identity_status VARCHAR(32) NOT NULL DEFAULT 'legacy',"
            "product_name TEXT NOT NULL, sku_code VARCHAR(64) NOT NULL,"
            "unit_snapshot VARCHAR(32),"
            "quantity INTEGER NOT NULL, unit_price NUMERIC(12,2) NOT NULL,"
            "subtotal NUMERIC(12,2) NOT NULL,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID,"
            "CONSTRAINT ck_order_items_identity_status CHECK "
            "(identity_status IN ('legacy', 'linked_legacy', 'stable')) ,"
            "CONSTRAINT ck_order_items_identity_shape CHECK ("
            "(identity_status = 'legacy' AND sellable_unit_id IS NULL) OR "
            "(identity_status = 'linked_legacy' AND sellable_unit_id IS NOT NULL) OR "
            "(identity_status = 'stable' AND sellable_unit_id IS NOT NULL AND unit_snapshot IS NOT NULL)))",

            f'CREATE TABLE IF NOT EXISTS "{ts}".inventory_reservations ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'order_id UUID NOT NULL REFERENCES "{ts}".orders(id) ON DELETE CASCADE,'
            f'order_item_id UUID NOT NULL REFERENCES "{ts}".order_items(id) ON DELETE CASCADE,'
            f'sku_id UUID NOT NULL REFERENCES "{ts}".skus(id) ON DELETE CASCADE,'
            "sku_code VARCHAR(64) NOT NULL,"
            "quantity NUMERIC(12,2) NOT NULL,"
            "status VARCHAR(32) NOT NULL DEFAULT 'reserved',"
            "reserved_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "consumed_at TIMESTAMPTZ,"
            "released_at TIMESTAMPTZ,"
            "reference_type VARCHAR(50) NOT NULL DEFAULT 'order',"
            "reference_id UUID NOT NULL,"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID,"
            "CONSTRAINT ck_inventory_reservations_quantity_positive CHECK (quantity > 0),"
            "CONSTRAINT ck_inventory_reservations_status "
            "CHECK (status IN ('reserved', 'consumed', 'released')))",

            f'CREATE TABLE IF NOT EXISTS "{ts}".payments ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            f'order_id UUID NOT NULL REFERENCES "{ts}".orders(id) ON DELETE CASCADE,'
            "retailer_id UUID NOT NULL,"
            "transaction_id VARCHAR(128),"
            "amount NUMERIC(12,2) NOT NULL,"
            "method VARCHAR(50) NOT NULL DEFAULT 'cash',"
            "status VARCHAR(50) NOT NULL DEFAULT 'completed',"
            "reference_number VARCHAR(100),"
            "idempotency_key VARCHAR(64) UNIQUE,"
            "receipt_number VARCHAR(32),"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID,"
            "CONSTRAINT ck_payments_method_canonical "
            "CHECK (method IN ('cash', 'transfer', 'credit')))",

            f'CREATE TABLE IF NOT EXISTS "{ts}".ledger_entries ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "transaction_date TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "account_type account_type NOT NULL,"
            "amount NUMERIC(20,4) NOT NULL,"
            "reference_type VARCHAR(50) NOT NULL, reference_id UUID NOT NULL,"
            "description TEXT, entry_version INTEGER NOT NULL DEFAULT 1,"
            "hash VARCHAR(64),"
            "created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),"
            "is_deleted BOOLEAN DEFAULT false, deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID)",

            # retailer_prices - mirrors migration 017 contract exactly
            # Audit fields: NOT NULL (matching AuditMixin / migration 017,
            # unlike legacy tables where bootstrap omitted NOT NULL)
            f'CREATE TABLE IF NOT EXISTS "{ts}".retailer_prices ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "retailer_id UUID NOT NULL,"
            "sku_id UUID NOT NULL,"
            "price NUMERIC(12,2) NOT NULL,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ,"
            "created_by UUID, updated_by UUID,"
            "CONSTRAINT uq_retailer_prices_retailer_sku UNIQUE (retailer_id, sku_id),"
            "CONSTRAINT ck_retailer_prices_positive_price CHECK (price > 0))",

            # import_runs - mirrors migration 022 contract exactly
            # U3-B1: 3-phase import contract table (preview -> validate -> apply)
            f'CREATE TABLE IF NOT EXISTS "{ts}".import_runs ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "import_id VARCHAR(64) NOT NULL UNIQUE,"
            "tenant_id UUID NOT NULL,"
            "status VARCHAR(32) NOT NULL DEFAULT 'previewed',"
            "source_filename VARCHAR(255),"
            "source_encoding VARCHAR(32),"
            "total_rows INTEGER NOT NULL DEFAULT 0,"
            "valid_rows INTEGER,"
            "error_rows INTEGER,"
            "warning_rows INTEGER,"
            "mapping JSONB,"
            "validation_result JSONB,"
            "apply_result JSONB,"
            "created_rows INTEGER DEFAULT 0,"
            "skipped_rows INTEGER DEFAULT 0,"
            "updated_rows INTEGER DEFAULT 0,"
            "applied_by UUID,"
            "applied_at TIMESTAMPTZ,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ)",

            # intake_workspaces - U4-C tenant-scoped intake skeleton
            f'CREATE TABLE IF NOT EXISTS "{ts}".intake_workspaces ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "tenant_id UUID NOT NULL,"
            "name VARCHAR(160) NOT NULL,"
            "description TEXT,"
            "source_type VARCHAR(32) NOT NULL,"
            "status VARCHAR(32) NOT NULL DEFAULT 'OPEN',"
            "apply_status VARCHAR(32) NOT NULL DEFAULT 'not_applied',"
            "applied_at TIMESTAMPTZ,"
            "applied_by UUID,"
            "apply_result JSONB NOT NULL DEFAULT '{}'::jsonb,"
            "approved_by UUID,"
            "approved_at TIMESTAMPTZ,"
            "metadata JSONB NOT NULL DEFAULT '{}'::jsonb,"
            "created_by UUID, updated_by UUID,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ,"
            "CONSTRAINT ck_intake_workspaces_apply_status "
            "CHECK (apply_status IN ('not_applied', 'applying', 'applied', 'failed')))",

            # intake_uploads - source metadata only; no file handling in U4-C
            f'CREATE TABLE IF NOT EXISTS "{ts}".intake_uploads ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "tenant_id UUID NOT NULL,"
            f'workspace_id UUID NOT NULL REFERENCES "{ts}".intake_workspaces(id) ON DELETE CASCADE,'
            "filename VARCHAR(255) NOT NULL,"
            "content_type VARCHAR(128),"
            "file_ext VARCHAR(16) NOT NULL,"
            "file_size_bytes INTEGER NOT NULL,"
            "sha256 CHAR(64) NOT NULL,"
            "storage_key VARCHAR(512),"
            "status VARCHAR(32) NOT NULL DEFAULT 'RECEIVED',"
            "row_count INTEGER NOT NULL DEFAULT 0,"
            "column_count INTEGER NOT NULL DEFAULT 0,"
            "headers_raw JSONB NOT NULL DEFAULT '[]'::jsonb,"
            "headers_normalized JSONB NOT NULL DEFAULT '{}'::jsonb,"
            "parse_summary JSONB,"
            "created_by UUID, updated_by UUID,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ)",

            # intake_product_rows - staged rows only; no direct SKU writes
            f'CREATE TABLE IF NOT EXISTS "{ts}".intake_product_rows ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "tenant_id UUID NOT NULL,"
            f'workspace_id UUID NOT NULL REFERENCES "{ts}".intake_workspaces(id) ON DELETE CASCADE,'
            f'upload_id UUID NOT NULL REFERENCES "{ts}".intake_uploads(id) ON DELETE CASCADE,'
            "source_row_number INTEGER NOT NULL,"
            "row_index INTEGER NOT NULL,"
            "raw_values JSONB NOT NULL DEFAULT '{}'::jsonb,"
            "normalized_values JSONB NOT NULL DEFAULT '{}'::jsonb,"
            "mapping_version INTEGER NOT NULL DEFAULT 1,"
            "sku_code VARCHAR(64),"
            "name VARCHAR(255),"
            "unit VARCHAR(32),"
            "category VARCHAR(64),"
            "unit_price NUMERIC(12,2),"
            "barcode VARCHAR(128),"
            "image_asset_id UUID,"
            "target_sku_id UUID,"
            "review_status VARCHAR(32) NOT NULL DEFAULT 'UNREVIEWED',"
            "apply_status VARCHAR(32) NOT NULL DEFAULT 'not_applied',"
            "apply_error_code VARCHAR(64),"
            "apply_error_message TEXT,"
            "dedupe_key VARCHAR(160),"
            "created_by UUID, updated_by UUID,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ,"
            "CONSTRAINT ck_intake_product_rows_apply_status "
            "CHECK (apply_status IN ('not_applied', 'applied', 'failed', 'skipped')))",

            # intake_validation_issues - staged validation findings
            f'CREATE TABLE IF NOT EXISTS "{ts}".intake_validation_issues ('
            "id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
            "tenant_id UUID NOT NULL,"
            f'workspace_id UUID NOT NULL REFERENCES "{ts}".intake_workspaces(id) ON DELETE CASCADE,'
            f'upload_id UUID REFERENCES "{ts}".intake_uploads(id) ON DELETE CASCADE,'
            f'row_id UUID REFERENCES "{ts}".intake_product_rows(id) ON DELETE CASCADE,'
            "source_row_number INTEGER,"
            "severity VARCHAR(16) NOT NULL,"
            "code VARCHAR(64) NOT NULL,"
            "field VARCHAR(128),"
            "source_header VARCHAR(255),"
            "message TEXT NOT NULL,"
            "is_blocking BOOLEAN NOT NULL DEFAULT false,"
            "resolved_at TIMESTAMPTZ,"
            "resolved_by UUID,"
            "created_by UUID, updated_by UUID,"
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
            "is_deleted BOOLEAN NOT NULL DEFAULT false,"
            "deleted_at TIMESTAMPTZ)",
        ]
        for ddl in tables:
            await db.execute(text(ddl))

        await db.execute(text(
            f'CREATE INDEX IF NOT EXISTS ix_inventory_reservations_order_id '
            f'ON "{ts}".inventory_reservations(order_id)'
        ))
        await db.execute(text(
            f'CREATE INDEX IF NOT EXISTS ix_inventory_reservations_sku_id '
            f'ON "{ts}".inventory_reservations(sku_id)'
        ))
        await db.execute(text(
            f'CREATE INDEX IF NOT EXISTS ix_inventory_reservations_status '
            f'ON "{ts}".inventory_reservations(status)'
        ))
        await db.execute(text(
            f'CREATE UNIQUE INDEX IF NOT EXISTS ux_inventory_reservations_active_order_item '
            f'ON "{ts}".inventory_reservations(order_item_id) WHERE status = \'reserved\''
        ))

        # Ledger immutability trigger.
        # MPANGO-TENANT-BOOTSTRAP-DB-AUTHORITY-R1: the shared guard function is
        # owned by the migration authority and was verified by the precondition
        # above; the tenant bootstrap must only REFERENCE it here, never
        # replace or re-own it.
        await db.execute(text(
            f'DROP TRIGGER IF EXISTS prevent_ledger_mod ON "{ts}".ledger_entries'
        ))
        await db.execute(text(
            f'CREATE TRIGGER prevent_ledger_mod '
            f'BEFORE UPDATE OR DELETE ON "{ts}".ledger_entries '
            f'FOR EACH ROW EXECUTE FUNCTION public.prevent_ledger_modification()'
        ))

        # --- Schema reconciliation ---
        # CREATE TABLE IF NOT EXISTS is a no-op for existing tables, even if
        # their column definitions diverge from the DDL above.  The blocks
        # below bridge the gap for tenant schemas that were bootstrapped by
        # an older version of this script (e.g. missing retailer_id on
        # payments, missing reporting views / matviews).

        # --- payments: reconcile retailer_id / transaction_id (mirrors 021) ---
        await _reconcile_payments(db, ts)

        # --- orders: reconcile canonical order_status enum values ---
        await _reconcile_order_status(db, ts)

        # --- retailer_prices: reconcile indexes (mirrors 017) ---
        await _reconcile_retailer_prices(db, ts)

        # --- reporting views / matviews (mirrors 012 + 013) ---
        await _reconcile_reporting(db, ts)

        # --- import_runs: reconcile indexes (mirrors 022) ---
        await _reconcile_import_runs(db, ts)

        # --- U4-C intake skeleton: reconcile indexes (mirrors 024) ---
        await _reconcile_intake_tables(db, ts)

        # --- DC-12R1-S1: retailer_operator RBAC + active-email index (mirrors 036) ---
        await _reconcile_rbac_s1(db, ts)

        # --- DC-12R1-S3-S2B-I1: payment_declarations + receipt_sequences + receipt_number index ---
        await _reconcile_s2b_i1(db, ts)

        # --- R2 C5/C7: hold contract (039-isomorphic, self-contained) ---
        await _reconcile_credit_holds(db, ts)

        # --- SKU-M1: reconcile bootstrap-only tenants that Alembic cannot see ---
        await _reconcile_catalog_identity(db, ts)

        await _reconcile_s1_pricing(db, ts)
        await _reconcile_product_images(db, ts)
        await _reconcile_order_negotiations(db, ts)
        await _reconcile_staff_authority(db, ts)
        await _reconcile_stock_approval(db, ts)
        await _reconcile_credential_epoch(db, ts)
        if not await db.scalar(text('SELECT to_regclass(:name) IS NOT NULL'),
                               {'name': f'"{ts}".opening_stock_records'}):
            for statement in OPENING_STOCK_DDL:
                await db.execute(text(statement.format(q=f'"{ts}"')))
        if not await opening_stock_catalog_present(db, ts):
            raise RuntimeError('OPENING_STOCK_CATALOG_UNVERIFIED')
        if not await db.scalar(text('SELECT to_regclass(:name) IS NOT NULL'),
                               {'name': f'"{ts}".inventory_pack_groups'}):
            for statement in PACK_INVENTORY_DDL:
                await db.execute(text(statement.format(q=f'"{ts}"')))
            await db.execute(text(PACK_PRICING_DDL.format(q=f'"{ts}"')))
        if not await pack_inventory_catalog_present(db, ts):
            raise RuntimeError('PACK_INVENTORY_CATALOG_UNVERIFIED')
        if not await pack_pricing_catalog_present(db, ts):
            raise RuntimeError('PACK_PRICING_CATALOG_UNVERIFIED')

        await db.commit()

    await engine.dispose()
    print(f"[bootstrap] Tenant schema '{ts}' ready ({len(tables)} tables, reconciled).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap a tenant schema")
    parser.add_argument("tenant_schema", help="Tenant schema name (e.g. t_dev)")
    parser.add_argument("--database-url", default=None,
                        help="Database URL (default: DATABASE_URL env var)")
    args = parser.parse_args()

    _add_backend_to_path()

    db_url = args.database_url or os.environ.get("DATABASE_URL", "")
    if not db_url:
        print("ERROR: DATABASE_URL not set and --database-url not provided", file=sys.stderr)
        sys.exit(1)

    asyncio.run(bootstrap(args.tenant_schema, db_url))


if __name__ == "__main__":
    main()
