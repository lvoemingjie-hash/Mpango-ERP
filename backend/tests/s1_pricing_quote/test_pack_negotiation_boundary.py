"""Real request transactions. Only the two proposed POSTs differ from production."""
import asyncio
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from api.v1 import order_negotiations as live, pack_negotiation_boundary as candidate
from core.security import create_contextual_token, hash_password
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_draft_boundary import (
    _edge, _hash, _headers, _log, _offer, _pack, _post, _read, _success, call_id, cold,
)
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _policy
from tests.s1_pricing_quote.test_pack_replace_boundary import _original, _window

pytestmark = pytest.mark.asyncio
M = '/api/v1/orders/{order_id}/negotiations'
C = '/api/v1/client/orders/{order_id}/negotiations'
PROPOSALS = 'order_negotiation_proposals'


async def _http(cold, w, source, action, *, proposal=None, key=None, body=None,
                client=None, legacy=False, lost=False):
    if client is None:
        client = action in ('accept', 'reject')
    client_path = client if action == 'list' else action in ('accept', 'reject')
    path = (C if client_path else M).format(order_id=source)
    if proposal:
        path += f"/{proposal['id']}/{action}"
        if body is None:
            body = {k: proposal[k] for k in ('version', 'digest')}
    headers = _headers(w, client)
    if key:
        headers['X-Idempotency-Key'] = key
    async with cold() as h:
        app = h._transport.app
        if not legacy:
            for pattern, old, new in (
                (M, live.merchant_propose, candidate.propose),
                (C + '/{proposal_id}/accept', live.client_accept, candidate.accept),
            ):
                route, = [r for r in app.routes if r.path == pattern and 'POST' in r.methods]
                assert route.endpoint is old
                app.routes.remove(route)
                app.add_api_route(pattern, new, methods=['POST'], status_code=route.status_code,
                                  response_model=route.response_model)
        marker = call_id.set(uuid4().hex[:12])
        try:
            if action == 'list':
                r = await h.get(path, headers=headers)
            else:
                r = await h.post(path, json=body, headers=headers)
            assert 'X-Idempotency-Replayed' not in r.headers
            assert not key or key not in r.text
            public = r.text
            if r.status_code == 422 and body and 's3_pack_version' in body:
                # A validation location may name a rejected client field, never a server fact.
                errors = r.json()['details']['validation_errors']
                assert {tuple(e['loc']) for e in errors} == {('body', 'total'), ('body', 's3_pack_version')}
                assert all(e['type'] == 'extra_forbidden' and e['input'] == body[e['loc'][1]] for e in errors)
                assert public.count('s3_pack_version') == 1
                public = public.replace('s3_pack_version', '')
            assert not any(k in public for k in ('s3_pack_', 'policy_revision', 'accept_key_digest',
                                                 'accepted_intent_digest', 'quote_seen', 'quote_resolved',
                                                 'wholesaler_id', 'tenant_user_id', 'decided_by'))
            _log('s3_http', tenant=w['wid'], path=path, client=client, action=action,
                 legacy=legacy, store=id(h.store), lost=lost, status=r.status_code,
                 key_digest=_hash(key) if key else None, body=body,
                 error=r.json().get('code') if 400 <= r.status_code < 500 else None)
            if lost:
                assert r.status_code == 200
                return None
            return r
        finally:
            call_id.reset(marker)


def _data(r, status=200):
    assert r.status_code == status, r.status_code
    assert r.json()['success']
    return r.json()['data']


async def _terms(w, pairs, ttl=600):
    async with w['session']() as db:
        expiry = await db.scalar(text('SELECT clock_timestamp()')) + timedelta(seconds=ttl)
    return dict(lines=[dict(sku_id=str(sid), unit_price='108' if i == 0 else '9')
                       for i, (sid, _) in enumerate(pairs)], expires_at=expiry.isoformat())


async def _proposal(cold, w, a, pairs, *, ttl=600, legacy=False):
    body = await _terms(w, pairs, ttl)
    before, _ = await _window(w)
    p = _data(await _http(cold, w, a, 'propose', body=body, legacy=legacy), 201)
    after, _ = await _window(w)
    assert p['source_order_id'] == a and p['status'] == 'pending' and not p['accepted_order_id']
    assert set(after[PROPOSALS]) - set(before[PROPOSALS]) == {p['id']}
    assert before[PROPOSALS].items() <= after[PROPOSALS].items()
    assert after == {**before, PROPOSALS: after[PROPOSALS]}
    _log('offered', view=p)
    return p


