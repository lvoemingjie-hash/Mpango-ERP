"""Explicit assembly on a fresh isolated app only. Not imported by the default app."""
from fastapi import APIRouter, FastAPI
from starlette.middleware import Middleware
from starlette.routing import get_route_path

from api.middleware.idempotency import IdempotencyMiddleware
from api.v1 import (
    order_negotiations as negotiation, orders, pack_confirmation_boundary as confirmation,
    pack_draft_boundary as drafts, pack_negotiation_boundary as proposals,
    pack_quote_boundary as quotes, pack_reorder_boundary as reorder,
)
from api.v1.client import orders as client

_M = '/api/v1/orders'
_C = '/api/v1/client/orders'
# The client create slot dispatches BOTH ordinary and reorder requests.
_DECISIONS = {
    _M + '/quote': (orders.preview_order_quote, quotes.preview_merchant),
    _C + '/quote': (client.preview_order_quote, quotes.preview_client),
    _M: (orders.create_order, drafts.create_merchant),
    _C: (client.create_order, reorder.submit_client_order),
    _M + '/{order_id}/replace-draft': (orders.replace_merchant_draft, drafts.replace_merchant),
    _C + '/{order_id}/replace-draft': (client.replace_client_draft, drafts.replace_client),
    _C + '/{source_order_id}/reorder/quote': (client.preview_reorder_quote, reorder.preview_reorder_quote),
    _M + '/{order_id}/negotiations': (negotiation.merchant_propose, proposals.propose),
    _C + '/{order_id}/negotiations/{proposal_id}/accept': (negotiation.client_accept, proposals.accept),
    _M + '/{order_id}/confirm': (orders.confirm_order, confirmation.confirm),
}


class _TransactionCache(IdempotencyMiddleware):
    """Let the business transaction arbitrate retries before any response lookup."""

    def __init__(self, app, *, decisions, **options):
        super().__init__(app, **options)
        self._decisions = decisions

    async def dispatch(self, request, call_next):
        if request.method == 'POST':
            # Use the router's decoded segments, including alternate UUID spellings.
            # Also avoid caching a redirect to a decision's canonical path.
            path = get_route_path(request.scope).rstrip('/')
            if any(pattern.fullmatch(path) for pattern in self._decisions):
                return await call_next(request)
        return await super().dispatch(request, call_next)


def install_transaction_candidate(app: FastAPI) -> None:
    """Replace exact slots before first use. Fail on missing, duplicate or changed routes."""
    if app.middleware_stack is not None or app.openapi_schema is not None:
        raise RuntimeError('Expected an unused application')
    layers = [(i, layer) for i, layer in enumerate(app.user_middleware)
              if layer.cls is IdempotencyMiddleware]
    if len(layers) != 1:
        raise RuntimeError('Expected one response cache')
    index, old = layers[0]
    routes = list(app.routes)
    decisions = []
    for path, (original, handler) in _DECISIONS.items():
        slots = [i for i, route in enumerate(routes)
                 if route.path == path and 'POST' in route.methods]
        if len(slots) != 1:
            raise RuntimeError(f'Expected one POST {path}')
        slot = slots[0]
        route = routes[slot]
        if route.endpoint is not original or route.methods != {'POST'} or route.dependencies:
            raise RuntimeError(f'Unexpected contract for POST {path}')
        router = APIRouter()
        router.add_api_route(path, handler, methods=['POST'], status_code=route.status_code,
                             response_model=route.response_model, name=route.name)
        routes[slot] = router.routes[0]
        decisions.append(routes[slot].path_regex)

    # The original S3 reject/withdraw handlers already bypass the response cache.
    layer = Middleware(_TransactionCache, *old.args, decisions=tuple(decisions), **old.kwargs)
    app.router.routes[:] = routes
    app.user_middleware[index] = layer
