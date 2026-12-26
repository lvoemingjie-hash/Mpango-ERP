"""A cancelled order may identify a receipt, never a new declaration."""
from uuid import uuid4

import pytest

from tests.s1_pricing_quote.test_pack_draft_boundary import _headers, _pack, _post, cold
from tests.s1_pricing_quote.test_pack_replace_boundary import _original, _p3, _window


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_cancelled_declaration_history(cold, world, replace):
    pairs, _ = await _pack(world)
    oid = await _original(cold, world, True, pairs)
    url = f"/api/v1/client/orders/{oid}"
    actor = _headers(world, True)
    headers = {**actor, "X-Declaration-Idempotency-Key": uuid4().hex}
    body = {"method": "cash", "declared_amount": "5"}
    async with cold() as h:
        first = await h.post(url + "/declare", headers=headers, json=body)
        assert first.status_code == 201
        original = first.json()["data"]
        assert original["status"] == "pending"
        if replace:
            offer, _ = await _p3(cold, world, True, oid, [pairs[0], (pairs[1][0], 2)])
            result = await _post(cold, world, True, offer, uuid4().hex, target=oid)
            assert result.status_code == 201
        else:
            assert (await h.post(url + "/cancel", headers=actor)).status_code == 200

    before = await _window(world)
    assert before[1][oid]["status"] == "cancelled"
    async with cold() as h:
        replay = await h.post(url + "/declare", headers=headers, json=body)
        assert replay.status_code == 200
        assert replay.json()["data"]["id"] == original["id"]
        assert replay.json()["data"]["status"] == "pending"
        conflict = await h.post(url + "/declare", headers=headers, json={**body, "declared_amount": "6"})
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "DECLARATION_IDEMPOTENCY_KEY_CONFLICT"
        fresh = await h.post(url + "/declare", headers={**actor, "X-Declaration-Idempotency-Key": uuid4().hex}, json=body)
        assert fresh.status_code == 409, "CANCELLED_MUST_NOT_CREATE_PENDING"
        assert fresh.json()["code"] == "DECLARATION_ORDER_CANCELLED"
    assert await _window(world) == before