async def _refused(cold, w, a, action, status, code, **kwargs):
    before = await _window(w)
    r = await _http(cold, w, a, action, **kwargs)
    assert await _window(w) == before
    assert r.status_code == status, r.status_code
    if code:
        assert r.json().get('code') == code, r.json().get('code')
    assert not r.json().get('data')


async def _decision(cold, w, a, p, key, *, lost=False):
    before = await _window(w)
    r = await _http(cold, w, a, 'accept', proposal=p, key=key, lost=lost)
    if not lost:
        view = _data(r)
        assert view['status'] == 'accepted' and not view['replayed']
    oid = await _committed(w, a, p, key, before)
    if not lost:
        assert view['accepted_order_id'] == oid
    return oid


async def _committed(w, a, p, key, before):
    original, old = before
    rows, orders = await _window(w)
    oid, = set(orders) - set(old)
    assert [i for i, o in orders.items() if o['target'] == a] == [oid]
    assert orders[a] == dict(old[a], status='cancelled') and old[a]['status'] == 'draft'
    assert orders[oid]['status'] == 'draft' and orders[oid]['key_digest'] == _hash(key)
    assert orders[oid]['currency'] == p['currency'] == w['currency']
    assert Decimal(orders[oid]['total']) == Decimal(p['total'])
    for table, prior in original.items():
        if table in ('orders', PROPOSALS):
            changed = a if table == 'orders' else p['id']
            assert set(rows[table]) == set(prior) | ({oid} if table == 'orders' else set())
            assert [i for i in prior if rows[table][i] != prior[i]] == [changed]
        elif table == 'order_items':
            assert prior.items() <= rows[table].items()
            assert len(rows[table]) == len(prior) + len(p['lines'])
        else:
            assert rows[table] == prior, table
    async with w['session']() as db:
        record = (await db.execute(text("""
            SELECT p.status,p.payload,p.accept_key_digest,p.accepted_intent_digest,p.decided_by,p.created_by,
                   o.creation_operation,o.creation_fingerprint,o.quote_seen,o.quote_resolved
            FROM order_negotiation_proposals p JOIN orders o ON o.id=p.accepted_order_id
            WHERE p.id=:pid AND o.id=:oid AND p.source_order_id=:a"""),
            dict(pid=UUID(p['id']), oid=UUID(oid), a=UUID(a)))).one()
        assert (record.status, record.creation_operation) == ('accepted', 'client-negotiation')
        assert str(record.decided_by) == w['customer'] and str(record.created_by) == w['actor']
        assert record.accepted_intent_digest == record.creation_fingerprint and record.accept_key_digest == _hash(key)
        q = record.quote_seen
        assert q == record.quote_resolved and q['s3_pack_version'] == record.payload['s3_pack_version'] == 1
        assert q['s3_pack_basis'] == record.payload['s3_pack_basis']
        assert q['lines'] == p['lines'] == record.payload['lines']
        assert q['negotiation'] == {k: p[k] for k in ('id', 'version', 'digest', 'expires_at')}
        sold = (await db.execute(text("""SELECT sellable_unit_id,quantity,unit_snapshot,unit_price,subtotal
            FROM order_items WHERE order_id=:oid"""), dict(oid=UUID(oid)))).all()
        assert set(map(tuple, sold)) == {(UUID(i['sku_id']), i['quantity'], i['unit'],
                                          Decimal(i['unit_price']), Decimal(i['subtotal'])) for i in p['lines']}
        _log('agreement', source=a, proposal=p['id'], successor=oid, total=q['total'],
             currency=q['currency'], lines=q['lines'], basis=q['s3_pack_basis'],
             key_digest=record.accept_key_digest, intent=record.accepted_intent_digest)
    return oid


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_price_is_not_permission(world, cold):
    w, key = world, uuid4().hex
    pairs, group = await _pack(w)
    a = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs)
    suffix = '.00' if w['currency'] == 'KES' else ''
    assert (p['original_total'], p['total']) == ('150' + suffix, '135' + suffix)
    assert {(x['unit'], x['quantity'], x['unit_price']) for x in p['lines']} == {
        ('box', 1, '108' + suffix), ('bottle', 3, '9' + suffix)}
    before = await _window(w)
    for client in (True, False):
        assert _data(await _http(cold, w, a, 'list', client=client))['items'] == [p]
    assert await _window(w) == before
    async with w['session']() as db, db.begin():
        await _base(db, w, pairs[0][0], 132, 0)
    _, current = await _offer(cold, w, True, pairs)
    assert current['total'] == '162' + suffix
    oid = await _decision(cold, w, a, p, key, lost=True)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    saved = await _window(w)
    for client, order in ((True, a), (False, oid)):
        result, = _data(await _http(cold, w, order, 'list', client=client))['items']
        assert result == dict(p, status='accepted', accepted_order_id=oid)
    replay = _data(await _http(cold, w, a, 'accept', proposal=p, key=key))
    assert replay == dict(result, replayed=True)
    assert await _window(w) == saved
    _log('replay', source=a, successor=oid, current=current['total'], agreed=replay['total'])


