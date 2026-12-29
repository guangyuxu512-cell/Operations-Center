import logging
import os
from contextlib import asynccontextmanager
from contextlib import suppress
import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import Settings, settings_from_environment
from app.database import Database
from app.security.api import router as token_router
from app.selection.api import router as selection_router
from app.selection.capture_images import CaptureImageStorage, router as capture_image_router
from app.selection.capture_image_cache import CaptureImageCache
from app.selection.capture_image_queue import run_forever as process_capture_images_forever
from app.selection.worker_delivery import router as worker_delivery_router
from app.selection.orchestrator import run_forever
from app.selection.collector_sync import run_forever as sync_collection_forever
from app.selection.service import DomainError
from app.sourcing.api import router as sourcing_router
from app.sourcing.api import lookup_router as sourcing_lookup_router
from app.sourcing.image_link_sync import run_forever as sync_library_images
from app.sourcing.jobs import router as sourcing_jobs_router
from app.sourcing.jiancent import router as jiancent_router
from app.sourcing.jiancent_route import router as jiancent_pilot_router
from app.sourcing.ledger import run_forever as monitor_ledger
from app.sourcing.ledger_view import router as ledger_router
from app.ledger_api import router as ledger_events
from app.sourcing.presence import router as sourcing_presence_router
from app.sourcing.releases import router as sourcing_releases_router
from app.store_products.api import router as store_products_router
from app.store_products.worker_delivery import router as store_products_delivery_router
from app.store_products.orchestrator import run_forever as store_product_dispatcher
from app.rpa_queue import models as rpa_queue_models  # Register direct execution tables.
from app.marketing import models as marketing_models  # Register marketing receipts.
from app.marketing.api import router as marketing_router
from app.warehouse import models as warehouse_models  # Register warehouse receipts.
from app.warehouse.api import router as warehouse_router
from app.rpa_queue.api import router as direct_worker_router
from app.rpa_queue.reconcile import run_forever as reconcile_direct_workers
from app.selection.schedules import run_forever as run_selection_schedules
from app.reporting.api import router as reporting_router
from app.reporting.inspection import router as inspection_router
from app.reporting.dispatcher import run_forever as report_forever


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or settings_from_environment()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        app.state.settings = settings
        app.state.database = Database(settings)
        if getattr(app.state, 'log_agent', None) is not None:
            from app.sourcing import ledger_logs
            ledger_logs.install(app.state.database.sessions, app.state.log_agent)
        app.state.ledger_checked_at = None
        if settings.local_schema:
            app.state.database.initialize_local_schema()
        dispatcher = None
        collection_sync = None
        store_sync = None
        local_schedule = None
        direct_reconcile = None
        reporting = None
        image_queue = None
        image_links = None
        if bool(settings.capture_image_dir) != bool(settings.capture_image_base):
            raise RuntimeError('采集图片存储与公开地址需要同时配置')
        app.state.capture_image_storage = (
            CaptureImageStorage(settings.capture_image_dir, settings.capture_image_base, local_schema=settings.local_schema,
                                min_free_bytes=settings.capture_image_min_free_bytes)
            if settings.capture_image_dir and settings.capture_image_base else None)
        app.state.capture_image_cache = CaptureImageCache()
        if settings.capture_image_processing_enabled and app.state.capture_image_storage is None:
            raise RuntimeError('采集图片处理需要配置可用的持久存储')
        if settings.selection_enabled:
            if not settings.center_origin or not settings.center_token or not settings.public_origin:
                raise RuntimeError('Worker 选品连接未配置')
            if not 1 <= settings.shop_interval_seconds <= 3600:
                raise RuntimeError('店铺请求间隔配置无效')
        # The temporary cutover replica serves the same routes without owning scheduled work.
        if os.getenv('OPS_HTTP_ONLY') == '1':
            try:
                yield
            finally:
                app.state.database.engine.dispose()
            return
        if settings.selection_enabled:
            dispatcher = asyncio.create_task(run_forever(app), name='operations-selection-dispatcher')
            if settings.local_schedule_enabled:
                local_schedule = asyncio.create_task(run_selection_schedules(app), name='operations-selection-scheduler')
        if settings.center_origin and settings.center_token and settings.public_origin:
            store_sync = asyncio.create_task(store_product_dispatcher(app), name='operations-store-product-dispatcher')
            if settings.direct_rpa_enabled:
                direct_reconcile = asyncio.create_task(reconcile_direct_workers(app), name='operations-direct-reconcile')
        if settings.collector_enabled and (settings.collector_submit_token or settings.collector_dispatch_token):
            collection_sync = asyncio.create_task(sync_collection_forever(app), name='operations-collection-sync')
        if settings.reporting_enabled:
            reporting = asyncio.create_task(report_forever(app), name='operations-reporting')
        if settings.capture_image_processing_enabled:
            image_queue = asyncio.create_task(process_capture_images_forever(app.state.database, app.state.capture_image_storage),
                                              name='operations-capture-images')
        if settings.capture_image_base and settings.product_library_origin and settings.product_library_token_file:
            image_links = asyncio.create_task(sync_library_images(app.state.database, settings),
                                              name='operations-library-image-links')
        monitor = asyncio.create_task(monitor_ledger(app), name='operations-task-ledger') if settings.sourcing_ledger_groups or settings.shared_ledger else None
        try:
            yield
        finally:
            if monitor is not None:
                monitor.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor
            if image_links is not None:
                image_links.cancel()
                with suppress(asyncio.CancelledError):
                    await image_links
            if dispatcher is not None:
                dispatcher.cancel()
                with suppress(asyncio.CancelledError):
                    await dispatcher
            if local_schedule is not None:
                local_schedule.cancel()
                with suppress(asyncio.CancelledError):
                    await local_schedule
            if collection_sync is not None:
                collection_sync.cancel()
                with suppress(asyncio.CancelledError):
                    await collection_sync
            if store_sync is not None:
                store_sync.cancel()
                with suppress(asyncio.CancelledError):
                    await store_sync
            if direct_reconcile is not None:
                direct_reconcile.cancel()
                with suppress(asyncio.CancelledError):
                    await direct_reconcile
            if reporting is not None:
                reporting.cancel()
                with suppress(asyncio.CancelledError):
                    await reporting
            if image_queue is not None:
                image_queue.cancel()
                with suppress(asyncio.CancelledError):
                    await image_queue
            app.state.database.engine.dispose()

    app = FastAPI(title="运营中心", lifespan=lifespan)
    app.include_router(token_router)
    if os.getenv("SIYU_LOG_ENABLED") == "1":
        try:
            from app.siyu_log_agent import install
            install(app, "operations-center")
        except Exception:
            logging.getLogger(__name__).error("Shared server log module unavailable")

    app.include_router(selection_router)
    app.include_router(capture_image_router)
    app.include_router(sourcing_router)
    app.include_router(sourcing_lookup_router)
    if settings.legacy_candidate_pricing:
        from app.sourcing.api import legacy_router
        app.include_router(legacy_router)
    app.include_router(sourcing_jobs_router)
    app.include_router(jiancent_pilot_router)
    app.include_router(jiancent_router)
    app.include_router(sourcing_presence_router)
    app.include_router(ledger_router)
    app.include_router(ledger_events)
    app.include_router(sourcing_releases_router)
    app.include_router(worker_delivery_router)
    app.include_router(store_products_router)
    app.include_router(store_products_delivery_router)
    app.include_router(marketing_router)
    app.include_router(warehouse_router)
    app.include_router(direct_worker_router)
    app.include_router(reporting_router)
    app.include_router(inspection_router)

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError):
        return JSONResponse(status_code=error.status, content={"detail": error.message})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()
