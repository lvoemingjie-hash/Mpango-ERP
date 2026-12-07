from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.dependencies import get_current_user_context, get_tenant_db_session
from schemas.common import DataResponse
from schemas.opening_stock import OpeningStockPosting, OpeningStockPreview, OpeningStockReceipt
from schemas.stock_adjustments import AdjustmentCreate, AdjustmentDecision, AdjustmentPolicyEdit
from services.inventory_adjustment_service import InventoryAdjustmentService
from services.opening_stock_service import OpeningStockService
from services.staff_management_service import staff_error

router = APIRouter()


def service(db, token):
    db.info['_staff_stock_actor'] = str(token.user_id)
    return InventoryAdjustmentService(db, token.tenant_id, token.tenant_schema)


@router.get('/adjustment-policy')
async def policy(token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).policy(token.user_id)}


@router.put('/adjustment-policy')
async def edit_policy(body: AdjustmentPolicyEdit, token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).set_policy(token.user_id, **body.model_dump())}


@router.get('/adjustment-snapshot/{sku_id}')
async def snapshot(sku_id: UUID, token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).snapshot(token.user_id, sku_id)}


@router.get('/adjustment-requests')
async def requests(token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).list_requests(token.user_id)}


@router.post('/adjustment-requests', status_code=201)
async def submit(body: AdjustmentCreate, key: str | None=Header(default=None, alias='Idempotency-Key'),
                 token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).submit(token.user_id, key=key, **body.model_dump())}


@router.post('/owner-adjustments', status_code=201)
async def direct(body: AdjustmentCreate, key: str | None=Header(default=None, alias='Idempotency-Key'),
                 token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).submit(token.user_id, key=key, direct=True, **body.model_dump())}


@asynccontextmanager
async def opening_service(db, token, request):
    db.info['_staff_stock_actor'] = str(token.user_id)
    try:
        # Keep this command from holding an unrelated SKU/order lock for a
        # long wait. Existing authority and stock lock kernels are unchanged.
        await db.execute(text("SET LOCAL lock_timeout='750ms'"))
        yield OpeningStockService(db, token.tenant_id, token.tenant_schema,
                                  getattr(request.app.state, 'opening_stock_epoch', None),
                                  credential_epoch=token.credential_epoch)
    except DBAPIError as error:
        if getattr(error.orig, 'sqlstate', None) in {'55P03', '40P01'}:
            raise staff_error('OPENING_STOCK_BUSY') from None
        raise


@router.get('/opening-stock/{sku_id}', response_model=DataResponse[OpeningStockPreview])
async def preview_opening_stock(sku_id: UUID, request: Request, quantity: str = Query(min_length=1, max_length=64),
                               token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    async with opening_service(db, token, request) as opening:
        result = await opening.preview(token.user_id, sku_id, quantity)
    return {'success': True, 'data': result}


@router.post('/opening-stock/{sku_id}', status_code=201, response_model=DataResponse[OpeningStockReceipt])
async def post_opening_stock(sku_id: UUID, request: Request, body: OpeningStockPosting,
                             key: str | None = Header(default=None, alias='Idempotency-Key'),
                             token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    async with opening_service(db, token, request) as opening:
        result = await opening.post(token.user_id, sku_id, key=key, **body.model_dump())
    return {'success': True, 'data': result}


@router.get('/adjustment-requests/{request_id}')
async def detail(request_id: UUID, token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).detail(token.user_id, request_id)}


@router.post('/adjustment-requests/{request_id}/{action}')
async def decide(request_id: UUID, action: str, body: AdjustmentDecision,
                 key: str | None=Header(default=None, alias='Idempotency-Key'),
                 token=Depends(get_current_user_context), db=Depends(get_tenant_db_session)):
    return {'success': True, 'data': await service(db, token).decide(token.user_id, request_id,
        action=action, key=key, **body.model_dump())}