async def test_reopened_policy_requires_fresh_agreement(world, cold):
    w = world
    pairs, group = await _pack(w)
    a = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    await _refused(cold, w, a, 'accept', 409, 'BOTTLE_SALE_DISABLED', proposal=p, key=uuid4().hex)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, AUTO, 2)
    before = await _window(w)
    r = await _http(cold, w, a, 'accept', proposal=p, key=uuid4().hex)
    after = await _window(w)
    _log('reopening', source=a, status=r.status_code, new_orders=sorted(set(after[1]) - set(before[1])),
         source_status=after[1][a]['status'])
    assert r.status_code == 409 and after == before, 'POLICY_REVISION_CANNOT_REVIVE'
    assert r.json()['code'] == 'NEGOTIATION_REPROPOSE_REQUIRED'
    assert _data(await _http(cold, w, a, 'withdraw', proposal=p))['status'] == 'withdrawn'
    await _refused(cold, w, a, 'accept', 409, 'NEGOTIATION_ALREADY_DECIDED', proposal=p, key=uuid4().hex)
    new = await _proposal(cold, w, a, pairs)
    assert new['version'] == p['version'] + 1 and new['digest'] != p['digest']
    oid = await _decision(cold, w, a, new, uuid4().hex)
    async with w['session']() as db:
        facts = await db.scalar(text("SELECT quote_seen->'s3_pack_basis' FROM orders WHERE id=:id"),
                                dict(id=UUID(oid)))
        assert [x['policy_revision'] for x in facts if x['role'] == 'bottle'] == [3]


async def test_case_only_and_pre_basis_history(world, cold):
    w = world
    pairs, group = await _pack(w)
    a = await _original(cold, w, True, pairs)
    b = await _original(cold, w, True, pairs)
    old = await _proposal(cold, w, a, pairs, legacy=True)
    assert _data(await _http(cold, w, a, 'list', client=True))['items'] == [old]
    await _refused(cold, w, a, 'accept', 409, 'NEGOTIATION_BASIS_MISSING', proposal=old, key=uuid4().hex)
    assert _data(await _http(cold, w, a, 'reject', proposal=old))['status'] == 'rejected'
    body, view = await _offer(cold, w, True, pairs[:1])
    key = uuid4().hex
    case = _success(await _post(cold, w, True, body, key), True, view)
    assert case == await _read(w, True, key, view)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    await _refused(cold, w, b, 'propose', 409, 'BOTTLE_SALE_DISABLED', body=await _terms(w, pairs))
    p = await _proposal(cold, w, case, pairs[:1])
    await _decision(cold, w, case, p, uuid4().hex)


