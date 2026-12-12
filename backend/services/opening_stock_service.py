"""One opening posting for a verifiably pristine catalog unit."""
import hashlib
import json
import re
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.opening_stock_ddl import opening_stock_catalog_present
from core.security import credential_epoch_matches
from repositories.inventory_repository import InventoryRepository
from services.inventory_adjustment_service import InventoryAdjustmentService, adjustment_quantity
from services.inventory_service import InventoryService
from services.staff_management_service import StaffManagementService, checked_staff_schema, staff_error


async def initialize_catalog_birth(db: AsyncSession, sku_id: UUID, epoch: UUID) -> None:
    """Only called just after a native catalog INSERT successfully flushed."""
    schema = db.info.get('tenant_schema')
    if (not isinstance(epoch, UUID) or not isinstance(schema, str) or not re.fullmatch(r't_[0-9a-f]{32}', schema)
            or await db.scalar(text('SELECT current_schema()')) != schema
            or not await opening_stock_catalog_present(db, schema)):
        await InventoryRepository().ensure_stock_row(db, sku_id=sku_id)
        return
    q = checked_staff_schema(schema[2:], schema)
    row = (await db.execute(text(f'''
        INSERT INTO {q}.inventory_stocks(sku_id,quantity_on_hand,quantity_reserved) VALUES (:s,0,0)
        ON CONFLICT(sku_id) DO NOTHING RETURNING id,stock_revision,quantity_on_hand,quantity_reserved
    '''), {'s': sku_id})).mappings().one_or_none()
    if row is None:
        await InventoryRepository().ensure_stock_row(db, sku_id=sku_id)
    elif row['quantity_on_hand'] == row['quantity_reserved'] == 0:
        await db.execute(text(f'''
            INSERT INTO {q}.opening_stock_records(sku_id,birth_stock_id,birth_revision,runtime_epoch)
            VALUES (:s,:stock,:revision,:epoch)
        '''), {'s': sku_id, 'stock': row['id'], 'revision': row['stock_revision'], 'epoch': epoch})


def _hash(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':')).encode()).hexdigest()


