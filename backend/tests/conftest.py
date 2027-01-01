"""
Pytest configuration and fixtures for Mpango ERP backend tests.

S2.5: Uses strong SECRET_KEY for testing to pass security validation.
S5-OPS: Robust async_session fixture for complex transaction tests (S5-A/S5-B).
"""
import os
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import pytest
import pytest_asyncio
from dotenv import dotenv_values

def _load_test_env_defaults() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    project_root = backend_dir.parent
    env_candidates = (
        backend_dir / ".env.test",
        backend_dir / ".env",
        project_root / ".env",
    )
    for env_path in env_candidates:
        if not env_path.is_file():
            continue
        for key, value in dotenv_values(env_path).items():
            if value is not None:
                os.environ.setdefault(key, value)


def _build_database_url_from_postgres_env() -> str:
    user = os.environ.get("POSTGRES_USER", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    host = os.environ.get("POSTGRES_HOST", "postgres")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "mpango_erp")
    return (
        f"postgresql://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{database}"
    )


def _resolve_test_database_url() -> str:
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    if os.environ.get("POSTGRES_USER") or os.environ.get("POSTGRES_PASSWORD"):
        return _build_database_url_from_postgres_env()
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    return _build_database_url_from_postgres_env()


def _build_test_reporting_database_url(database_url: str) -> str:
    parsed = urlparse(
        database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    host = parsed.hostname or "postgres"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    password = quote_plus(os.environ["REPORTING_USER_PASSWORD"])
    return parsed._replace(
        scheme="postgresql+asyncpg",
        netloc=f"reporting_user:{password}@{host}",
    ).geturl()


# S2.5: Set test environment variables before importing settings.
# S8-SEC: Load local test env defaults, then resolve the final DB URL.
_load_test_env_defaults()
os.environ["DATABASE_URL"] = _resolve_test_database_url()
os.environ.setdefault("REPORTING_USER_PASSWORD", os.environ.get("POSTGRES_PASSWORD", "postgres"))
# R1R1: an explicitly-empty canonical reporting credential is a named,
# write-free, echo-free suite-level refusal - it must surface as itself,
# not as a downstream DSN parse failure (negative control: CE).
if os.environ["REPORTING_USER_PASSWORD"] == "":
    raise RuntimeError(
        "TEST_REPORTING_PREAUTH_REFUSED_EMPTY_CREDENTIAL: "
        "REPORTING_USER_PASSWORD is explicitly empty; refusing to build the "
        "reporting DSN or run any test against an unset credential - this "
        "suite never alters roles and never echoes credential values")
os.environ["REPORTING_DATABASE_URL"] = os.environ.get(
    "TEST_REPORTING_DATABASE_URL",
    _build_test_reporting_database_url(os.environ["DATABASE_URL"]),
)
# S5/E1: deterministic tenant context used by tenant-guarded order/ledger tests
os.environ.setdefault("TEST_TENANT_SCHEMA", "t_test")
# Generate a deterministic but non-real test SECRET_KEY (passes 32-char + no-weak-substring validation)
import hashlib as _hashlib
_TEST_SECRET = _hashlib.sha256(b"mpango-test-runner-key-not-for-production").hexdigest()
os.environ.setdefault("SECRET_KEY", _TEST_SECRET)
os.environ.setdefault("MPANGO_ENV", "test")
os.environ.setdefault("REDIS_URL", f"redis://{os.environ.get('REDIS_HOST', 'redis')}:6379/0")


from typing import AsyncGenerator
from sqlalchemy import text, event
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import AsyncSessionLocal, async_engine
from tests.async_test_utils import record_shared_test_pool


@event.listens_for(async_engine.sync_engine, "connect")
def _record_test_connection_loop(dbapi_connection, connection_record):
    import asyncio
    record_shared_test_pool(async_engine, asyncio.get_running_loop())


TEST_TENANT_SCHEMA = os.environ.get("TEST_TENANT_SCHEMA", "t_test")
TEST_TENANT_ID = os.environ.get("TEST_TENANT_ID", "11111111-1111-1111-1111-111111111111")
_REPORTING_ROLE_REPAIR_REFUSED = "TEST_REPORTING_ROLE_REPAIR_REFUSED_NON_TEST_DB"
_REPORTING_ROLE_REPAIR_ALLOWED_HOSTS = {
    "127.0.0.1",
    "localhost",
    "postgres",
    "mpango_postgres",  # documented local/CI test Postgres service name
}


def _assert_reporting_role_repair_test_db_guard() -> None:
    if os.environ.get("MPANGO_ENV") != "test":
        raise RuntimeError(_REPORTING_ROLE_REPAIR_REFUSED)

    database_url = os.environ.get("DATABASE_URL", "")
    database_url_host = urlparse(database_url).hostname
    postgres_host = os.environ.get("POSTGRES_HOST")
    hosts = [database_url_host]
    if postgres_host:
        hosts.append(postgres_host)

    if not hosts or any(host not in _REPORTING_ROLE_REPAIR_ALLOWED_HOSTS for host in hosts):
        raise RuntimeError(_REPORTING_ROLE_REPAIR_REFUSED)


def _prove_reporting_credentials(phase: str) -> None:
    """Read-only proof that the canonical reporting DSN authenticates.

    Connects as reporting_user with REPORTING_USER_PASSWORD to the runtime
    database and proves current_user.  No role is ever altered: provisioning
    reporting_user with the canonical credential is the migration 011 /
    task-environment contract, not a test-side write.  Failures are named
    refusals and never contain credential values.
    """
    import psycopg2

    reporting_password = os.environ["REPORTING_USER_PASSWORD"]
    runtime_parsed = urlparse(
        os.environ.get("DATABASE_URL", "").replace(
            "postgresql+asyncpg://", "postgresql://", 1)
    )
    host = runtime_parsed.hostname or "postgres"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if runtime_parsed.port is not None:
        host = f"{host}:{runtime_parsed.port}"
    dsn = (
        f"postgresql://reporting_user:{quote_plus(reporting_password)}@"
        f"{host}/{runtime_parsed.path.lstrip('/')}"
    )
    try:
        conn = psycopg2.connect(dsn, connect_timeout=10)
    except Exception as exc:
        raise RuntimeError(
            f"TEST_REPORTING_PREAUTH_{phase.upper()}_FAILED: the canonical "
            "reporting DSN did not authenticate ("
            f"{type(exc).__name__}); reporting_user must be provisioned with "
            "REPORTING_USER_PASSWORD by migration 011 / the task environment "
            "- this fixture is read-only and never alters roles"
        ) from exc
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT current_user")
            (proved_user,) = cursor.fetchone()
    finally:
        conn.close()
    if proved_user != "reporting_user":
        raise RuntimeError(
            f"TEST_REPORTING_PREAUTH_{phase.upper()}_FAILED: the canonical "
            f"reporting DSN authenticated as {proved_user!r}, not "
            "'reporting_user'"
        )


@pytest_asyncio.fixture(scope="session")
async def ensure_reporting_user_password():
    """Prove the canonical reporting credential - never write it.

    Read-only pre-authentication (CTO-AUTH-...-R2C-R1): before any test
    runs, the task's canonical reporting DSN must already authenticate as
    reporting_user against the runtime database.  The fixture performs NO
    global role write of any kind; when tests legitimately mutate the
    shared reporting identity they own its capture/restore themselves
    (test_combined_setup_authority_contract / test_runtime_readiness_gate
    restore the original pg_authid verifier byte-for-byte through the
    short-lived task cluster-admin connection).  At session end a fresh
    connection re-proves the same credential - a read-only net-zero drift
    check, still without altering anything."""
    reporting_password = os.environ.get("REPORTING_USER_PASSWORD")
    if reporting_password is None:
        raise RuntimeError(
            "TEST_REPORTING_PREAUTH_REFUSED_UNSET: REPORTING_USER_PASSWORD "
            "is not set; the canonical reporting credential must be "
            "provisioned (migration 011 / the task environment) before any "
            "reporting test runs - this fixture is read-only and never "
            "alters roles")
    if reporting_password == "":
        raise RuntimeError(
            "TEST_REPORTING_PREAUTH_REFUSED_EMPTY_CREDENTIAL: "
            "REPORTING_USER_PASSWORD is explicitly empty; refusing to run "
            "against an unset credential - this fixture is read-only and "
            "never alters roles")
    _assert_reporting_role_repair_test_db_guard()

    _prove_reporting_credentials("preauth")

    yield

    _prove_reporting_credentials("postsession")


class TestLedgerGuardAuthorityError(RuntimeError):
    """The live database violates the test-fixture ledger-guard authority contract.

    Raised fail-closed by _assert_test_ledger_guard_contract before the
    fixture issues ANY statement, so a topology in which the test runtime
    role would have to create, replace or re-own the migration-owned
    ``public.prevent_ledger_modification()`` can never touch the database.
    """


async def _assert_test_ledger_guard_contract(session: AsyncSession) -> None:
    """Read-only proof that this fixture may run against the live database.

    Mirrors the product DB-authority contract enforced by
    scripts/provision_runtime_db_roles.py: the migration authority (the
    database owner) exclusively owns ``public.prevent_ledger_modification()``
    and the test runtime role only ever EXECUTEs it from tenant triggers.
    Every statement below is a pure catalog SELECT, so asserting the contract
    can never itself violate it.
    """
    guard_rows = (await session.execute(text("""
        SELECT p.oid::text AS function_oid,
               pg_get_userbyid(p.proowner) AS owner,
               format_type(p.prorettype, NULL) AS return_type,
               pg_get_function_identity_arguments(p.oid) AS identity_arguments,
               (SELECT pg_get_userbyid(datdba) FROM pg_database
                WHERE datname = current_database()) AS database_owner,
               current_user AS runtime_role,
               COALESCE((SELECT rolsuper FROM pg_roles
                         WHERE rolname = current_user), false) AS runtime_superuser,
               has_schema_privilege(current_user, 'public', 'CREATE')
                   AS runtime_public_create,
               has_function_privilege(current_user, p.oid, 'EXECUTE')
                   AS runtime_guard_execute,
               pg_has_role(current_user, pg_get_userbyid(p.proowner), 'MEMBER')
                   OR pg_has_role(current_user, pg_get_userbyid(p.proowner), 'USAGE')
                   AS runtime_member_of_owner
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname = 'prevent_ledger_modification'
    """))).mappings().all()

    if not guard_rows:
        raise TestLedgerGuardAuthorityError(
            "TEST_LEDGER_GUARD_AUTHORITY: public.prevent_ledger_modification() "
            "is missing — the migration-owned guard must already exist "
            "(migrations run as the migration authority); the test runtime "
            "role never creates or replaces it"
        )
    if len(guard_rows) > 1:
        raise TestLedgerGuardAuthorityError(
            "TEST_LEDGER_GUARD_AUTHORITY: expected exactly one "
            f"public.prevent_ledger_modification(), found {len(guard_rows)} "
            "overloads"
        )
    guard = guard_rows[0]
    violations = []
    if guard["return_type"] != "trigger" or guard["identity_arguments"].strip() != "":
        violations.append(
            f"guard shape is not a zero-argument trigger function "
            f"(args={guard['identity_arguments']!r}, "
            f"returns={guard['return_type']!r})"
        )
    if guard["owner"] != guard["database_owner"]:
        violations.append(
            f"guard owner {guard['owner']!r} is not the database owner "
            f"/migration authority {guard['database_owner']!r}"
        )
    if guard["runtime_role"] == guard["owner"]:
        violations.append(
            f"runtime role {guard['runtime_role']!r} IS the guard owner"
        )
    if guard["runtime_superuser"]:
        violations.append(
            f"runtime role {guard['runtime_role']!r} is a superuser"
        )
    if guard["runtime_member_of_owner"]:
        violations.append(
            f"runtime role {guard['runtime_role']!r} holds membership in the "
            "guard owner role"
        )
    if guard["runtime_public_create"]:
        violations.append(
            f"runtime role {guard['runtime_role']!r} holds CREATE on schema "
            "public"
        )
    if not guard["runtime_guard_execute"]:
        violations.append(
            f"runtime role {guard['runtime_role']!r} lacks EXECUTE on the "
            "guard function; tenant triggers could not fire"
        )
    if violations:
        raise TestLedgerGuardAuthorityError(
            "TEST_LEDGER_GUARD_AUTHORITY: live database topology violates "
            "the test-fixture authority contract: " + "; ".join(violations)
        )


# Column contract the ``skus`` compat statement in _bootstrap_tenant_test_schema
# establishes for a lightweight (pre-039) test schema: the catalog type name
# and, where one is required, the catalog form of the default expression.
_SKUS_COMPAT_COLUMNS = {
    "name": ("character varying(255)", None),
    "unit": ("character varying(32)", "'unit'::character varying"),
    "category": ("character varying(64)", None),
}
_SKUS_COMPAT_ALTER = (
    "ALTER COLUMN name TYPE VARCHAR(255), "
    "ALTER COLUMN unit TYPE VARCHAR(32), "
    "ALTER COLUMN unit SET DEFAULT 'unit', "
    "ALTER COLUMN category TYPE VARCHAR(64)"
)


async def _skus_compat_repairs(session: AsyncSession, tenant_schema: str) -> list[str]:
    """Compat sub-commands the live ``skus`` columns still need (read-only).

    Migration 047 installs the tenant guard ``opening_sku_changed`` with an
    ``UPDATE OF`` column list that names ``skus.unit``; PostgreSQL refuses
    ``ALTER COLUMN ... TYPE`` on a column used in a trigger definition.  A
    formally bootstrapped schema already carries _SKUS_COMPAT_COLUMNS, so the
    compat ALTER is redundant there.  Nothing is skipped without checking the
    live catalog: only the sub-commands that would change something are
    returned, and a guarded schema that really deviates keeps failing with
    PostgreSQL's own error.  An unexpected shape (a column or the table
    missing) returns the original statement so PostgreSQL reports it as before.
    """
    columns = ", ".join(f"'{column}'" for column in _SKUS_COMPAT_COLUMNS)
    rows = (await session.execute(text(f"""
        SELECT a.attname,
               format_type(a.atttypid, a.atttypmod) AS data_type,
               pg_get_expr(d.adbin, d.adrelid) AS default_expr
          FROM pg_attribute a
          LEFT JOIN pg_attrdef d
                 ON d.adrelid = a.attrelid AND d.adnum = a.attnum
         WHERE a.attrelid = to_regclass(:relation)
           AND a.attname IN ({columns})
           AND a.attnum > 0 AND NOT a.attisdropped
    """), {"relation": f'"{tenant_schema}".skus'})).mappings().all()
    live = {row["attname"]: (row["data_type"], row["default_expr"]) for row in rows}
    if set(live) != set(_SKUS_COMPAT_COLUMNS):
        return [_SKUS_COMPAT_ALTER]
    repairs = []
    for column, (data_type, default_expr) in _SKUS_COMPAT_COLUMNS.items():
        actual_type, actual_default = live[column]
        if actual_type != data_type:
            repairs.append(f"ALTER COLUMN {column} TYPE {data_type}")
        if default_expr is not None and actual_default != default_expr:
            repairs.append(f"ALTER COLUMN {column} SET DEFAULT {default_expr}")
    return repairs


async def _bootstrap_tenant_test_schema(session: AsyncSession, tenant_schema: str) -> None:
    """Ensure tenant test schema/tables exist for S5 order+ledger integration tests."""
    # Fail-closed authority contract BEFORE any write: no CREATE SCHEMA, no
    # tenant DDL and no trigger DDL may run unless the live topology proves
    # the runtime role never has to touch the migration-owned public guard.
    await _assert_test_ledger_guard_contract(session)

    await session.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{tenant_schema}"'))
    await session.execute(text(f'SET search_path TO "{tenant_schema}", public'))

    await session.execute(text("""
        DO $$ BEGIN
            CREATE TYPE order_status AS ENUM (
                'draft',
                'confirmed',
                'partially_paid',
                'paid',
                'fulfilled',
                'cancelled',
                'voided',
                'returned'
            );
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """))
    await session.execute(text("ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'returned'"))

    await session.execute(text("""
        DO $$ BEGIN
            CREATE TYPE account_type AS ENUM ('receivable', 'revenue', 'cash', 'liability');
        EXCEPTION
            WHEN duplicate_object THEN null;
        END $$;
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".catalog_products (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name VARCHAR(255) NOT NULL,
            description TEXT,
            category VARCHAR(64),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".orders (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            wholesaler_id UUID NOT NULL,
            retailer_id UUID NOT NULL,
            status order_status NOT NULL DEFAULT 'draft',
            total_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            notes TEXT,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".order_credit_holds (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL UNIQUE
                REFERENCES "{tenant_schema}".orders(id) ON DELETE RESTRICT,
            amount NUMERIC(12, 2) NOT NULL,
            remaining_amount NUMERIC(12, 2) NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
            created_by UUID,
            updated_by UUID,
            CONSTRAINT ck_order_credit_holds_status CHECK (
                status IN ('active', 'released', 'settled', 'converted')),
            CONSTRAINT ck_order_credit_holds_amount_positive CHECK (amount > 0),
            CONSTRAINT ck_order_credit_holds_remaining_cap CHECK (
                remaining_amount <= amount),
            CONSTRAINT ck_order_credit_holds_lifecycle_shape CHECK (
                (status = 'active' AND remaining_amount > 0)
                OR (status IN ('released', 'settled', 'converted')
                    AND remaining_amount = 0))
        )
    """))
    await session.execute(text(
        f'CREATE INDEX IF NOT EXISTS ix_order_credit_holds_active '
        f'ON "{tenant_schema}".order_credit_holds (order_id) '
        f"WHERE status = 'active'"))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".order_items (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL REFERENCES "{tenant_schema}".orders(id) ON DELETE CASCADE,
            product_name TEXT NOT NULL,
            sku_code VARCHAR(64) NOT NULL,
            sellable_unit_id UUID,
            identity_status VARCHAR(32) NOT NULL DEFAULT 'legacy',
            unit_snapshot VARCHAR(32),
            quantity INTEGER NOT NULL,
            unit_price NUMERIC(12, 2) NOT NULL,
            subtotal NUMERIC(12, 2) NOT NULL,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".ledger_entries (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            transaction_date TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            account_type account_type NOT NULL,
            amount NUMERIC(20, 4) NOT NULL,
            reference_type VARCHAR(50) NOT NULL,
            reference_id UUID NOT NULL,
            description TEXT,
            entry_version INTEGER NOT NULL DEFAULT 1,
            hash VARCHAR(64),
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".payments (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL REFERENCES "{tenant_schema}".orders(id) ON DELETE CASCADE,
            retailer_id UUID NOT NULL,
            transaction_id VARCHAR(64),
            amount NUMERIC(12, 2) NOT NULL,
            method VARCHAR(32) NOT NULL,
            status VARCHAR(32) NOT NULL,
            idempotency_key VARCHAR(64) UNIQUE,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_orders_wholesaler_id ON "{tenant_schema}".orders(wholesaler_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_orders_retailer_id ON "{tenant_schema}".orders(retailer_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_orders_status ON "{tenant_schema}".orders(status)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_orders_created_at ON "{tenant_schema}".orders(created_at)
    """))

    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_order_items_order_id ON "{tenant_schema}".order_items(order_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_order_items_sku_code ON "{tenant_schema}".order_items(sku_code)
    """))

    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_ledger_entries_reference
        ON "{tenant_schema}".ledger_entries(reference_type, reference_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_ledger_entries_account_type
        ON "{tenant_schema}".ledger_entries(account_type)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_ledger_entries_transaction_date
        ON "{tenant_schema}".ledger_entries(transaction_date)
    """))

    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_payments_order_id
        ON "{tenant_schema}".payments(order_id)
    """))
    await session.execute(text(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_payments_transaction_id
        ON "{tenant_schema}".payments(transaction_id)
        WHERE transaction_id IS NOT NULL
    """))

    # Phase 3: SKUs, inventory, and retailer pricing tables
    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".skus (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            catalog_product_id UUID NOT NULL REFERENCES "{tenant_schema}".catalog_products(id) ON DELETE RESTRICT,
            sku_code VARCHAR(64) NOT NULL UNIQUE,
            name VARCHAR(255) NOT NULL,
            description TEXT,
            unit VARCHAR(32) NOT NULL DEFAULT 'unit',
            package_quantity NUMERIC(12, 3) NOT NULL DEFAULT 1.000,
            category VARCHAR(64),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))
    for repair in await _skus_compat_repairs(session, tenant_schema):
        await session.execute(text(f'ALTER TABLE "{tenant_schema}".skus {repair}'))

    # Upgrade a pre-existing lightweight test schema without guessing SKU identity.
    await session.execute(text(f'''
        ALTER TABLE "{tenant_schema}".skus
            ADD COLUMN IF NOT EXISTS catalog_product_id UUID,
            ADD COLUMN IF NOT EXISTS package_quantity NUMERIC(12, 3) NOT NULL DEFAULT 1.000
    '''))
    await session.execute(text(f'''
        INSERT INTO "{tenant_schema}".catalog_products
            (id, name, description, category, is_active, is_deleted, deleted_at,
             created_by, updated_by, created_at, updated_at)
        SELECT id, name, description, category, is_active, is_deleted, deleted_at,
               created_by, updated_by, created_at, updated_at
          FROM "{tenant_schema}".skus
         WHERE catalog_product_id IS NULL
        ON CONFLICT (id) DO NOTHING
    '''))
    await session.execute(text(f'''
        UPDATE "{tenant_schema}".skus
           SET catalog_product_id = id
         WHERE catalog_product_id IS NULL
    '''))
    await session.execute(text(f'''
        ALTER TABLE "{tenant_schema}".skus
            ALTER COLUMN catalog_product_id SET NOT NULL
    '''))
    await session.execute(text(f'''
        ALTER TABLE "{tenant_schema}".order_items
            ADD COLUMN IF NOT EXISTS sellable_unit_id UUID,
            ADD COLUMN IF NOT EXISTS identity_status VARCHAR(32) NOT NULL DEFAULT 'legacy',
            ADD COLUMN IF NOT EXISTS unit_snapshot VARCHAR(32)
    '''))
    await session.execute(text(f'''
        DO $$ BEGIN
            ALTER TABLE "{tenant_schema}".skus
                ADD CONSTRAINT fk_skus_catalog_product
                FOREIGN KEY (catalog_product_id)
                REFERENCES "{tenant_schema}".catalog_products(id) ON DELETE RESTRICT;
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    '''))
    await session.execute(text(f'''
        DO $$ BEGIN
            ALTER TABLE "{tenant_schema}".skus
                ADD CONSTRAINT ck_skus_package_quantity_positive CHECK (package_quantity > 0);
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    '''))
    await session.execute(text(f'''
        DO $$ BEGIN
            ALTER TABLE "{tenant_schema}".order_items
                ADD CONSTRAINT fk_order_items_sellable_unit
                FOREIGN KEY (sellable_unit_id)
                REFERENCES "{tenant_schema}".skus(id) ON DELETE RESTRICT;
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    '''))
    await session.execute(text(f'''
        DO $$ BEGIN
            ALTER TABLE "{tenant_schema}".order_items
                ADD CONSTRAINT ck_order_items_identity_status
                CHECK (identity_status IN ('legacy', 'linked_legacy', 'stable'));
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    '''))
    await session.execute(text(f'''
        DO $$ BEGIN
            ALTER TABLE "{tenant_schema}".order_items
                ADD CONSTRAINT ck_order_items_identity_shape CHECK (
                    (identity_status = 'legacy' AND sellable_unit_id IS NULL) OR
                    (identity_status = 'linked_legacy' AND sellable_unit_id IS NOT NULL) OR
                    (identity_status = 'stable' AND sellable_unit_id IS NOT NULL AND unit_snapshot IS NOT NULL)
                );
        EXCEPTION WHEN duplicate_object THEN NULL; END $$
    '''))
    await session.execute(text(f'''
        CREATE INDEX IF NOT EXISTS ix_skus_catalog_product_id
        ON "{tenant_schema}".skus(catalog_product_id)
    '''))
    await session.execute(text(f'''
        CREATE INDEX IF NOT EXISTS ix_order_items_sellable_unit_id
        ON "{tenant_schema}".order_items(sellable_unit_id)
    '''))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".inventory_stocks (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            sku_id UUID NOT NULL,
            quantity_on_hand NUMERIC(12, 2) NOT NULL DEFAULT 0,
            quantity_reserved NUMERIC(12, 2) NOT NULL DEFAULT 0,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        ALTER TABLE "{tenant_schema}".inventory_stocks
        ADD COLUMN IF NOT EXISTS quantity_reserved NUMERIC(12, 2) NOT NULL DEFAULT 0
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".inventory_movements (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            sku_id UUID NOT NULL,
            movement_type VARCHAR(32) NOT NULL,
            quantity NUMERIC(12, 2) NOT NULL,
            quantity_before NUMERIC(12, 2) NOT NULL,
            quantity_after NUMERIC(12, 2) NOT NULL,
            reason TEXT,
            reference_type VARCHAR(50),
            reference_id UUID,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".inventory_reservations (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id UUID NOT NULL REFERENCES "{tenant_schema}".orders(id) ON DELETE CASCADE,
            order_item_id UUID NOT NULL REFERENCES "{tenant_schema}".order_items(id) ON DELETE CASCADE,
            sku_id UUID NOT NULL REFERENCES "{tenant_schema}".skus(id) ON DELETE CASCADE,
            sku_code VARCHAR(64) NOT NULL,
            quantity NUMERIC(12, 2) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'reserved',
            reserved_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            consumed_at TIMESTAMP WITH TIME ZONE,
            released_at TIMESTAMP WITH TIME ZONE,
            reference_type VARCHAR(50) NOT NULL DEFAULT 'order',
            reference_id UUID NOT NULL,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_inventory_reservations_quantity_positive CHECK (quantity > 0),
            CONSTRAINT ck_inventory_reservations_status
                CHECK (status IN ('reserved', 'consumed', 'released'))
        )
    """))

    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_inventory_reservations_order_id
        ON "{tenant_schema}".inventory_reservations(order_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_inventory_reservations_sku_id
        ON "{tenant_schema}".inventory_reservations(sku_id)
    """))
    await session.execute(text(f"""
        CREATE INDEX IF NOT EXISTS ix_inventory_reservations_status
        ON "{tenant_schema}".inventory_reservations(status)
    """))
    await session.execute(text(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_inventory_reservations_active_order_item
        ON "{tenant_schema}".inventory_reservations(order_item_id)
        WHERE status = 'reserved'
    """))

    await session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS "{tenant_schema}".retailer_prices (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            retailer_id UUID NOT NULL,
            sku_id UUID NOT NULL,
            price NUMERIC(12, 2) NOT NULL CHECK (price > 0),
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            deleted_at TIMESTAMP WITH TIME ZONE,
            created_by UUID,
            updated_by UUID,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (retailer_id, sku_id)
        )
    """))

    # The shared guard public.prevent_ledger_modification() is created by
    # migration 010 and owned by the migration authority (the database
    # owner).  The test runtime role must never CREATE OR REPLACE it — the
    # read-only authority assertion above proved the migration topology
    # already provides it; tenant triggers only ever EXECUTE it.

    await session.execute(text(f"""
        DROP TRIGGER IF EXISTS prevent_ledger_mod
        ON "{tenant_schema}".ledger_entries
    """))
    await session.execute(text(f"""
        DROP TRIGGER IF EXISTS prevent_ledger_modification_trigger
        ON "{tenant_schema}".ledger_entries
    """))
    await session.execute(text(f"""
        CREATE TRIGGER prevent_ledger_modification_trigger
        BEFORE UPDATE OR DELETE ON "{tenant_schema}".ledger_entries
        FOR EACH ROW
        EXECUTE FUNCTION public.prevent_ledger_modification()
    """))


# ---------------------------------------------------------------------------
# S5-OPS: Robust async_session with search_path re-set after commit
# ---------------------------------------------------------------------------
# Problem: SET LOCAL search_path only lasts until the current transaction
# ends.  Tests that call session.commit() (e.g. test_invariant_violation_
# confirm_zero_total, test_void_vs_cancel_rules) start a new transaction
# and lose the tenant search_path, causing "relation does not exist" errors.
#
# Fix: Use an "after_begin" event listener that automatically re-sets the
# search_path whenever a new transaction begins on the session.
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(scope="function")
async def async_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Provide an async database session for tests.

    Uses the test database configured in DATABASE_URL environment variable.
    Each test gets a fresh session that is rolled back after the test.

    For S5-A/S5-B tests: Uses t_test tenant schema for order and ledger tests.

    Guarantees:
    - search_path is set to t_test on EVERY new transaction (survives commit)
    - Session is always rolled back + closed, even on unhandled exceptions
    - Event loop stays alive across the full test suite (session-scoped loop)
    """
    tenant_schema = TEST_TENANT_SCHEMA
    tenant_id = TEST_TENANT_ID

    async with AsyncSessionLocal() as setup_session:
        setup_session.info["tenant_schema"] = tenant_schema
        setup_session.info["tenant_id"] = tenant_id

        # Ensure schema + S5 tables/types/triggers exist (idempotent)
        await _bootstrap_tenant_test_schema(setup_session, tenant_schema)

        # Hard test isolation: remove S5 state machine / ledger rows per test
        await setup_session.execute(
            text(
                f'TRUNCATE TABLE "{tenant_schema}".order_items, '
                f'"{tenant_schema}".payments, '
                f'"{tenant_schema}".ledger_entries, '
                f'"{tenant_schema}".orders '
                "RESTART IDENTITY CASCADE"
            )
        )
        await setup_session.commit()

    # DDL/truncation can invalidate asyncpg prepared statements. Yield a fresh
    # test session so cached setup plans cannot leak into assertions.
    await async_engine.dispose()

    async with AsyncSessionLocal() as session:
        # Store tenant info on the session for middleware / helpers
        session.info["tenant_schema"] = tenant_schema
        session.info["tenant_id"] = tenant_id

        # --- search_path helper -------------------------------------------
        async def _set_search_path(sess: AsyncSession) -> None:
            """Set search_path for the current transaction."""
            await sess.execute(
                text(f'SET LOCAL search_path TO "{tenant_schema}", public')
            )

        # Set search_path for the initial transaction
        await _set_search_path(session)

        # S5-OPS: Register a listener so search_path is re-applied after
        # every commit (which starts a new implicit transaction).
        sync_session = session.sync_session

        @event.listens_for(sync_session, "after_begin")
        def _after_begin(sess, transaction, connection):
            """Re-set search_path whenever a new transaction begins."""
            # We schedule the SET LOCAL via the connection so it runs inside
            # the new transaction that just started.
            connection.execute(
                text(f'SET LOCAL search_path TO "{tenant_schema}", public')
            )

        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        else:
            # Always rollback to ensure test isolation
            await session.rollback()
        finally:
            # Remove the listener to avoid leaking across tests
            event.remove(sync_session, "after_begin", _after_begin)
            await session.close()
            await async_engine.dispose()


