"""
Gleitzeit API server

FastAPI REST API that submits work to Redis streams for worker processing.
Every endpoint except /health requires the API token (see core/api_token.py).
"""

import logging
import os
import yaml
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any

from fastapi import FastAPI, Depends, Request
import redis.asyncio as aioredis

from ..core.sharding import default_sharding
from ..core.instance import initialize_instance
from ..core.api_token import ensure_token
from .token_auth import require_token, set_api_token
from .. import __version__

logger = logging.getLogger(__name__)

# Module-level variables injected by APIWorker
# These MUST be set by APIWorker.on_initialize() before uvicorn starts
_worker_redis = None
_worker_config = None
_redis_url = None

def set_worker_dependencies(redis_instance, config: Dict[str, Any], redis_url: str):
    """Called by APIWorker to inject Redis connection, config, and redis_url"""
    global _worker_redis, _worker_config, _redis_url
    _worker_redis = redis_instance
    _worker_config = config
    _redis_url = redis_url
    logger.info(f"Worker dependencies injected: Redis={type(redis_instance)}, redis_url={redis_url}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle"""
    logger.info("Starting Gleitzeit API server")

    # Redis, config, and redis_url MUST be injected by APIWorker before server starts
    global _worker_redis, _worker_config, _redis_url
    if _worker_redis is None or _worker_config is None or _redis_url is None:
        error_msg = (
            "Worker dependencies not injected. "
            "The API must be run via APIWorker, not directly. "
            "Use 'gleitzeit serve' to start the API."
        )
        logger.error(error_msg)
        raise RuntimeError(error_msg)

    # The token every request must carry (env, gleitzeit.yaml or the token file).
    # Note: with a lifespan, FastAPI never runs @app.on_event("startup") handlers.
    token, source = ensure_token(_worker_config)
    set_api_token(token)
    logger.info(f"API token from {source}")

    # Use the injected Redis connection
    app.state.redis = _worker_redis
    logger.info(f"Using Redis connection from worker: {type(app.state.redis)}")

    # Initialize instance from environment variables if set
    instance_name = os.environ.get('GLEITZEIT_INSTANCE_NAME')
    instance_role = os.environ.get('GLEITZEIT_INSTANCE_ROLE', 'standalone')
    if instance_name:
        initialize_instance(instance_name, instance_role)
        logger.info(f"Initialized instance: {instance_name} with role {instance_role}")

    # Store sharding config
    app.state.sharding = default_sharding

    # Initialize EventBroadcaster for WebSocket support
    from .services.event_broadcaster import EventBroadcaster, set_broadcaster
    broadcaster = EventBroadcaster(_redis_url)
    await broadcaster.start()
    set_broadcaster(broadcaster)
    app.state.broadcaster = broadcaster
    logger.info("Event broadcaster initialized for WebSocket support")

    # Register Docker service if in Docker environment and service registry is enabled
    service_type = os.environ.get('SERVICE_TYPE')
    if service_type:
        # Check if service registry is enabled in config
        registry_config = _worker_config.get('service_registry', {})
        if registry_config.get('enabled', True):  # Default to enabled for backward compatibility
            try:
                from ..core.config_manager import ConfigurationManager
                config_manager = ConfigurationManager(os.environ.get('GLEITZEIT_CONFIG', 'gleitzeit.yaml'), {})
                service_redis_url = config_manager.get_redis_url()

                from ..core.docker_service_registry import register_service
                await register_service(service_type, service_redis_url)
                logger.info(f"Registered {service_type} service in Redis registry")
            except Exception as e:
                logger.warning(f"Failed to register Docker service: {e}")
        else:
            logger.info("Service registry disabled in configuration")

    logger.info("API server initialized successfully")

    yield

    # Cleanup
    logger.info("Shutting down Gleitzeit API server")

    # Unregister Docker service if in Docker environment
    # This is legacy code for Docker-based deployments
    service_type = os.environ.get('SERVICE_TYPE')
    if service_type:
        # TODO: This Docker service registry code should be removed or updated
        # to use the worker's Redis connection directly
        pass

    # Stop event broadcaster
    if hasattr(app.state, 'broadcaster'):
        await app.state.broadcaster.stop()
        logger.info("Event broadcaster stopped")

    await app.state.redis.close()


# Create FastAPI application
app = FastAPI(
    title="Gleitzeit API",
    version=__version__,
    description="Workflow orchestration API. Every endpoint except /health needs the API "
                "token: `X-API-Key: <token>` (print it with `gleitzeit token`).",
    lifespan=lifespan,
    docs_url=None, redoc_url=None,             # below - with the Gleitzeit icon in the tab
)

_STATIC = Path(__file__).resolve().parent.parent / "ui" / "static"
_ICONS = {"/favicon.ico": ("favicon.ico", "image/x-icon"), "/favicon.svg": ("gleitzeit.svg", "image/svg+xml"),
          "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png")}


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/favicon.svg", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
async def favicon(request: Request):
    """The Gleitzeit icon (the tab of the API's docs pages) - ICO and PNG for
    Safari, which takes no SVG icon."""
    from fastapi.responses import Response
    name, media = _ICONS[request.url.path]
    return Response((_STATIC / name).read_bytes(), media_type=media,
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/docs", include_in_schema=False)
async def swagger_docs():
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(openapi_url=app.openapi_url, title=f"{app.title} - docs",
                               swagger_favicon_url="/favicon.ico")


@app.get("/redoc", include_in_schema=False)
async def redoc_docs():
    from fastapi.openapi.docs import get_redoc_html
    return get_redoc_html(openapi_url=app.openapi_url, title=f"{app.title} - ReDoc",
                          redoc_favicon_url="/favicon.ico")

# Import and include routers
from .routes import workflows, tasks, system, health, websocket, metrics, workers, files
from .discovery import router as discovery_router

# Everything needs the token, except the health probes (/health, /health/ready,
# /health/live - the detailed ones check it themselves) and the WebSocket, which
# checks it before accepting the connection
_auth = [Depends(require_token)]
app.include_router(workflows.router, prefix="/workflows", tags=["workflows"], dependencies=_auth)
app.include_router(tasks.router, prefix="/tasks", tags=["tasks"], dependencies=_auth)
app.include_router(system.router, prefix="/system", tags=["system"], dependencies=_auth)
app.include_router(health.router, prefix="/health", tags=["health"])
app.include_router(websocket.router, tags=["websocket"])
app.include_router(discovery_router, tags=["discovery"], dependencies=_auth)
app.include_router(metrics.router, tags=["metrics"], dependencies=_auth)
app.include_router(workers.router, prefix="/workers", tags=["workers"], dependencies=_auth)
app.include_router(files.router, tags=["files"], dependencies=_auth)


@app.get("/")
async def root():
    """Root endpoint"""
    return {"name": "Gleitzeit API", "version": __version__, "status": "operational", "docs": "/docs"}