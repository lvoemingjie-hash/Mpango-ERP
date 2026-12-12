"""Wholesaler catalog-product API."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from math import ceil
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequireOwner, RequirePermission
from core.security import TokenPayload
from schemas.catalog import (
    CatalogProductCreate,
    CatalogProductRead,
    CatalogProductUpdate,
    SellableUnitCreate,
    SellableUnitRead,
    SellableUnitUpdate,
)
from schemas.common import DataResponse, Pagination
from services.catalog_product_service import CatalogProductService
from services.pack_operations import bind_case_and_bottle
from services.staff_management_service import StaffManagementService
from schemas.product_image import image_state


router = APIRouter()


class CaseBottleBinding(BaseModel):
    case_sku_id: UUID
    bottle_sku_id: UUID


@router.get("/{product_id}/case-bottle-bindings")
async def list_case_bottle_bindings(
    product_id: UUID,
    token: TokenPayload = Depends(RequirePermission("skus:read")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    rows = (await db.execute(text("""
        SELECT id,case_sku_id,bottle_sku_id,bottles_per_case
        FROM inventory_pack_groups WHERE product_id=:product_id ORDER BY id
    """), {"product_id": product_id})).mappings()
    return {"success": True, "data": [dict(row) for row in rows]}


@router.post("/{product_id}/case-bottle-bindings", status_code=201)
async def create_case_bottle_binding(
    product_id: UUID, body: CaseBottleBinding,
    token: TokenPayload = Depends(RequireOwner()),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    await StaffManagementService(db, token.tenant_id, token.tenant_schema).require_owner(UUID(token.user_id))
    group = await bind_case_and_bottle(db, product_id, body.case_sku_id, body.bottle_sku_id, UUID(token.user_id))
    return {"success": True, "data": asdict(group)}


def _to_read(product) -> CatalogProductRead:
    units = [
        SellableUnitRead(
            id=str(unit.id),
            catalog_product_id=str(unit.catalog_product_id),
            sku_code=unit.sku_code,
            unit=unit.unit,
            display_label=unit.display_label,
            base_price=unit.base_price,
            pricing_revision=unit.pricing_revision,
            package_quantity=unit.package_quantity,
            is_active=unit.is_active,
            created_at=unit.created_at,
            updated_at=unit.updated_at,
        )
        for unit in sorted(product.sellable_units, key=lambda item: (item.sku_code, str(item.id)))
        if not unit.is_deleted
    ]
    return CatalogProductRead(
        **image_state(getattr(product, 'image_record', None), product.id),
        id=str(product.id),
        name=product.name,
        description=product.description,
        category=product.category,
        is_active=product.is_active,
        sellable_units=units,
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


@router.get("", response_model=DataResponse[dict])
async def list_catalog_products(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    is_active: Optional[bool] = Query(None),
    q: Optional[str] = Query(None),
    token: TokenPayload = Depends(RequirePermission("skus:read")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    products, total = await CatalogProductService().list_products(
        db, page=page, size=size, is_active=is_active, q=q
    )
    return DataResponse(
        success=True,
        data={
            "items": [_to_read(product) for product in products],
            "pagination": Pagination(
                page=page, size=size, total=total, pages=ceil(total / size) if total else 0
            ).model_dump(),
        },
        timestamp=datetime.utcnow(),
    )


@router.post("", response_model=DataResponse[CatalogProductRead], status_code=status.HTTP_201_CREATED)
async def create_catalog_product(
    request: CatalogProductCreate,
    http_request: Request,
    token: TokenPayload = Depends(RequirePermission("skus:create")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    product = await CatalogProductService().create_product(db, request=request, actor_id=token.user_id,
        opening_epoch=getattr(http_request.app.state, 'opening_stock_epoch', None))
    return DataResponse(success=True, data=_to_read(product), timestamp=datetime.utcnow())


@router.get("/{product_id}", response_model=DataResponse[CatalogProductRead])
async def get_catalog_product(
    product_id: str,
    token: TokenPayload = Depends(RequirePermission("skus:read")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    product = await CatalogProductService().get_product(db, product_id=product_id)
    return DataResponse(success=True, data=_to_read(product), timestamp=datetime.utcnow())


@router.put("/{product_id}", response_model=DataResponse[CatalogProductRead])
async def update_catalog_product(
    product_id: str,
    request: CatalogProductUpdate,
    token: TokenPayload = Depends(RequirePermission("skus:update")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    product = await CatalogProductService().update_product(
        db, product_id=product_id, request=request, actor_id=token.user_id
    )
    return DataResponse(success=True, data=_to_read(product), timestamp=datetime.utcnow())


@router.post("/{product_id}/sellable-units", response_model=DataResponse[CatalogProductRead], status_code=status.HTTP_201_CREATED)
async def add_sellable_unit(
    product_id: str,
    request: SellableUnitCreate,
    http_request: Request,
    token: TokenPayload = Depends(RequirePermission("skus:create")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    product = await CatalogProductService().add_sellable_unit(
        db, product_id=product_id, request=request, actor_id=token.user_id,
        opening_epoch=getattr(http_request.app.state, 'opening_stock_epoch', None),
    )
    return DataResponse(success=True, data=_to_read(product), timestamp=datetime.utcnow())


@router.put("/{product_id}/sellable-units/{sellable_unit_id}", response_model=DataResponse[CatalogProductRead])
async def update_sellable_unit(
    product_id: str,
    sellable_unit_id: str,
    request: SellableUnitUpdate,
    token: TokenPayload = Depends(RequirePermission("skus:update")),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    product = await CatalogProductService().update_sellable_unit(
        db,
        product_id=product_id,
        sellable_unit_id=sellable_unit_id,
        request=request,
        actor_id=token.user_id,
    )
    return DataResponse(success=True, data=_to_read(product), timestamp=datetime.utcnow())
