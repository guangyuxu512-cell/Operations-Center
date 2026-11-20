from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import Settings, settings_from_environment
from app.database import Database
from app.security.api import router as token_router
from app.selection.api import router as selection_router
from app.selection.service import DomainError


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or settings_from_environment()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        app.state.settings = settings
        app.state.database = Database(settings)
        if settings.local_schema:
            app.state.database.initialize_local_schema()
        try:
            yield
        finally:
            app.state.database.engine.dispose()

    app = FastAPI(title="运营中心", lifespan=lifespan)
    app.include_router(token_router)
    app.include_router(selection_router)

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError):
        return JSONResponse(status_code=error.status, content={"detail": error.message})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()
