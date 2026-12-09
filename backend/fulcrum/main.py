from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.config import Settings
from fulcrum.storage.database import check_connection, make_engine


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings = settings if settings is not None else Settings()
        engine = make_engine(active_settings.database_url)
        app.state.database_engine = engine
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Fulcrum", lifespan=lifespan)

    @app.get(
        "/health",
        responses={503: {"description": "Database unavailable"}},
    )
    def health(request: Request):
        try:
            check_connection(request.app.state.database_engine)
        except SQLAlchemyError:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "database": "unavailable"},
            )
        return {"status": "ok", "database": "ok"}

    return app


app = create_app()
