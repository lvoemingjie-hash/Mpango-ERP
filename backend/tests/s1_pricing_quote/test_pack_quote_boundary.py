"""Real JWT/ASGI previews. Only this fixture registers the candidate handlers."""
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, Request
from sqlalchemy import text

from api.context import get_tenant_context
from api.v1 import pack_quote_boundary as boundary
from services.pack_order_snapshot import Cart, NewSnapshot, prepare
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_atomic_confirmation import _rows
from tests.s1_pricing_quote.test_pack_draft_service import _commit, _preview, _stock
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer, _reject
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _body, _check, _offer
from tests.test_inventory_manual_adjustment_http import login
from tests.test_staff_permissions import joined

pytestmark = pytest.mark.asyncio
PATHS = ('/api/v1/orders', '/api/v1/client/orders')


def _record(kind, **data):
    print('BOUNDARY', json.dumps(dict(kind=kind, **data), default=str, sort_keys=True))


def _routes(app):
    return [(r.path, r.endpoint.__module__, r.endpoint.__name__,
             [(getattr(d.call, '__name__', type(d.call).__name__), getattr(d.call, 'permission', None))
              for d in r.dependant.dependencies])
            for r in app.routes if r.path in {p + '/quote' for p in PATHS}]


@pytest.fixture
def http(r1_client):
    app = r1_client._transport.app
    before = _routes(app)
    assert [r[1] for r in before] == ['api.v1.orders', 'api.v1.client.orders']
    assert not any(r.endpoint.__module__ == boundary.__name__ for r in app.routes)
    for path, handler in zip(PATHS, (boundary.preview_merchant, boundary.preview_client), strict=True):
        app.add_api_route(path + '/candidate-quote', handler, methods=['POST'])
    yield r1_client
    assert _routes(app) == before


async def _state(w):
    # Read with a separate physical connection. Order hashes include both
    # snapshots, replacement links, creation keys and intent fingerprints.
    async with w['session']() as db:
        await db.bind.dispose()
        pid = await db.scalar(text('select pg_backend_pid()'))
        state = await _rows(db)
        state['payment_declarations'] = {
            str(k): sha256(v.encode()).hexdigest() for k, v in await db.execute(
                text('select id,to_jsonb(d)::text from payment_declarations d'))
        }
        _record('readback', pid=pid, rows=state)
        return state


def _auth(w, client):
    return {'Authorization': 'Bearer ' + w['client_token' if client else 'token']}


async def _post(h, w, client, body, *, headers=None, error=None, suffix='candidate-quote'):
    request = dict(body) if client else {'retailer_id': w['rid'], **body}
    path = PATHS[client] + '/' + suffix
    before = await _state(w)
    response = await h.post(path, json=request, headers=headers or _auth(w, client))
    payload = response.json()
    data = payload.get('data') or {}
    _record('response', path=path, status=response.status_code, code=payload.get('code'),
            request={k: v for k, v in request.items() if k != 'previous_token'},
            previous='previous_token' in request, result={k: v for k, v in data.items() if k != 'quote_token'})
    assert await _state(w) == before
    assert 'X-Idempotency-Key' not in response.request.headers
    assert 'X-Idempotency-Replayed' not in response.headers
    if error:
        assert (response.status_code, payload.get('code')) == error
        assert not data and 'quote_token' not in response.text
        return
    assert response.status_code == 200 and payload['success']
    return data


async def _pair_of_drafts(w, client, pairs):
    buyer = _buyer(w, 'client-create' if client else 'merchant-create')
    cart = Cart(tuple(pairs))
    view = await _preview(w, cart, client)
    a = await _commit(w, buyer, cart, view)
    b = await _commit(w, buyer, cart, view)
    assert a != b
    return buyer, cart, a, b