async def test_equal_drafts_are_not_interchangeable(world, other_world, cold):
    w, key = world, uuid4().hex
    pairs = [(w['sku'], 2)]
    a = await _original(cold, w, True, pairs)
    b = await _original(cold, w, True, pairs)
    terms = await _terms(w, pairs)
    await _refused(cold, w, a, 'propose', 422, 'VALIDATION_ERROR', body=dict(terms, total='1', s3_pack_version=71))
    await _refused(cold, w, a, 'propose', 403, 'PERMISSION_DENIED', client=True, body=terms)
    p = await _proposal(cold, w, a, pairs)
    q = await _proposal(cold, w, b, pairs)
    assert p['total'] == q['total'] and a != b
    await _refused(cold, w, a, 'accept', 404, 'NEGOTIATION_NOT_FOUND', proposal=q, key=key)
    for wrong in (dict(p, version=2), dict(p, digest=q['digest'])):
        await _refused(cold, w, a, 'accept', 409, 'NEGOTIATION_INTENT_CONFLICT', proposal=wrong, key=key)
    await _refused(cold, w, a, 'accept', 400, 'MISSING_IDEMPOTENCY_KEY', proposal=p)
    await _refused(cold, w, a, 'accept', 403, None, proposal=p, key=key, client=False)
    await _refused(cold, w, a, 'withdraw', 403, 'PERMISSION_DENIED', proposal=p, client=True)
    await _refused(cold, w, a, 'reject', 403, None, proposal=p, client=False)
    before = await _window(w)
    await _refused(cold, other_world, a, 'accept', 404, 'ORDER_NOT_FOUND', proposal=p, key=key)
    await _refused(cold, other_world, a, 'list', 404, 'ORDER_NOT_FOUND', client=True)
    assert await _window(w) == before
    await _decision(cold, w, a, p, key)
    await _refused(cold, w, b, 'accept', 409, 'NEGOTIATION_IDEMPOTENCY_CONFLICT', proposal=q, key=key)
    assert _data(await _http(cold, w, b, 'reject', proposal=q))['status'] == 'rejected'
    await _refused(cold, w, b, 'accept', 409, 'NEGOTIATION_ALREADY_DECIDED', proposal=q, key=uuid4().hex)


