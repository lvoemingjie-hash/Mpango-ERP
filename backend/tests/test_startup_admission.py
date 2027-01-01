"""Startup and admission invariants of the actual runtime application."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import main
from api.app import configure_app
from api.v1.pack_transaction_boundary import _DECISIONS, _TransactionCache
from core.jobs.local_queue import LocalJobQueue


def test_startup_slots():
    assert main._assembled(main.app)
    assert len(_DECISIONS) == 10
    assert sum(layer.cls is _TransactionCache for layer in main.app.user_middleware) == 1
    for path, (_, handler) in _DECISIONS.items():
        assert [r.endpoint for r in main.app.routes if r.path == path and "POST" in r.methods] == [handler]


@pytest.mark.parametrize("duplicate", [False, True])
def test_missing_slot(duplicate):
    app = FastAPI()
    configure_app(app, main.settings)
    slot = next(r for r in app.routes if r.path == "/api/v1/client/products" and "GET" in r.methods)
    if duplicate:
        app.router.routes.append(slot)
    else:
        app.router.routes.remove(slot)
    with pytest.raises(RuntimeError, match="Expected one GET"):
        main._install_boundaries(app)
    assert not hasattr(app.state, "startup_ready")


@pytest.mark.asyncio
async def test_no_lifespan():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as http:
        assert (await http.get("/health/live")).status_code == 200
        for path in ("/api/v1/orders", "/api/v1/exports"):
            response = await http.post(path)
            assert response.status_code == 503
            assert response.json()["code"] == "SERVICE_NOT_READY"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/readyz", "/healthy", "/health/ready"])
async def test_readiness_aliases(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://localhost") as http:
        response = await http.get(path)
        assert response.status_code == 503
        assert response.json()["checks"]["admission"]["status"] == "unhealthy"


@pytest.mark.asyncio
async def test_owner_required(monkeypatch, admission_test_tenant):
    queue = LocalJobQueue(1)
    assert not await queue.admission_ready()
    await queue.start()
    try:
        assert await queue.admission_ready()
        monkeypatch.setattr(main.app.state, "admitting", queue, raising=False)
        monkeypatch.setattr(main, "_job_queue", queue)
        monkeypatch.setattr(main, "_shutdown_event", asyncio.Event())
        monkeypatch.setattr(main, "_shutdown_task", None)
        assert await main._startup_ready(main.app)
        main._shutdown_event.set()
        assert not await main._startup_ready(main.app)
        main._shutdown_event.clear()
        with monkeypatch.context() as scope:
            scope.setattr(main, "_contract_ready", AsyncMock(return_value=False))
            assert not await main._startup_ready(main.app)
        with monkeypatch.context() as scope:
            scope.setattr(queue, "_monitor", None)
            assert not await main._startup_ready(main.app)
        with monkeypatch.context() as scope:
            scope.setattr(queue, "_read_generation", lambda: None)
            assert not await main._startup_ready(main.app)
    finally:
        await queue.stop()
    assert not await queue.admission_ready()
