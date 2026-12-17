"""S3 eligibility facts only. The proposal carries the agreed prices separately."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text

from core.domain.pack_pricing import PricingMode
from services.inventory_service import InventoryService
from services.order_creation_service import assert_binding
from services.pack_inventory import find_groups, lock_pack_catalog
from services.pricing_quote_service import refuse, validate_negotiated_units
from services.staff_management_service import current_staff_access


FORMAT = 's3_pack_version'
BASIS = 's3_pack_basis'
_ORIGINAL = {
    'proposal_id',
    'version',
    'source_order_id',
    'tenant',
    'wholesaler',
    'retailer',
    'proposer',
    'country',
    'currency',
    'registration',
    'expires_at',
    'source',
    'lines',
    'total',
}
_LINE = {
    'sku_id',
    'sku_code',
    'product_name',
    'quantity',
    'unit',
    'package_quantity',
    'display_label',
    'unit_price',
    'subtotal',
}
_MEMBER = {'group_id', 'product_id', 'case_sku_id', 'bottle_sku_id', 'bottles_per_case'}
_REQUIRED = {
    'offer': {'pricing:write', 'orders:update'},
    'accept': {'client:orders:create', 'client:orders:read'},
    'confirm': {'orders:confirm'},
}


@dataclass(frozen=True)
class Parties:
    wholesaler: UUID
    retailer: UUID
    actor: UUID

    async def authorize(self, db, action, *, first):
        if not all(isinstance(v, UUID) for v in (self.wholesaler, self.retailer, self.actor)):
            refuse('NEGOTIATION_CONTEXT_CHANGED', 'Verified identities required', status=403)
        schema = 't_' + self.wholesaler.hex
        if first:
            if not db.in_transaction() or db.new or db.deleted or db.dirty:
                raise ValueError('Enter in a clean outer transaction')
            if await db.scalar(text('SHOW transaction_isolation')) != 'read committed':
                refuse('QUOTE_AUTH_SNAPSHOT_INVALID', 'A current snapshot is required')
        if (
            str(db.info.get('tenant_id')) != str(self.wholesaler)
            or db.info.get('tenant_schema') != schema
            or await db.scalar(text('SELECT current_schema()')) != schema
        ):
            refuse('NEGOTIATION_CONTEXT_CHANGED', 'Wrong tenant session', status=403)
        await assert_binding(db, self.wholesaler, self.retailer)
        mapping = await db.execute(
            text("""
            SELECT b.tenant_user_id FROM public.wholesaler_retailer_bindings b
            JOIN public.retailers r ON r.id=b.retailer_id AND NOT r.is_deleted
            WHERE b.wholesaler_id=:w AND b.retailer_id=:r AND b.status='active' AND NOT b.is_deleted
        """),
            dict(w=self.wholesaler, r=self.retailer),
        )
        current = mapping.one_or_none()
        if current is None:
            refuse('RETAILER_NOT_BOUND', 'An active customer is required', status=403)
        access = await current_staff_access(db, self.wholesaler, schema, self.actor, lock=first)
        if not _REQUIRED[action].issubset(access['permissions']):
            refuse('PERMISSION_DENIED', 'Current negotiation permission required', status=403)
        if action == 'accept' and (
            current.tenant_user_id != self.actor or 'retailer_operator' not in access['roles']
        ):
            refuse('NO_RETAILER_LINK', 'Current customer mapping required', status=403)


def invalid():
    refuse('NEGOTIATION_INTEGRITY', 'The stored negotiation evidence is incomplete or inconsistent')


def _uuid(value):
    if type(value) is not str or str(UUID(value)) != value:
        invalid()


def _policy(mode, revision):
    if (
        type(revision) is not int
        or not 0 <= revision < 2**63
        or (PricingMode(mode) == PricingMode.LEGACY) != (revision == 0)
    ):
        invalid()


def verify_format(payload):
    """Validate stored structure without consulting today's directory or policy."""
    if set(payload) == _ORIGINAL:
        return
    if (
        set(payload) != _ORIGINAL | {FORMAT, BASIS}
        or type(payload[FORMAT]) is not int
        or payload[FORMAT] != 1
        or type(payload['version']) is not int
    ):
        invalid()
    facts, lines = payload[BASIS], payload['lines']
    if type(facts) is not list or type(lines) is not list or not 1 <= len(lines) == len(facts) <= 100:
        invalid()
    original = payload['source']['lines']
    if (
        type(original) is not list
        or len(original) != len(lines)
        or payload['tenant'] != 't_' + UUID(payload['wholesaler']).hex
    ):
        invalid()
    last = ''
    for fact, line, old in zip(facts, lines, original, strict=True):
        if (
            set(line) != _LINE
            or set(old) != _LINE
            or any(line[k] != old[k] for k in _LINE - {'unit_price', 'subtotal'})
            or any(type(line[k]) is not str for k in ('unit_price', 'subtotal'))
        ):
            invalid()
        sid = line['sku_id']
        _uuid(sid)
        if (
            sid <= last
            or fact['sku_id'] != sid
            or type(line['quantity']) is not int
            or not 1 <= line['quantity'] <= 10000
        ):
            invalid()
        last = sid
        keys = {'sku_id', 'role'}
        role = fact['role']
        if role == 'unbound' and set(fact) == keys:
            continue
        if role not in ('case', 'bottle'):
            invalid()
        if set(fact) != keys | _MEMBER | ({'mode', 'policy_revision'} if role == 'bottle' else set()):
            invalid()
        for key in _MEMBER - {'bottles_per_case'}:
            _uuid(fact[key])
        size = fact['bottles_per_case']
        if (
            type(size) is not int
            or not 2 <= size <= 2147483647
            or fact['case_sku_id'] == fact['bottle_sku_id']
            or fact[role + '_sku_id'] != sid
            or line['unit'].strip().casefold() != ('box' if role == 'case' else 'bottle')
            or line['package_quantity'] != str(size if role == 'case' else 1)
        ):
            invalid()
        if role == 'bottle':
            _policy(fact['mode'], fact['policy_revision'])
            if fact['mode'] == PricingMode.NO_BOTTLE_SALE:
                invalid()


