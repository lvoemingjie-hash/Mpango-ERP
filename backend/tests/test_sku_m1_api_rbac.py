"""Registered-route RBAC contract for catalog products and packaging."""

from __future__ import annotations

from fastapi.routing import APIRoute

from api.middleware.rbac import RequireOwner, RequirePermission
from api.v1.catalog_products import router


def _route_permissions() -> dict[tuple[str, str], str | type[RequireOwner]]:
    result = {}
    for route in router.routes:
        assert isinstance(route, APIRoute) and route.methods, route
        guards = [
            dependency.call
            for dependency in route.dependant.dependencies
            if isinstance(dependency.call, (RequirePermission, RequireOwner))
        ]
        assert len(guards) == 1, f"{route.path} must have exactly one RBAC dependency"
        guard = guards[0]
        for method in route.methods:
            key = (method, route.path)
            assert key not in result, f"Duplicate catalog route: {key}"
            result[key] = RequireOwner if isinstance(guard, RequireOwner) else guard.permission
    return result


def test_catalog_product_routes_use_exact_read_create_update_permissions() -> None:
    assert _route_permissions() == {
        ("GET", ""): "skus:read",
        ("POST", ""): "skus:create",
        ("GET", "/{product_id}"): "skus:read",
        ("PUT", "/{product_id}"): "skus:update",
        ("POST", "/{product_id}/sellable-units"): "skus:create",
        ("PUT", "/{product_id}/sellable-units/{sellable_unit_id}"): "skus:update",
        ("GET", "/{product_id}/case-bottle-bindings"): "skus:read",
        ("POST", "/{product_id}/case-bottle-bindings"): RequireOwner,
    }