async def test_other_customer_cannot_read_or_accept(world, cold):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs)
    uid, rid = uuid4(), uuid4()
    async with w['session']() as db, db.begin():
        epoch = await db.scalar(text("""INSERT INTO users(id,email,password_hash,is_active)
            VALUES (:id,:email,:hash,true) RETURNING credential_epoch"""),
            dict(id=uid, email=uid.hex + '@example.com', hash=hash_password(secrets.token_urlsafe(32))))
        await db.execute(text("""INSERT INTO user_roles(user_id,role_id)
            SELECT :id,id FROM roles WHERE name='retailer_operator'"""), dict(id=uid))
        await db.execute(text("INSERT INTO public.retailers(id,phone,name) VALUES(:id,:p,'Control')"),
                         dict(id=rid, p='+256' + str(rid.int)[:12]))
        await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,tenant_user_id,status,outstanding_balance)
            VALUES(:wid,:rid,:uid,'active',0)"""), dict(wid=UUID(w['wid']), rid=rid, uid=uid))
    other = dict(w, client_token=create_contextual_token(
        str(uid), ['retailer_operator'], w['wid'], w['schema'], credential_epoch=epoch))
    await _offer(cold, other, True, pairs)
    await _refused(cold, other, a, 'list', 404, 'ORDER_NOT_FOUND', client=True)
    await _refused(cold, other, a, 'accept', 404, 'ORDER_NOT_FOUND', proposal=p, key=uuid4().hex)


@pytest.mark.parametrize('loss', ['client:orders:read', 'client:orders:create', 'unlink'])
async def test_authority_before_acceptance_and_receipt(world, cold, loss):
    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    b = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs)
    q = await _proposal(cold, w, b, pairs)
    await _decision(cold, w, a, p, key)
    if loss == 'unlink':
        async with cold() as h:
            r = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_headers(w, False))
            assert r.status_code == 200
        reason = 'BINDING_NOT_ACTIVE'
    else:
        async with w['session']() as db, db.begin():
            assert (await db.execute(text("""DELETE FROM role_permissions
                WHERE permission_id IN (SELECT id FROM permissions WHERE code=:c)"""), dict(c=loss))).rowcount
        reason = 'PERMISSION_DENIED'
    await _refused(cold, w, a, 'accept', 403, reason, proposal=p, key=key)
    await _refused(cold, w, b, 'accept', 403, reason, proposal=q, key=uuid4().hex)


@pytest.mark.parametrize('permission', ['pricing:write', 'orders:update'])
async def test_merchant_needs_both_permissions(world, cold, permission):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    async with w['session']() as db, db.begin():
        assert (await db.execute(text("""DELETE FROM role_permissions
            WHERE permission_id IN (SELECT id FROM permissions WHERE code=:c)"""), dict(c=permission))).rowcount
    await _refused(cold, w, a, 'propose', 403, 'PERMISSION_DENIED', body=await _terms(w, pairs))


@pytest.mark.parametrize('expire', [False, True])
async def test_blocked_acceptance_and_concurrent_retry(world, cold, expire):
    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs, ttl=10 if expire else 600)
    deadline = datetime.fromisoformat(p['expires_at'])
    before = await _window(w)
    pending = []
    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM orders WHERE id=:a FOR UPDATE'),
                                   dict(a=UUID(a)))
        try:
            pending.append(asyncio.create_task(_http(cold, w, a, 'accept', proposal=p, key=key)))
            first = await _edge(observer, pid, 'orders', pending[0])
            clock = text('SELECT clock_timestamp()')
            start = await observer.scalar(clock)
            assert start < deadline
            if expire:
                async with asyncio.timeout(15):
                    while await observer.scalar(clock) < deadline:
                        await asyncio.sleep(.025)
            else:
                pending.append(asyncio.create_task(_http(cold, w, a, 'accept', proposal=p, key=key)))
                await _edge(observer, first, 'pg_advisory_xact_lock', pending[1])
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=first))
            release = await observer.scalar(clock)
            assert (release >= deadline) == expire
            _log('release', source=a, blocker=pid, first=first, start=start, release=release, deadline=deadline)
            await blocker.commit()
            results = await asyncio.gather(*pending)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    if expire:
        assert results[0].status_code == 409 and results[0].json()['code'] == 'NEGOTIATION_EXPIRED'
        assert await _window(w) == before
    else:
        oid = await _committed(w, a, p, key, before)
        accepted, replay = map(_data, results)
        assert not accepted['replayed'] and replay == dict(accepted, replayed=True)
        assert replay['accepted_order_id'] == oid


async def test_outer_commit_failure_and_recovery(world, cold):
    from database.session import async_engine

    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    p = await _proposal(cold, w, a, pairs)
    before = await _window(w)
    staged, errors = [], []

    def inject(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        row = session.execute(text("""SELECT pg_backend_pid() AS pid,o.id,o.status,
            s.status AS original,p.status AS decision,(SELECT count(*) FROM order_items WHERE order_id=o.id) AS n
            FROM orders o JOIN orders s ON o.replaces_order_id=s.id
            JOIN order_negotiation_proposals p ON p.accepted_order_id=o.id
            WHERE p.id=:p AND s.id=:a AND o.creation_key_digest=:d"""),
            dict(p=UUID(p['id']), a=UUID(a), d=_hash(key))).one()
        assert (row.status, row.original, row.decision, row.n) == ('draft', 'cancelled', 'accepted', 2)
        assert await_only(_window(w)) == before
        staged.append(str(row.id))
        _log('commit_fault', source_order=a, writer=row.pid, oid=row.id, items=row.n,
             source_status=row.original, decision=row.decision, externally_visible=False)
        session.execute(text('DECLARE acceptance_failure CURSOR WITH HOLD FOR '
                             'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))

    def failed(context):
        errors.append(getattr(context.original_exception, 'sqlstate', None))
        _log('database_error', sqlstate=errors[-1])

    event.listen(Session, 'before_commit', inject)
    event.listen(async_engine.sync_engine, 'handle_error', failed)
    try:
        result = await _http(cold, w, a, 'accept', proposal=p, key=key)
    finally:
        event.remove(Session, 'before_commit', inject)
        event.remove(async_engine.sync_engine, 'handle_error', failed)
    assert len(staged) == 1 and errors == ['22012'] and result.status_code == 500
    assert await _window(w) == before
    oid = await _decision(cold, w, a, p, key)
    assert oid not in staged
    saved = await _window(w)
    replay = _data(await _http(cold, w, a, 'accept', proposal=p, key=key))
    assert replay['replayed'] and replay['accepted_order_id'] == oid
    assert await _window(w) == saved