class OpeningStockService:
    def __init__(self, db, tenant_id, schema, epoch, *, credential_epoch):
        self.db = db
        self.staff = StaffManagementService(db, tenant_id, schema)
        self.q = self.staff.q
        self.epoch = epoch
        self.credential_epoch = credential_epoch
        self.inventory = InventoryAdjustmentService(db, tenant_id, schema)

    async def _owner(self, actor):
        if (self.db.info.get('tenant_schema') != self.staff.schema
                or self.db.info.get('_staff_stock_actor') != str(actor)
                or await self.db.scalar(text('SELECT current_schema()')) != self.staff.schema):
            raise staff_error('INVENTORY_AUTHORITY_SCOPE_MISMATCH', 403)
        # The shared authority lock lasts until commit. Staff activation and
        # policy changes acquire it exclusively before changing their facts.
        owner = await self.staff.require_owner(actor)
        # Recheck the signed credential after waiting for any password reset
        # or staff mutation. Do not accept a newer epoch from the database.
        epoch = await self.db.scalar(text(f'SELECT credential_epoch FROM {self.q}.users '
            'WHERE id=:u AND is_active IS TRUE AND is_deleted IS FALSE'), {'u': owner.owner_user_id})
        if not credential_epoch_matches(self.credential_epoch, epoch):
            raise staff_error('SESSION_REVOKED', 401)
        opened = await self.db.scalar(text('''
            SELECT tr.id FROM public.tenant_registrations tr JOIN public.wholesalers w ON w.id=tr.wholesaler_id
            WHERE tr.id=:r AND tr.tenant_schema=:s AND w.id=:t
              AND tr.status='active' AND w.status='active' AND tr.is_deleted IS FALSE AND w.is_deleted IS FALSE
            FOR SHARE OF tr,w NOWAIT
        '''), {'r': owner.registration_id, 's': self.staff.schema, 't': self.staff.tenant_id})
        if opened is None:
            raise staff_error('OWNER_MAPPING_REQUIRED', 403)
        if not await opening_stock_catalog_present(self.db, self.staff.schema):
            raise staff_error('OPENING_STOCK_HISTORY_UNVERIFIED')
        return owner

    async def _require_solo(self, authority):
        others = await self.db.scalar(text(f'''
            SELECT EXISTS (
                SELECT 1 FROM {self.q}.staff_memberships m
                WHERE m.user_id<>:actor AND m.employment_state='active'
                UNION ALL
                SELECT 1 FROM {self.q}.users u
                WHERE u.id<>:actor AND u.is_active IS NOT FALSE AND u.is_deleted IS NOT TRUE
                  AND (EXISTS (SELECT 1 FROM {self.q}.staff_memberships m WHERE m.user_id=u.id)
                    OR NOT EXISTS (SELECT 1 FROM public.wholesaler_retailer_bindings b
                        WHERE b.wholesaler_id=:tenant AND b.tenant_user_id=u.id AND b.is_deleted IS FALSE)
                    OR EXISTS (SELECT 1 FROM {self.q}.user_roles ur JOIN {self.q}.roles r ON r.id=ur.role_id
                        JOIN {self.q}.role_permissions rp ON rp.role_id=r.id
                        JOIN {self.q}.permissions p ON p.id=rp.permission_id
                        WHERE ur.user_id=u.id AND r.is_deleted IS NOT TRUE AND p.is_deleted IS NOT TRUE
                          AND p.code NOT LIKE 'client:%'))
            )
        '''), {'actor': authority.owner_user_id, 'tenant': self.staff.tenant_id})
        if others:
            # Unclassified active legacy accounts cannot establish solo mode.
            raise staff_error('OPENING_STOCK_SOLO_MODE_REQUIRED', 403)
        if authority.owner_direct_enabled is not True:
            raise staff_error('OWNER_DIRECT_DISABLED', 403)

    async def _proof(self, sku_id, snapshot, before, reserved):
        evidence = (await self.db.execute(text(f'''
            SELECT * FROM {self.q}.opening_stock_records WHERE sku_id=:s FOR UPDATE
        '''), {'s': sku_id})).mappings().one_or_none()
        if evidence is None:
            raise staff_error('OPENING_STOCK_HISTORY_UNVERIFIED')
        if evidence['movement_id'] is not None:
            raise staff_error('OPENING_STOCK_ALREADY_RECORDED')
        if not isinstance(self.epoch, UUID) or evidence['runtime_epoch'] != self.epoch:
            raise staff_error('OPENING_STOCK_CONTINUITY_UNVERIFIED')
        if (evidence['invalidated'] or str(evidence['birth_stock_id']) != snapshot['stock_id']
                or evidence['birth_revision'] != snapshot['stock_revision'] or before or reserved
                or await self.db.scalar(text(f'''
                    SELECT EXISTS (SELECT 1 FROM {self.q}.inventory_movements WHERE sku_id=:s)
                '''), {'s': sku_id})):
            raise staff_error('OPENING_STOCK_HISTORY_PRESENT')

    async def preview(self, actor, sku_id, quantity):
        amount = adjustment_quantity(quantity, 'gain')
        authority = await self._owner(actor)
        await self._require_solo(authority)
        snapshot, before, reserved = await self.inventory._stock(sku_id)
        await self._proof(sku_id, snapshot, before, reserved)
        return {key: snapshot[key] for key in (
            'sku_id', 'sku_code', 'unit', 'package_quantity', 'quantity_on_hand', 'stock_revision',
        )} | {'policy_version': authority.policy_version, 'authz_revision': authority.authz_revision,
              'quantity': str(amount), 'quantity_after': str(amount)}

    async def post(self, actor, sku_id, *, key, quantity, reason, expected_stock_revision, expected_policy_version,
                   expected_authz_revision):
        amount = adjustment_quantity(quantity, 'gain')
        reason = reason.strip()
        if not reason or len(reason) > 1000 or '\0' in reason:
            raise staff_error('OPENING_STOCK_REASON_REQUIRED', 422)
        if not isinstance(key, str) or not key.strip() or len(key) > 128:
            raise staff_error('OPENING_STOCK_KEY_REQUIRED', 422)
        authority = await self._owner(actor)
        key_hash = _hash(['opening_stock', str(self.staff.tenant_id), key])
        fingerprint = _hash([str(authority.owner_user_id), str(sku_id), str(amount), reason,
                              expected_stock_revision, expected_policy_version, expected_authz_revision])
        lock = int.from_bytes(bytes.fromhex(key_hash)[:8], 'big', signed=True)
        await self.db.execute(text('SELECT pg_advisory_xact_lock(:k)'), {'k': lock})
        prior = (await self.db.execute(text(f'''
            SELECT fingerprint,receipt FROM {self.q}.opening_stock_records WHERE request_key=:key
        '''), {'key': key_hash})).mappings().one_or_none()
        if prior is not None:
            if prior['fingerprint'] != fingerprint:
                raise staff_error('IDEMPOTENCY_KEY_CONFLICT')
            return {**prior['receipt'], 'replayed': True}

        await self._require_solo(authority)
        if authority.policy_version != expected_policy_version:
            raise staff_error('POLICY_CHANGED')
        if authority.authz_revision != expected_authz_revision:
            raise staff_error('OPENING_STOCK_AUTHORITY_CHANGED')
        snapshot, before, reserved = await self.inventory._stock(sku_id)
        await self._proof(sku_id, snapshot, before, reserved)
        if snapshot['stock_revision'] != expected_stock_revision:
            raise staff_error('STOCK_CHANGED')

        movement = uuid4()
        now = await self.db.scalar(text('SELECT now()'))
        receipt = {
            'sku_id': str(sku_id), 'sku_code': snapshot['sku_code'], 'unit': snapshot['unit'],
            'movement_id': str(movement), 'actor_id': str(authority.owner_user_id),
            'quantity': str(amount), 'quantity_before': '0.00', 'quantity_after': str(amount),
            'quantity_reserved': '0.00', 'quantity_available': str(amount),
            'reason': reason, 'recorded_at': now.isoformat(), 'independently_reviewed': False,
        }
        # _stock holds the normal product/SKU/stock locks. The first on-hand
        # write invalidates the birth evidence; completion binds its receipt
        # to the same transaction as the dedicated movement and audit.
        await InventoryService().guard_pack_stock_change(self.db, sku_id, amount)
        await self.db.execute(text(f'''
            UPDATE {self.q}.inventory_stocks SET quantity_on_hand=:amount,updated_at=:at WHERE id=:stock
        '''), {'stock': UUID(snapshot['stock_id']), 'amount': amount, 'at': now})
        await self.db.execute(text(f'''
            INSERT INTO {self.q}.inventory_movements
            (id,sku_id,movement_type,quantity,quantity_before,quantity_after,reason,
             reference_type,reference_id,created_by,created_at,updated_at)
            VALUES (:id,:sku,'opening_stock',:amount,0,:amount,:reason,'opening_stock',:sku,:actor,:at,:at)
        '''), {'id': movement, 'sku': sku_id, 'amount': amount, 'reason': reason, 'actor': authority.owner_user_id, 'at': now})
        await self.db.execute(text(f'''
            UPDATE {self.q}.opening_stock_records SET invalidated=true,request_key=:key,
                fingerprint=:fp,movement_id=:movement,receipt=CAST(:receipt AS jsonb) WHERE sku_id=:sku
        '''), {'sku': sku_id, 'key': key_hash, 'fp': fingerprint, 'movement': movement, 'receipt': json.dumps(receipt)})
        await self.staff.audit(authority.owner_user_id, 'owner_opening_stock_recorded', movement, receipt)
        return {**receipt, 'replayed': False}
