from contextlib import asynccontextmanager
from contextlib import suppress
import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import Settings, settings_from_environment
from app.database import Database
from app.security.api import router as token_router
from app.selection.api import router as selection_router
from app.selection.worker_delivery import router as worker_delivery_router
from app.selection.orchestrator import run_forever
from app.selection.collector_sync import run_forever as sync_collection_forever
from app.selection.service import DomainError
from app.sourcing.api import router as sourcing_router
from app.sourcing.api import lookup_router as sourcing_lookup_router
from app.sourcing.jobs import router as sourcing_jobs_router
from app.sourcing.presence import router as sourcing_presence_router
from app.sourcing.releases import router as sourcing_releases_router
from app.store_products.api import router as store_products_router
from app.store_products.worker_delivery import router as store_products_delivery_router
from app.store_products.orchestrator import run_forever as store_product_dispatcher


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or settings_from_environment()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        app.state.settings = settings
        app.state.database = Database(settings)
        if settings.local_schema:
            app.state.database.initialize_local_schema()
        dispatcher = None
        collection_sync = None
        store_sync = None
        if settings.selection_enabled:
            if not settings.center_origin or not settings.center_token or not settings.public_origin:
                raise RuntimeError('Worker 选品连接未配置')
            if not 1 <= settings.shop_interval_seconds <= 3600:
                raise RuntimeError('店铺请求间隔配置无效')
            dispatcher = asyncio.create_task(run_forever(app), name='operations-selection-dispatcher')
        if settings.center_origin and settings.center_token and settings.public_origin:
            store_sync = asyncio.create_task(store_product_dispatcher(app), name='operations-store-product-dispatcher')
        if settings.collector_enabled and (settings.collector_submit_token or settings.collector_dispatch_token):
            collection_sync = asyncio.create_task(sync_collection_forever(app), name='operations-collection-sync')
        try:
            yield
        finally:
            if dispatcher is not None:
                dispatcher.cancel()
                with suppress(asyncio.CancelledError):
                    await dispatcher
            if collection_sync is not None:
                collection_sync.cancel()
                with suppress(asyncio.CancelledError):
                    await collection_sync
            if store_sync is not None:
                store_sync.cancel()
                with suppress(asyncio.CancelledError):
                    await store_sync
            app.state.database.engine.dispose()

    app = FastAPI(title="运营中心", lifespan=lifespan)
    app.include_router(token_router)
    app.include_router(selection_router)
    app.include_router(sourcing_router)
    app.include_router(sourcing_lookup_router)
    app.include_router(sourcing_jobs_router)
    app.include_router(sourcing_presence_router)
    app.include_router(sourcing_releases_router)
    app.include_router(worker_delivery_router)
    app.include_router(store_products_router)
    app.include_router(store_products_delivery_router)

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError):
        return JSONResponse(status_code=error.status, content={"detail": error.message})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()