@pytest.fixture
def admission_test_tenant():
    """Opt into the provisioned test tenant, including already cached settings."""
    from sqlalchemy.engine import make_url

    import main
    from core.config import get_settings
    from database.reporting_session import reporting_engine

    env = os.environ
    schema = TEST_TENANT_SCHEMA
    settings = get_settings()
    field = "DEFAULT_TENANT_SCHEMA"
    default = type(settings).model_fields[field].default
    if (
        schema != "t_test"
        or env.get("TEST_TENANT_SCHEMA") != schema
        or env.get("CI_TEST_TENANT_SCHEMA", schema) != schema
        or env.get(field, schema) != schema
        or settings is not main.settings
        or settings.DEFAULT_TENANT_SCHEMA != (
            schema if field in settings.model_fields_set else default
        )
    ):
        pytest.fail("Admission test tenant configuration conflict")

    for role, name, engine in (
        ("mpango_app", "DATABASE_URL", async_engine),
        ("reporting_user", "REPORTING_DATABASE_URL", reporting_engine),
    ):
        supplied = env.get("TEST_" + name)
        url = engine.url
        if not (
            supplied and supplied == env.get(name)
            and make_url(supplied).set(drivername="postgresql+asyncpg") == url
            and url.username == role
            and url.database == env.get("CI_TEST_DB") == "test_ci_mpango"
            and url.host == env.get("CI_PG_HOST") == "127.0.0.1"
            and str(url.port) == env.get("CI_PG_PORT")
            and url.password
        ):
            pytest.fail("Admission test database binding mismatch")

    cache = urlparse(settings.REDIS_URL)
    if not (
        settings.DATABASE_URL == env["DATABASE_URL"]
        and settings.REDIS_URL == env.get("REDIS_URL") == env.get("CI_REDIS_URL")
        and cache.hostname == "127.0.0.1"
        and str(cache.port) == env.get("CI_REDIS_PORT")
        and cache.password
    ):
        pytest.fail("Admission test runtime binding mismatch")

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(field, schema)
        # Restore the cached value without changing Pydantic's explicit field set.
        patch.setitem(vars(settings), field, schema)
        yield


@pytest_asyncio.fixture
async def admitted_app(admission_test_tenant):
    """One real startup and shutdown per opted-in HTTP test on its pytest loop."""
    import httpx

    import main
    from core.governance.registry import get_resolver, register_resolver

    app = main.app
    previous = main._job_queue, main._shutdown_event, main._shutdown_task, main._shutdown_loop
    resolver = get_resolver()
    assert getattr(app.state, "admitting", None) is None
    assert main._job_queue is None or main._job_queue.state.value == "CLOSED"
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                assert (await client.get("/readyz")).status_code == 200
            yield app
    finally:
        register_resolver(resolver)
        if main._job_queue is not previous[0]:
            assert main._job_queue.state.value == "CLOSED"
            assert not await main._job_queue.admission_ready()
        main._job_queue, main._shutdown_event, main._shutdown_task, main._shutdown_loop = previous
