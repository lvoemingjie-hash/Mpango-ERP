"""Explicit pack inventory bindings, pending bottle reservations and conversions."""
from uuid import UUID

from alembic import op
from sqlalchemy import text

from core.pack_inventory_ddl import PACK_INVENTORY_DDL, PACK_INVENTORY_REVISION


revision = PACK_INVENTORY_REVISION
down_revision = "047_owner_opening_stock"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    current, session, authority = bind.execute(text(
        "SELECT current_user,session_user,pg_get_userbyid(proowner) FROM pg_proc "
        "WHERE oid='public.prevent_ledger_modification()'::regprocedure"
    )).one()
    if current != session or current != authority or current == "mpango_app":
        raise RuntimeError("PACK_INVENTORY_MIGRATION_AUTHORITY_REQUIRED")

    registrations = bind.execute(text("""
        SELECT tr.tenant_schema,tr.wholesaler_id FROM public.tenant_registrations tr
        JOIN public.wholesalers w ON w.id=tr.wholesaler_id
        WHERE tr.is_deleted IS FALSE AND w.is_deleted IS FALSE AND tr.tenant_schema IS NOT NULL
        ORDER BY tr.tenant_schema
    """)).all()
    schemas = set()
    for schema, wholesaler_id in registrations:
        if schema != "t_" + UUID(str(wholesaler_id)).hex or schema in schemas:
            raise RuntimeError("PACK_INVENTORY_TENANT_REGISTRY_MISMATCH")
        schemas.add(schema)
    if bind.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='t_dev' AND c.relname='inventory_reservations' AND c.relkind='r'
        )
    """)).scalar():
        schemas.add("t_dev")

    for schema in sorted(schemas):
        if bind.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname=:s"),
                        {"s": schema}).scalar() != "mpango_app":
            raise RuntimeError("PACK_INVENTORY_TENANT_OWNER_MISMATCH")
        with bind.begin_nested():
            bind.execute(text("SET LOCAL ROLE mpango_app"))
            for statement in PACK_INVENTORY_DDL:
                bind.execute(text(statement.format(q=f'"{schema}"')))
            bind.execute(text("RESET ROLE"))


def downgrade():
    raise RuntimeError("048 is forward-only: preserve physical conversion and reservation history")