async def locked_facts(db, parties, payload, action):
    """Before stock, expand all groups at once. No pricing_revision or price lookup."""
    codes = {UUID(line['sku_id']): line['sku_code'] for line in payload['lines']}
    skus, products, groups = await lock_pack_catalog(db, codes)
    if (
        set(skus) != set(codes) | set(groups)
        or any(
            not sku.is_active
            or not products.get(sku.catalog_product_id)
            or not products[sku.catalog_product_id].is_active
            for sku in skus.values()
        )
        or any(skus[sid].sku_code != code for sid, code in codes.items())
    ):
        refuse('SELLABLE_UNIT_UNAVAILABLE', 'Review the selected products and units')
    if action == 'confirm':
        await InventoryService().lock_stocks(db, codes, require_active=True)
    # The original validator re-enters only selected SKU locks already held in C.
    await validate_negotiated_units(db, wholesaler_id=parties.wholesaler, payload=payload)
    await parties.authorize(db, action, first=False)
    return await _read_basis(db, codes, groups)


async def _read_basis(db, codes, groups):
    policies = {}
    group_ids = {g.id for sid, g in groups.items() if sid in codes and sid == g.bottle_sku_id}
    if group_ids:
        rows = await db.execute(
            text("""
            SELECT id,bottle_pricing_mode,pricing_policy_revision FROM inventory_pack_groups
            WHERE id=ANY(CAST(:ids AS uuid[]))
        """),
            {'ids': list(group_ids)},
        )
        for gid, mode, revision in rows:
            _policy(mode, revision)
            if mode == PricingMode.NO_BOTTLE_SALE:
                refuse('BOTTLE_SALE_DISABLED', 'Loose bottles are no longer available for sale')
            policies[gid] = dict(mode=mode, policy_revision=revision)
        if set(policies) != group_ids:
            invalid()
    facts = []
    for sid in sorted(codes):
        group = groups.get(sid)
        if group is None:
            facts.append(dict(sku_id=str(sid), role='unbound'))
            continue
        bottle = sid == group.bottle_sku_id
        facts.append(
            dict(
                sku_id=str(sid),
                role='bottle' if bottle else 'case',
                group_id=str(group.id),
                product_id=str(group.product_id),
                case_sku_id=str(group.case_sku_id),
                bottle_sku_id=str(group.bottle_sku_id),
                bottles_per_case=group.bottles_per_case,
                **(policies[group.id] if bottle else {}),
            )
        )
    return facts


async def require_current(db, parties, payload, action):
    current = await locked_facts(db, parties, payload, action)
    _compare_basis(payload, current)


async def recheck_locked_basis(db, payload):
    """Read group identity and applicable policies without acquiring any more row locks."""
    codes = {UUID(line['sku_id']): line['sku_code'] for line in payload['lines']}
    groups = await find_groups(db, codes)
    _compare_basis(payload, await _read_basis(db, codes, groups))


def _compare_basis(payload, current):
    if FORMAT not in payload:
        if any(row['role'] != 'unbound' for row in current):
            refuse('NEGOTIATION_BASIS_MISSING', 'Request a new proposal with packaging evidence')
    elif payload[BASIS] != current:
        refuse('NEGOTIATION_REPROPOSE_REQUIRED', 'Review the current pack and request a new proposal')
