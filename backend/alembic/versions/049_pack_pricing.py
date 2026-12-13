"""Add dormant, versioned pricing policies without repricing any sales."""
from uuid import UUID

from alembic import op
from sqlalchemy import text

from core.pack_pricing_ddl import PACK_PRICING_DDL, PACK_PRICING_REVISION

revision = PACK_PRICING_REVISION
down_revision = '048_pack_inventory'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    current, session, authority = bind.execute(text(
        "SELECT current_user,session_user,pg_get_userbyid(proowner) FROM pg_proc "
        "WHERE oid='public.prevent_ledger_modification()'::regprocedure"
    )).one()
    if current != session or current != authority or current == 'mpango_app':
        raise RuntimeError('PACK_PRICING_MIGRATION_AUTHORITY_REQUIRED')

    schemas = set()
    for schema, tenant in bind.execute(text('''
        SELECT tr.tenant_schema,tr.wholesaler_id FROM public.tenant_registrations tr
        JOIN public.wholesalers w ON w.id=tr.wholesaler_id
        WHERE tr.is_deleted IS FALSE AND w.is_deleted IS FALSE AND tr.tenant_schema IS NOT NULL
    ''')):
        if schema != 't_' + UUID(str(tenant)).hex or schema in schemas:
            raise RuntimeError('PACK_PRICING_TENANT_REGISTRY_MISMATCH')
        schemas.add(schema)
    if bind.scalar(text("SELECT to_regclass('t_dev.inventory_pack_groups') IS NOT NULL")):
        schemas.add('t_dev')

    for schema in sorted(schemas):
        owned = bind.scalar(text('''
            SELECT n.nspowner=c.relowner AND pg_get_userbyid(n.nspowner)='mpango_app'
            FROM pg_namespace n JOIN pg_class c ON c.relnamespace=n.oid
            WHERE n.nspname=:schema AND c.relname='inventory_pack_groups' AND c.relkind='r'
        '''), {'schema': schema})
        if not owned:
            raise RuntimeError('PACK_PRICING_TENANT_OWNER_OR_TABLE_MISMATCH')
        with bind.begin_nested():
            bind.execute(text('SET LOCAL ROLE mpango_app'))
            bind.execute(text(PACK_PRICING_DDL.format(q=f'"{schema}"')))
            bind.execute(text('RESET ROLE'))


def downgrade():
    raise RuntimeError('049 is forward-only: preserve pricing policy and revision history')
