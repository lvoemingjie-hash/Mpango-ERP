"""Owner opening-stock evidence, empty on upgrade; never backfill eligibility."""
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from core.opening_stock_ddl import OPENING_STOCK_DDL, OPENING_STOCK_REVISION

revision = OPENING_STOCK_REVISION
down_revision = '046_staff_credential_recovery'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    current, session, authority = bind.execute(sa.text(
        'SELECT current_user,session_user,pg_get_userbyid(proowner) FROM pg_proc '
        "WHERE oid='public.prevent_ledger_modification()'::regprocedure"
    )).one()
    if current != session or current != authority or current == 'mpango_app':
        raise RuntimeError('OPENING_STOCK_MIGRATION_AUTHORITY_REQUIRED')

    tenants = bind.execute(sa.text('''
        SELECT tr.tenant_schema,tr.wholesaler_id FROM public.tenant_registrations tr
        JOIN public.wholesalers w ON w.id=tr.wholesaler_id
        WHERE tr.is_deleted IS FALSE AND w.is_deleted IS FALSE AND tr.tenant_schema IS NOT NULL
        ORDER BY tr.tenant_schema
    ''')).all()
    schemas = set()
    for schema, wholesaler_id in tenants:
        if schema != 't_' + UUID(str(wholesaler_id)).hex or schema in schemas:
            raise RuntimeError('OPENING_STOCK_TENANT_REGISTRY_MISMATCH')
        schemas.add(schema)
    # Existing stage-5 seed schema, if present, upgrades in place as well.
    if bind.execute(sa.text("""
        SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname='t_dev' AND c.relname='inventory_stocks' AND c.relkind='r')
    """)).scalar():
        schemas.add('t_dev')
    for schema in sorted(schemas):
        if bind.execute(sa.text('SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname=:s'),
                        {'s': schema}).scalar() != 'mpango_app':
            raise RuntimeError('OPENING_STOCK_TENANT_OWNER_MISMATCH')
        with bind.begin_nested():
            # Migration 044 established the bounded tenant-DDL authority window.
            bind.execute(sa.text('SET LOCAL ROLE mpango_app'))
            for statement in OPENING_STOCK_DDL:
                bind.execute(sa.text(statement.format(q=f'"{schema}"')))
            bind.execute(sa.text('RESET ROLE'))


def downgrade():
    raise RuntimeError('047 is forward-only: preserve opening stock provenance and posting history')
