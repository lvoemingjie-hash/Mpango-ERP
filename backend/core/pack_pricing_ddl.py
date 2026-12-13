"""Frozen tenant pricing policy shape used by 049 and fresh tenant setup."""
from sqlalchemy import text


PACK_PRICING_REVISION = '049_pack_pricing'
PACK_PRICING_DDL = """
    ALTER TABLE {q}.inventory_pack_groups
        ADD COLUMN bottle_pricing_mode text NOT NULL DEFAULT 'LEGACY',
        ADD COLUMN pricing_policy_revision bigint NOT NULL DEFAULT 0,
        ADD COLUMN pricing_policy_updated_by uuid,
        ADD COLUMN pricing_policy_updated_at timestamptz,
        ADD CONSTRAINT ck_pack_pricing_policy CHECK (
            (bottle_pricing_mode = 'LEGACY' AND pricing_policy_revision = 0
             AND pricing_policy_updated_by IS NULL AND pricing_policy_updated_at IS NULL)
            OR
            (bottle_pricing_mode IN ('EXPLICIT_ONLY','ALLOW_CASE_FALLBACK','NO_BOTTLE_SALE')
             AND pricing_policy_revision > 0 AND pricing_policy_updated_by IS NOT NULL
             AND pricing_policy_updated_at IS NOT NULL)
        )
"""


async def pack_pricing_catalog_present(db, schema: str) -> bool:
    table = {'table': f'"{schema}".inventory_pack_groups'}
    columns = (await db.execute(text("""
        SELECT a.attname, a.atttypid::regtype::text, a.attnotnull, pg_get_expr(d.adbin,d.adrelid)
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE c.oid=to_regclass(:table) AND c.relkind='r' AND pg_get_userbyid(c.relowner)='mpango_app'
          AND NOT a.attisdropped AND a.attgenerated='' AND a.attidentity=''
          AND a.attname IN ('bottle_pricing_mode','pricing_policy_revision',
                            'pricing_policy_updated_by','pricing_policy_updated_at')
    """), table)).all()
    if set(columns) != {
        ('bottle_pricing_mode', 'text', True, "'LEGACY'::text"),
        ('pricing_policy_revision', 'bigint', True, '0'),
        ('pricing_policy_updated_by', 'uuid', False, None),
        ('pricing_policy_updated_at', 'timestamp with time zone', False, None),
    }:
        return False
    # Check the expression, not just a constraint name that could mask CHECK (true).
    expression = await db.scalar(text("""
        SELECT pg_get_expr(conbin,conrelid) FROM pg_constraint
        WHERE conrelid=to_regclass(:table) AND conname='ck_pack_pricing_policy'
          AND contype='c' AND convalidated
    """), table)
    return expression == (
        "(((bottle_pricing_mode = 'LEGACY'::text) AND (pricing_policy_revision = 0) "
        "AND (pricing_policy_updated_by IS NULL) AND (pricing_policy_updated_at IS NULL)) OR "
        "((bottle_pricing_mode = ANY (ARRAY['EXPLICIT_ONLY'::text, 'ALLOW_CASE_FALLBACK'::text, "
        "'NO_BOTTLE_SALE'::text])) AND (pricing_policy_revision > 0) AND "
        "(pricing_policy_updated_by IS NOT NULL) AND (pricing_policy_updated_at IS NOT NULL)))"
    )
