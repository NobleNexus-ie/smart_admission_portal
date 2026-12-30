from uuid import UUID

from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.database import AsyncSessionLocal
from app.models.parent import Parent
from app.models.parent_profile import ParentProfile
from app.utils.tokens import safe_decode_token

EXEMPT_PREFIXES = (
    "/api/v1/auth",
    "/api/v1/parents/profile",
    "/api/v1/parents/onboarding",
    "/api/v1/parents/notifications",
    "/api/v1/notification-preferences",
    "/api/v1/children",
    "/api/v1/files",
    "/api/v1/health",
    "/health",
    "/docs",
    "/openapi.json",
    "/api/v1/staff",
    "/api/v1/schools/resolve-embed",
)


class ProfileGateMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        if any(path.startswith(p) for p in EXEMPT_PREFIXES):
            return await call_next(request)

        if request.method == "OPTIONS":
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return await call_next(request)

        token = auth_header[7:]
        payload = safe_decode_token(token)
        if not payload or payload.get("type") != "access":
            return await call_next(request)

        if payload.get("role") != "parent":
            return await call_next(request)

        try:
            parent_id = UUID(payload["sub"])
        except (KeyError, ValueError, TypeError):
            return JSONResponse(
                status_code=401,
                content={
                    "status": 401,
                    "error": "Invalid or expired token",
                },
            )

        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(Parent.id, ParentProfile.profile_complete)
                    .outerjoin(ParentProfile, ParentProfile.parent_id == Parent.id)
                    .where(Parent.id == parent_id)
                )
            ).first()

        if row is None:
            return JSONResponse(
                status_code=401,
                content={
                    "status": 401,
                    "error": "Account no longer exists",
                },
            )

        if not row.profile_complete:
            return JSONResponse(
                status_code=403,
                content={
                    "status": 403,
                    "error": "Please complete your profile before continuing.",
                },
            )

        return await call_next(request)
