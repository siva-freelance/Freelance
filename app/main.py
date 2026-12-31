"""FastAPI application entry point with lifespan DB initialization, CORS, and correlation logging."""

from contextlib import asynccontextmanager
import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from app.config.settings import Settings, get_settings
from app.controllers.api_controller import router as api_router
from app.controllers.web_controller import router as web_router
from app.models.database import MongoManager, scrub_mongo_error
from app.search_worker import execute_unified_search
from app.services.correlation import log_event, reset_request_id, set_request_id
from app.services.scheduler_service import BackgroundSearchScheduler

logger = logging.getLogger("freelance_mvc")


def configure_logging() -> None:
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def create_app(
    settings: Settings | None = None,
    mongo_manager: MongoManager | None = None,
) -> FastAPI:
    """Application factory supporting dependency overrides for clean isolated tests."""
    configure_logging()
    cfg = settings or get_settings()
    mongo = mongo_manager or MongoManager(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = cfg
        app.state.mongo = mongo
        scheduler = BackgroundSearchScheduler(
            lambda full_rotation=False: execute_unified_search(cfg, full_rotation=full_rotation),
            interval_seconds=float(cfg.search_interval_minutes * 60),
            startup_delay_seconds=float(cfg.search_startup_delay_seconds),
        )
        app.state.scheduler = scheduler
        try:
            mongo.ensure_indexes()
        except (PyMongoError, ValueError) as exc:
            # Degrade gracefully on boot if Atlas is temporarily unreachable; /health reports status
            log_event(
                logger,
                "mongo_startup_warning",
                level=logging.WARNING,
                error=type(exc).__name__,
                reason=scrub_mongo_error(exc),
            )
        if cfg.enable_background_search:
            scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()
            mongo.close()

    app = FastAPI(title=cfg.app_name, version=cfg.app_version, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Request-ID", "X-Outreach-Key"],
    )

    @app.middleware("http")
    async def request_correlation_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = set_request_id(request_id)
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            log_event(
                logger,
                "http_request",
                method=request.method,
                path=request.url.path,
                status_code=status_code,
                duration_ms=duration_ms,
            )
            reset_request_id(token)

    @app.exception_handler(PyMongoError)
    async def mongo_exception_handler(_request: Request, exc: PyMongoError):
        log_event(
            logger,
            "mongo_error",
            level=logging.ERROR,
            error=type(exc).__name__,
            reason=scrub_mongo_error(exc),
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "MongoDB is currently unavailable.", "error": type(exc).__name__},
        )

    app.include_router(api_router)
    app.include_router(web_router)
    return app


app = create_app()
