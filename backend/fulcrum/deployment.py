from os import environ

from sqlalchemy import text
from sqlalchemy.engine import Engine
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def verify_runtime_database(engine: Engine, schema_revision: int) -> None:
    with engine.connect() as connection:
        allowed = connection.scalar(text("""
            SELECT NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb
                        OR has_schema_privilege(current_user, 'public', 'CREATE'))
            FROM pg_roles WHERE rolname = current_user
        """))
        owns_tables = connection.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_tables
                WHERE schemaname = 'public' AND tableowner = current_user
            )
        """))
        if not allowed or owns_tables:
            raise RuntimeError("Fulcrum needs a restricted PostgreSQL runtime role.")
        revision = connection.scalar(text("SELECT max(version) FROM fulcrum_schema_revisions"))
        if revision != schema_revision:
            raise RuntimeError("Run the Fulcrum database bootstrap before serving traffic.")


class DeploymentHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not getattr(scope["app"].state, "deployment_hardened", False):
            await self.app(scope, receive, send)
            return

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.extend([
                    (b"strict-transport-security", b"max-age=31536000"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; "
                     b"style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"),
                ])
            await send(message)

        if scope["path"].rstrip("/") in {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}:
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, secured)
            return
        max_body_bytes = 2 * 1024 * 1024
        length = Headers(scope=scope).get("content-length", "")
        if length.isdecimal() and (len(length) > 7 or int(length) > max_body_bytes):
            await JSONResponse({"detail": "Request body exceeds 2 MiB."}, status_code=413)(scope, receive, secured)
            return
        received = 0

        async def bounded_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_body_bytes:
                    raise HTTPException(413, "Request body exceeds 2 MiB.")
            return message

        await self.app(scope, bounded_receive, secured)


def main() -> None:
    import uvicorn

    uvicorn.run(
        "fulcrum.main:app", host="0.0.0.0", port=int(environ.get("PORT", "8000")),
        workers=1, proxy_headers=False, access_log=False,
    )


if __name__ == "__main__":
    main()