async def test_plain_price_and_original_routes(http, world):
    w = world
    _record('original', routes=_routes(http._transport.app))
    sid = UUID(w['sku'])
    body = _body((sid, 2))
    body['items'][0]['sku_code'] = 'BOX'
    cart = Cart(((sid, 2),))
    draft = await _commit(w, _buyer(w), cart, await _preview(w, cart))
    for client in (False, True):
        original = await _post(http, w, client, body, suffix='quote')
        assert Decimal(original['total']) == 180
        offered = await _post(http, w, client, body)
        _check(offered, 'S1')
        assert offered['total'] == '180.00'
    async with w['session']() as db, db.begin():
        await _base(db, w, sid, 96, 0)
    for client in (False, True):
        updated = await _post(http, w, client, body)
        _check(updated, 'S1')
        assert updated['total'] == '192.00'
    async with w['session']() as db:
        old = await db.scalar(text('select total_amount from orders where id=:d'), dict(d=draft))
        assert old == 180
        _record('retained', draft=draft, total=old)


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_pack_policy_and_signed_terms(http, world):
    w = world
    async with w['session']() as db, db.begin():
        case, bottle, group = await _stock(db, w, bottle_price=10)
    mixed = _body((case, 1), (bottle, 3))
    old = {}
    for client in (False, True):
        offered = await _post(http, w, client, mixed)
        assert offered['signature_version'] == 'P2', 'BOUND_PACK_MUST_SIGN_P2'
        old[client] = _check(offered, 'P2')
        assert offered['currency'] == w['currency']
        assert offered['total'] == ('150.00' if w['currency'] == 'KES' else '150')
        assert {(r['unit'], r['quantity'], Decimal(r['unit_price'])) for r in offered['lines']} == {
            ('box', 1, 120), ('bottle', 3, 10)}
        async with w['session']() as db:
            internal = await _offer(db, w, mixed, client)
            assert _check(internal, 'P2')['consent'] == old[client]['consent']
            _record('internal', client=client, version=internal['signature_version'], total=internal['total'])
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    for client in (False, True):
        await _post(http, w, client, mixed, error=(409, 'BOTTLE_SALE_DISABLED'))
        sealed = await _post(http, w, client, _body((case, 1)))
        _check(sealed, 'P2')
        assert Decimal(sealed['total']) == 120 and len(sealed['lines']) == 1
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, AUTO, 2)
    for client in (False, True):
        reopened = await _post(http, w, client, mixed)
        assert Decimal(reopened['total']) == 150
        assert _check(reopened, 'P2')['consent'] != old[client]['consent']


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_exact_or_explicit(http, world):
    w = world
    async with w['session']() as db, db.begin():
        case, bottle, _ = await _stock(db, w)
    body = _body((case, 1), (bottle, 3))
    for client in (False, True):
        offer = await _post(http, w, client, body)
        _check(offer, 'P2')
        assert Decimal(offer['total']) == 150
        assert next(r for r in offer['lines'] if r['unit'] == 'bottle')['source'] == 'DERIVED_BASE_CASE'
    async with w['session']() as db, db.begin():
        await _base(db, w, case, 100, 0)
    for client in (False, True):
        await _post(http, w, client, body, error=(409, 'BOTTLE_PRICE_NOT_EXACT'))
    async with w['session']() as db, db.begin():
        await _base(db, w, bottle, 12, 0)
    for client in (False, True):
        offer = await _post(http, w, client, body)
        _check(offer, 'P2')
        assert Decimal(offer['total']) == 136
        assert next(r for r in offer['lines'] if r['unit'] == 'bottle')['source'] == 'BASE_PRICE'

@pytest.mark.parametrize('client', [False, True])
@pytest.mark.parametrize('bound', [False, True])
async def test_replacement_consent(http, world, client, bound):
    w = world
    if bound:
        async with w['session']() as db, db.begin():
            case, bottle, _ = await _stock(db, w, bottle_price=10)
        pairs = [(case, 1), (bottle, 3)]
    else:
        pairs = [(UUID(w['sku']), 2)]
    buyer, cart, a, b = await _pair_of_drafts(w, client, pairs)
    raw = _body(*pairs)
    plain = await _post(http, w, client, raw)
    _check(plain, 'P2' if bound else 'S1')
    first = await _post(http, w, client, dict(raw, replaces_order_id=str(a)))
    second = await _post(http, w, client, dict(raw, replaces_order_id=str(b), previous_token=first['quote_token']))
    assert second['reconsent_reason'] == 'REPLACEMENT_CHANGED'
    assert first['total'] == second['total'] == plain['total']
    for offer, target in ((first, a), (second, b)):
        proof = _check(offer, 'P3', 'replace')['replacement']
        assert offer['replaces_order_id'] == proof['id'] == str(target) and len(proof['revision']) == 64

    async def validate(offer, target, reason=None):
        state = await _state(w)
        async with w['session']() as db, db.begin():
            args = dict(token=offer['quote_token'], request_key=uuid4().hex, replaces=target)
            if reason:
                with _reject(reason):
                    await prepare(db, buyer, cart, **args)
            else:
                assert isinstance(await prepare(db, buyer, cart, **args), NewSnapshot)
        assert await _state(w) == state
        _record('prepare_only', version=offer['signature_version'], target=target,
                signed_target=offer.get('replaces_order_id'), outcome=reason or 'valid')

    await validate(first, a)
    await validate(first, b, 'QUOTE_CONTEXT_CHANGED')
    await validate(first, None, 'QUOTE_CONTEXT_CHANGED')
    await validate(plain, a, 'QUOTE_CONTEXT_CHANGED')
    # Separate committed fixture edits, outside every preview/check interval.
    async with w['session']() as db, db.begin():
        assert (await db.execute(text("update orders set notes='revised' where id=:a"), {'a': a})).rowcount == 1
        assert (await db.execute(text('update order_items set quantity=quantity where order_id=:b'),
                                 {'b': b})).rowcount == len(pairs)
    await validate(first, a, 'DRAFT_REPLACEMENT_STALE')
    await validate(second, b, 'DRAFT_REPLACEMENT_STALE')


