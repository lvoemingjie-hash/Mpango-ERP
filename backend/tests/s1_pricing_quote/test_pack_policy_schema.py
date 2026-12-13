from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from core.pack_pricing_ddl import pack_pricing_catalog_present
from tests.s1_pricing_quote.test_review_r2 import _linked_pack


@pytest.mark.asyncio
async def test_pack_policy_shape_and_drift(world, r1_client):
    await _linked_pack(r1_client, world, boxes=2)
    async with world['session']() as db:
        assert await pack_pricing_catalog_present(db, world['schema'])
        assert (await db.execute(text('''SELECT bottle_pricing_mode,pricing_policy_revision,
            pricing_policy_updated_by,pricing_policy_updated_at FROM inventory_pack_groups'''))).one() == (
                'LEGACY', 0, None, None)
        update = text('''UPDATE inventory_pack_groups SET bottle_pricing_mode=:mode,
            pricing_policy_revision=:rev, pricing_policy_updated_by=:actor,
            pricing_policy_updated_at=CASE WHEN :stamp THEN now() END''')
        actor = UUID(world['actor'])
        for mode in ('ALLOW_CASE_FALLBACK', 'NO_BOTTLE_SALE', 'EXPLICIT_ONLY'):
            await db.execute(update, dict(mode=mode, rev=1, actor=actor, stamp=True))
            for rev, user, stamp in ((0, actor, True), (-1, actor, True), (1, None, True), (1, actor, False)):
                with pytest.raises(IntegrityError, match='ck_pack_pricing_policy'):
                    async with db.begin_nested():
                        await db.execute(update, dict(mode=mode, rev=rev, actor=user, stamp=stamp))
        for mode, rev, user, stamp in (('LEGACY', 2, None, False), ('LEGACY', 0, actor, True),
                                       ('UNKNOWN', 1, actor, True)):
            with pytest.raises(IntegrityError, match='ck_pack_pricing_policy'):
                async with db.begin_nested():
                    await db.execute(update, dict(mode=mode, rev=rev, actor=user, stamp=stamp))
        await db.execute(text('''ALTER TABLE inventory_pack_groups DROP CONSTRAINT ck_pack_pricing_policy,
            ADD CONSTRAINT ck_pack_pricing_policy CHECK (true)'''))
        assert not await pack_pricing_catalog_present(db, world['schema'])
        await db.rollback()
