from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from app.core.database import async_session
from app.packages_auth import service as auth_service

PUBLIC_PREFIXES = (
    "/api/auth/state",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/bootstrap",
    "/api/auth/recover-password",
    "/api/bus/in/",
    "/api/webhooks/",
)
PUBLIC_EXACT = {"/api/health", "/api/health/live", "/api/health/ready", "/live", "/ready", "/docs", "/openapi.json", "/redoc"}


SELF_SERVICE_PATHS = {"/api/auth/me", "/api/auth/change-password", "/api/auth/logout"}
ADMIN_ONLY_PREFIXES = (
    "/api/auth/users",
    "/api/auth/sessions",
    "/api/auth/settings",
    "/api/secrets",
    "/api/sql-console",
    "/api/production/backups",
    "/api/production/export-config",
    "/api/production/import-config",
    "/api/production/update-mode",
    "/api/production/workers/pause",
    "/api/production/workers/resume",
    "/api/audit/cleanup",
    "/api/retention/cleanup",
)
ADMIN_READ_PREFIXES = ("/api/production/exports",)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _rbac_denied_reason(method: str, path: str, role: str) -> str | None:
    if path in SELF_SERVICE_PATHS or role == "admin":
        return None
    if any(path.startswith(prefix) for prefix in ADMIN_ONLY_PREFIXES):
        return "Admin role required"
    if method not in SAFE_METHODS and (path.startswith("/api/packages") or path.startswith("/api/retention")):
        return "Admin role required"
    if role == "viewer":
        if any(path.startswith(prefix) for prefix in ADMIN_READ_PREFIXES):
            return "Admin role required"
        if method not in SAFE_METHODS:
            return "Write access requires operator or admin role"
    return None


async def optional_auth_guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.method == "OPTIONS":
        return await call_next(request)
    path = request.url.path
    if _is_public(path) or not path.startswith("/api/"):
        return await call_next(request)

    # Perform auth check in a dedicated short-lived session and close it before call_next
    user = None
    async with async_session() as session:
        try:
            outcome, user = await auth_service.resolve_api_access(session, request)
            if outcome == "bootstrap_required":
                await session.commit()
                return JSONResponse(status_code=401, content={"detail": "Bootstrap required"})
            if outcome == "unauthenticated":
                await session.commit()
                return JSONResponse(status_code=401, content={"detail": "Not authenticated"})
            await session.commit()
        except Exception:
            await session.rollback()
            raise

    if user is not None:
        request.state.current_user = user
        denied = _rbac_denied_reason(request.method.upper(), path, getattr(user, "role", "admin"))
        if denied is not None:
            return JSONResponse(status_code=403, content={"detail": denied})

    # Hand off to route handler with session completely closed and freed back to the pool
    return await call_next(request)


def _is_public(path: str) -> bool:
    if path in PUBLIC_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)