@pytest.mark.parametrize('client', [False, True])
async def test_raw_input(http, world, client):
    w = world
    item = dict(sellable_unit_id=w['sku'], sku_code='BOX', quantity=1)
    raw = dict(items=[item])
    for invalid in (True, 1.0, 1.25, '1', 0):
        await _post(http, w, client, dict(items=[dict(item, quantity=invalid)]), error=(422, 'VALIDATION_ERROR'))
    for invalid in (dict(unit_price='1'), dict(basis=[]), dict(policy_revision=1), dict(actor=w['actor']),
                    dict(signature_version='S1'), dict(tenant_id=w['wid'])):
        await _post(http, w, client, dict(raw, **invalid), error=(422, 'VALIDATION_ERROR'))
        await _post(http, w, client, dict(items=[dict(item, **invalid)]), error=(422, 'VALIDATION_ERROR'))
    await _post(http, w, client, dict(raw, replaces_order_id=None), error=(422, 'VALIDATION_ERROR'))
    await _post(http, w, client, dict(items=[dict(item, sku_code='NOT-BOX')]),
                error=(400, 'SELLABLE_UNIT_NOT_FOUND'))
    if client:
        await _post(http, w, client, dict(raw, retailer_id=w['rid']), error=(400, 'QUOTE_CONTEXT_CHANGED'))


async def test_current_access_and_scope(http, world, other_world):
    w = world
    body = _body((UUID(w['sku']), 1))
    _, _, a, _ = await _pair_of_drafts(w, False, [(UUID(w['sku']), 1)])
    target = dict(body, replaces_order_id=str(a))
    await _post(http, w, True, target, error=(403, 'DRAFT_REPLACEMENT_NOT_ALLOWED'))
    await _post(http, w, False, dict(body, retailer_id=other_world['rid']), error=(403, 'RETAILER_NOT_BOUND'))
    await _post(http, other_world, False, dict(_body((UUID(other_world['sku']), 1)), replaces_order_id=str(a)),
                error=(404, 'ORDER_NOT_FOUND'))
    await _post(http, w, True, body, headers=_auth(w, False), error=(403, 'NOT_RETAILER_OPERATOR'))

    @asynccontextmanager
    async def session():
        async with w['session']() as db, db.begin():
            yield db

    party = SimpleNamespace(session=session, wid=UUID(w['wid']), actor=UUID(w['actor']),
                            schema=w['schema'], password=w['owner_password'])
    _, email, pw = await joined(party, job='sales')
    sales = await login(http, party, email=email, password=pw)
    view = await _post(http, w, False, body, headers=sales)
    _check(view, 'S1')
    await _post(http, w, False, target, headers=sales, error=(403, 'PERMISSION_DENIED'))
    async with session() as db:
        service = StaffManagementService(db, w['wid'], w['schema'])
        role = next(t for t in await service.templates(w['actor']) if t['key'] == 'sales')
        assert 'orders:create' in role['permission_codes'] and 'orders:update' not in role['permission_codes']
        codes = sorted(set(role['permission_codes']) - {'orders:create'})
        await service.edit_template(w['actor'], 'sales', codes, role['version'])
    await _post(http, w, False, dict(body, previous_token=view['quote_token']), headers=sales,
                error=(403, 'PERMISSION_DENIED'))
    await _post(http, w, True, body)
    result = await http.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_auth(w, False))
    assert result.status_code == 200
    await _post(http, w, True, body, error=(403, 'BINDING_NOT_ACTIVE'))
    await _post(http, w, False, body, error=(403, 'RETAILER_NOT_BOUND'))


async def test_conflicting_request_session_fails_closed(http, world):
    w = world
    wrong = str(uuid4())

    async def conflict(request: Request):
        # Negative control only. Poison this request's real session after auth.
        db = get_tenant_context(request).session
        db.info['tenant_id'] = wrong
        try:
            yield
        finally:
            assert db.info['tenant_id'] == wrong

    for client, handler in enumerate((boundary.preview_merchant, boundary.preview_client)):
        http._transport.app.add_api_route(PATHS[client] + '/conflict', handler, methods=['POST'],
                                         dependencies=[Depends(conflict)])
        body = _body((UUID(w['sku']), 1))
        await _post(http, w, client, body, suffix='conflict', error=(403, 'QUOTE_CONTEXT_CHANGED'))
        _check(await _post(http, w, client, body), 'S1')


async def test_two_active_customers(http, world):
    w = world
    other = uuid4()
    async with w['session']() as db, db.begin():
        await db.execute(text("insert into public.retailers(id,phone,name) values(:r,:p,'Second buyer')"),
                         {'r': other, 'p': '+256' + str(other.int)[:12]})
        await db.execute(text("""insert into public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) values(:w,:r,'active',0)"""),
            {'w': UUID(w['wid']), 'r': other})
    _, _, a, _ = await _pair_of_drafts(w, False, [(UUID(w['sku']), 1)])
    body = _body((UUID(w['sku']), 1))
    target = dict(body, replaces_order_id=str(a))
    valid = await _post(http, w, False, target)
    _check(valid, 'P3', 'replace')
    _check(await _post(http, w, False, dict(body, retailer_id=str(other))), 'S1')
    await _post(http, w, False, dict(target, retailer_id=str(other)), error=(404, 'ORDER_NOT_FOUND'))
    await _post(http, w, False, dict(body, retailer_id=str(other), previous_token=valid['quote_token']),
                error=(409, 'QUOTE_CONTEXT_CHANGED'))
