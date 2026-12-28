"""FastAPI application entry point with lifespan DB initialization and structured request logging."""

from contextlib import asynccontextmanager
import json
import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from app.config.settings import Settings, get_settings
from app.controllers.api_controller import router as api_router
from app.controllers.web_controller import router as web_router
from app.models.database import MongoManager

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
        try:
            mongo.ensure_indexes()
        except (PyMongoError, ValueError) as exc:
            # Degrade gracefully on boot if Atlas is temporarily unreachable; /health reports status
            logger.warning(json.dumps({"event": "mongo_startup_warning", "error": type(exc).__name__}))
        yield
        mongo.close()

    app = FastAPI(title=cfg.app_name, version=cfg.app_version, lifespan=lifespan)

    @app.middleware("http")
    async def request_correlation_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            json.dumps({
                "event": "http_request",
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            })
        )
        return response

    @app.exception_handler(PyMongoError)
    async def mongo_exception_handler(_request: Request, exc: PyMongoError):
        logger.error(json.dumps({"event": "mongo_error", "error": type(exc).__name__}))
        return JSONResponse(
            status_code=503,
            content={"detail": "MongoDB is currently unavailable.", "error": type(exc).__name__},
        )

    app.include_router(web_router)
    app.include_router(api_router)
    return app


app = create_app()
