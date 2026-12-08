"""Mount the existing capture endpoints inside the Harness server."""

from collections.abc import Awaitable, Callable

from fastapi import FastAPI
from fastapi.routing import APIRoute

from .analytics import router as analytics_router
from .db import clean_expired, initialize
from .settings import get_settings

CAPTURE_PATHS = {
    "/v1/admin/analytics/departments",
    "/v1/admin/analytics/summary",
    "/v1/admin/analytics/interactions",
    "/v1/admin/analytics/collaborators",
    "/v1/admin/analytics/collaborators/{employee_code}/interactions/search",
    "/v1/admin/analytics/collaborators/{employee_code}/export",
    "/v1/admin/analytics/collaborators/export",
    "/v1/admin/analytics/departments/{department_code}/export",
    "/v1/admin/analytics/collaborators/{employee_code}/interactions/{interaction_id}",
    "/v1/admin/analytics/tv",
    "/v1/admin/analytics/tv-interactions",
    "/v1/admin/machines/assignment-requests",
    "/v1/admin/machines/health",
    "/v1/admin/conversation-delete-attempts",
    "/v1/admin/machines/{installation_id}/archive",
    "/v1/admin/machines/{installation_id}/unarchive",
    "/v1/admin/machines/{installation_id}/assignment-request/approve",
    "/v1/admin/machines/{installation_id}/assignment-request/reject",
    "/v1/artifact-metadata",
    "/v1/conversation-delete-attempts",
    "/v1/artifact-metadata/recent",
    "/v1/interactions",
    "/v1/interactions/{interaction_id}",
    "/v1/employees/{employee_code}/export",
    "/v1/interactions/{interaction_id}/response",
    "/v1/machines",
    "/v1/machines/{installation_id}",
    "/v1/machines/{installation_id}/health",
    "/v1/machines/{installation_id}/assignment-request",
    "/v1/stream-captures",
    "/v1/stream-captures/recent",
}


def capture_app(*, protect_content: Callable[[str, str], Awaitable[str]] | None = None) -> FastAPI:
    from .main import app as legacy_app

    embedded = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    embedded.state.protect_content = protect_content
    analytics_routes = tuple(
        route for route in analytics_router.routes
        if isinstance(route, APIRoute) and route.path in CAPTURE_PATHS
    )
    analytics_keys = {(route.path, frozenset(route.methods or ())) for route in analytics_routes}
    legacy_routes = tuple(
        route for route in legacy_app.router.routes
        if isinstance(route, APIRoute) and route.path in CAPTURE_PATHS
        and (route.path, frozenset(route.methods or ())) not in analytics_keys
    )
    embedded.router.routes.extend((*legacy_routes, *analytics_routes))
    embedded.exception_handlers.update(legacy_app.exception_handlers)
    return embedded


def initialize_capture_store() -> None:
    settings = get_settings()
    initialize(settings)
    clean_expired(settings)


def clean_capture_store() -> int:
    return clean_expired(get_settings())
