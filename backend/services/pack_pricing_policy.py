"""Internal command only. No public writer until all sales paths enforce policy."""
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.domain.pack_pricing import PricingMode
from services.pack_inventory import lock_pack_catalog, pack_refusal
from services.staff_management_service import StaffManagementService, staff_error


EVENT = 'pack_pricing_policy_changed'


@dataclass(frozen=True)
class PolicyResult:
    mode: PricingMode
    revision: int
    replayed: bool = False


async def change_pack_policy(db: AsyncSession, *, actor_id: UUID, group_id: UUID,
                             mode: PricingMode, expected_revision: int, request_key: str) -> PolicyResult:
    """Use a trusted tenant session and authenticated actor. Caller owns the outer commit."""
    tenant = db.info.get('tenant_id')
    schema = db.info.get('tenant_schema')
    if not tenant or not schema or await db.scalar(text('SELECT current_schema()')) != schema:
        raise staff_error('TENANT_CONTEXT_REQUIRED', 403)
    staff = StaffManagementService(db, tenant, schema)
    owner = await staff.require_owner(actor_id)
    if (not isinstance(mode, PricingMode) or mode == PricingMode.LEGACY
            or type(expected_revision) is not int or expected_revision < 0
            or not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 256
            or not isinstance(group_id, UUID)):
        raise pack_refusal('PACK_PRICING_INVALID', 'Invalid policy change')

    digest = sha256(f'{EVENT}:{staff.tenant_id}:{group_id}:{request_key}'.encode()).hexdigest()
    fingerprint = sha256(f'{owner.owner_user_id}:{expected_revision}:{mode.value}'.encode()).hexdigest()
    await db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {
        'key': int.from_bytes(bytes.fromhex(digest)[:8], 'big', signed=True),
    })
    prior = (await db.scalars(text('''
        SELECT details FROM public.staff_stock_audit_events
        WHERE tenant_id=:tenant AND subject_id=:group AND event_type=:event
          AND details->>'key_digest'=:digest LIMIT 2
    '''), dict(tenant=staff.tenant_id, group=group_id, event=EVENT, digest=digest))).all()
    if prior:
        if len(prior) != 1 or prior[0].get('fingerprint') != fingerprint:
            raise pack_refusal('PACK_POLICY_KEY_CONFLICT', 'Conflicting policy request')
        return PolicyResult(PricingMode(prior[0]['new']), prior[0]['new_revision'], replayed=True)

    params = {'id': group_id}
    pair = (await db.execute(text(f'''
        SELECT case_sku_id,bottle_sku_id FROM {staff.q}.inventory_pack_groups WHERE id=:id
    '''), params)).one_or_none()
    if not pair:
        raise pack_refusal('PACK_BINDING_INVALID', 'Unknown local binding')
    _, _, groups = await lock_pack_catalog(db, pair)
    if any(sku not in groups or groups[sku].id != group_id for sku in pair):
        raise pack_refusal('PACK_BINDING_INVALID', 'Binding changed')
    current = (await db.execute(text(f'''
        SELECT bottle_pricing_mode,pricing_policy_revision FROM {staff.q}.inventory_pack_groups
        WHERE id=:id FOR UPDATE
    '''), params)).one()
    if current.pricing_policy_revision != expected_revision:
        raise pack_refusal('PACK_POLICY_STALE', 'Refresh policy before editing')
    if current.bottle_pricing_mode == mode:
        return PolicyResult(mode, expected_revision)

    # Keep the pair atomic even if a caller catches a non-SQL audit exception.
    async with db.begin_nested():
        revision = await db.scalar(text(f'''
            UPDATE {staff.q}.inventory_pack_groups
            SET bottle_pricing_mode=:mode, pricing_policy_revision=pricing_policy_revision+1,
                pricing_policy_updated_by=:actor, pricing_policy_updated_at=clock_timestamp()
            WHERE id=:id RETURNING pricing_policy_revision
        '''), dict(params, mode=mode.value, actor=owner.owner_user_id))
        if revision != expected_revision + 1:
            raise pack_refusal('PACK_POLICY_WRITE_FAILED', 'Policy update did not complete')
        await staff.audit(owner.owner_user_id, EVENT, group_id, {
            'old': current.bottle_pricing_mode, 'new': mode.value,
            'old_revision': expected_revision, 'new_revision': revision,
            'key_digest': digest, 'fingerprint': fingerprint,
        })
    return PolicyResult(mode, revision)
