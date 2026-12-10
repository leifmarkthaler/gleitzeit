"""
Gleitzeit UI2 - Clean UI with WebSocket support
"""
import os
import uuid
import asyncio
import json
import logging
from pathlib import Path
from typing import List, Optional, Set

import hashlib
import hmac
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ...core.api_token import ensure_token
from ...core.worker_commands import NOT_STOPPABLE
from ...core.worker_registry import worker_type_of

logger = logging.getLogger(__name__)

# WebSocket connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: Set[WebSocket] = set()

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.add(websocket)
        logger.info(f"WebSocket connected. Total connections: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        self.active_connections.discard(websocket)
        logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")

    async def broadcast(self, message: dict):
        """Broadcast message to all connected clients"""
        if not self.active_connections:
            return

        disconnected = set()
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.error(f"Error sending to WebSocket: {e}")
                disconnected.add(connection)

        # Clean up disconnected clients
        for conn in disconnected:
            self.disconnect(conn)

manager = ConnectionManager()

# Load configuration from gleitzeit.yaml
from gleitzeit.core.config_manager import load_config
import socket
from ... import __version__

config = load_config()
api_host_config = config.get('serve', {}).get('api', {}).get('host', '0.0.0.0')
api_port = config.get('serve', {}).get('api', {}).get('port', 8000)

# Convert 0.0.0.0 or localhost to actual accessible IP for browser connections
def get_accessible_ip(host: str) -> str:
    """Convert 0.0.0.0 or localhost to actual accessible IP address"""
    if host in ('0.0.0.0', '127.0.0.1', 'localhost'):
        # Get the actual IP address of this machine
        try:
            # Create a socket to determine the actual IP
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(('8.8.8.8', 80))  # Connect to public DNS to get interface IP
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return 'localhost'  # Fallback to localhost if detection fails
    return host

api_host = get_accessible_ip(api_host_config)

# Configuration - Use gleitzeit.yaml settings, environment variable can override
API_BASE_URL = os.getenv("GLEITZEIT_API_URL", f"http://{api_host}:{api_port}")
# The API token: the UI server sends it to the API; browsers log in with it once
API_TOKEN, _token_source = ensure_token(config)
logger.info(f"UI uses the API token from {_token_source}")

# Browsers get a cookie derived from the token (never the token itself); a new
# token invalidates every UI session
SESSION_COOKIE = "gleitzeit_session"
SESSION_VALUE = hmac.new(API_TOKEN.encode(), b"gleitzeit-ui-session", hashlib.sha256).hexdigest()
PUBLIC_PATHS = ("/login", "/static/", "/favicon.ico", "/apple-touch-icon")

app = FastAPI(title="Gleitzeit UI")

# Setup static files and templates
ui_dir = Path(__file__).parent.parent
app.mount("/static", StaticFiles(directory=str(ui_dir / "static")), name="static")
templates = Jinja2Templates(directory=str(ui_dir / "templates"))
# The one list of final statuses (core/statuses.py) - templates used their own copies
from ...core.statuses import WORKFLOW_FINAL_ORDERED, WORKFLOW_ACTIVE, WORKFLOW_SUCCEEDED, TASK_FINAL  # noqa: E402
templates.env.globals["WORKFLOW_FINAL"] = list(WORKFLOW_FINAL_ORDERED)
templates.env.globals["WORKFLOW_ACTIVE"] = list(WORKFLOW_ACTIVE)
templates.env.globals["WORKFLOW_SUCCEEDED"] = [s for s in WORKFLOW_FINAL_ORDERED if s in WORKFLOW_SUCCEEDED]
templates.env.globals["TASK_FINAL"] = sorted(TASK_FINAL)


def asset(path: str) -> str:
    """A static file's URL with its content's hash: a changed file gets a new URL,
    so no browser keeps an old one (the version used to be written by hand -
    `app.js?v=17` - and forgetting it left a new page with an old script:
    "Can't find variable: checksMark")."""
    import hashlib
    file = ui_dir / "static" / path
    try:
        stat = file.stat()
        cached = _ASSET_HASHES.get(path)
        if cached is None or cached[0] != stat.st_mtime_ns:
            cached = (stat.st_mtime_ns, hashlib.sha256(file.read_bytes()).hexdigest()[:12])
            _ASSET_HASHES[path] = cached
        return f"/static/{path}?v={cached[1]}"
    except OSError:
        return f"/static/{path}"


_ASSET_HASHES: dict = {}
templates.env.globals["asset"] = asset

# Disable all caching
templates.env.auto_reload = True
templates.env.cache = None

# HTTP client for API calls with authentication
client = httpx.AsyncClient(
    base_url=API_BASE_URL,
    timeout=30.0,
    headers={"X-API-Key": API_TOKEN}
)


def _logged_in(cookies) -> bool:
    return hmac.compare_digest(cookies.get(SESSION_COOKIE, ""), SESSION_VALUE)


def _same_origin(headers) -> bool:
    """For state-changing requests and WebSockets: the browser says it comes from
    this UI (Origin, else Referer, host matches Host). Blocks cross-site requests."""
    host = headers.get("host", "")
    source = headers.get("origin") or headers.get("referer")
    if not source or not host:
        return False
    return urlparse(source).netloc == host


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Every page and /api/* call needs the session cookie; unsafe methods must
    come from the UI's own pages (CSRF)."""
    path = request.url.path
    if not path.startswith(PUBLIC_PATHS):
        if not _logged_in(request.cookies):
            if request.method == "GET" and not path.startswith("/api/"):
                return RedirectResponse(url=f"/login?next={quote(path)}", status_code=303)
            return JSONResponse(status_code=401, content={"detail": "Not logged in"})
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request.headers):
        return JSONResponse(status_code=403, content={"detail": "Cross-site request refused"})
    return await call_next(request)


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def favicon(request: Request):
    """Browsers ask for these whatever the page says - Safari takes no SVG
    icon, it asks for /favicon.ico and /apple-touch-icon.png (they redirected
    to the login page)."""
    from fastapi.responses import FileResponse
    name = "favicon.ico" if request.url.path.endswith(".ico") else "apple-touch-icon.png"
    return FileResponse(ui_dir / "static" / name, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/", error: str = ""):
    return templates.TemplateResponse(request, "login.html", {"request": request, "next": next, "error": error})


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    next_path = str(form.get("next") or "/")
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"   # only local redirects
    if not hmac.compare_digest(str(form.get("token", "")).strip().encode(), API_TOKEN.encode()):
        return RedirectResponse(url=f"/login?next={quote(next_path)}&error=1", status_code=303)
    response = RedirectResponse(url=next_path, status_code=303)
    response.set_cookie(SESSION_COOKIE, SESSION_VALUE, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", max_age=30 * 24 * 3600)
    return response


@app.post("/logout")
async def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


def _websocket_allowed(websocket: WebSocket) -> bool:
    return _logged_in(websocket.cookies) and _same_origin(websocket.headers)


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    """Disable caching for all HTML and API responses"""
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")

    # Add no-cache headers to HTML and API JSON responses
    if "text/html" in content_type or (request.url.path.startswith("/api/") and "application/json" in content_type):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


async def get_base_context(request: Request) -> dict:
    """Get base template context"""
    session_id = request.cookies.get("session_id")
    if not session_id:
        session_id = str(uuid.uuid4())

    return {
        "request": request,
        "session_id": session_id,
        "version": __version__,
        "api_host": api_host,
        "api_port": api_port
    }


@app.get("/")
async def index(request: Request):
    """Home page - the results of the newest runs (also where a login lands)"""
    return RedirectResponse(url="/results", status_code=302)


@app.get("/workflows", response_class=HTMLResponse)
async def workflows_list(request: Request):
    """The workflow list: search, status chips; a run opens in place (+ / -) into
    the run page, embedded"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "workflows/list.html", context)


@app.get("/workflows/{workflow_id}", response_class=HTMLResponse)
async def workflow_detail(request: Request, workflow_id: str, embed: bool = False):
    """A run's page - everything is loaded from the run's report.
    `embed=1`: without navigation and footer, for opening a run in the list."""
    context = await get_base_context(request)
    context["workflow_id"] = workflow_id
    context["embed"] = embed
    return templates.TemplateResponse(request, "workflows/detail.html", context)


@app.get("/runs")
@app.get("/runs/{workflow_id}")
async def runs_redirect(workflow_id: Optional[str] = None):
    """The pages' address while old and new were compared (0.3.3) - links keep working"""
    return RedirectResponse(url=f"/workflows/{workflow_id}" if workflow_id else "/workflows", status_code=301)


@app.get("/results", response_class=HTMLResponse)
async def results_list(request: Request):
    """The results of the newest runs: a preview per run, a row opens the result in place"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "results/list.html", context)


@app.get("/agents", response_class=HTMLResponse)
async def agents_list(request: Request):
    """The agent calls of the newest runs (model tasks, agent programs - the
    rules in gleitzeit.yaml agents:); a row opens the agent in place"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "agents/list.html", context)


@app.get("/files", response_class=HTMLResponse)
async def files_page(request: Request):
    """The files of the newest runs (core/files.py); a row shows the file in place"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "files/list.html", context)


@app.get("/api/files")
async def api_files(limit: int = 100, exclude_label: Optional[List[str]] = Query(None)):
    """The files of the newest runs, newest first"""
    params = {"limit": limit, **({"exclude_label": exclude_label} if exclude_label else {})}
    try:
        response = await client.get("/files", params=params)
        return JSONResponse(response.json(), status_code=response.status_code)
    except Exception as e:
        return JSONResponse({"detail": f"API not reachable: {e}"}, status_code=502)


@app.get("/tasks", response_class=HTMLResponse)
async def tasks_list(request: Request):
    """Tasks list page"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "tasks/list.html", context)


@app.get("/logs", response_class=HTMLResponse)
async def logs_list(request: Request, embed: bool = False):
    """The log - a tab of the System page, which embeds it (embed=1); /logs
    alone leads there"""
    if not embed:
        return RedirectResponse(url="/system#logs", status_code=302)
    context = await get_base_context(request)
    context["embed"] = True
    return templates.TemplateResponse(request, "logs/list.html", context)


@app.get("/system", response_class=HTMLResponse)
async def system_page(request: Request):
    """The System page: Overview, Workers, Storage (Redis and the archive)"""
    context = await get_base_context(request)
    return templates.TemplateResponse(request, "system/index.html", context)


@app.get("/api/system/overview")
async def api_system_overview():
    """Reachable: Redis, the archive, Ollama (and its models)"""
    return await _forward_get("/system/overview")


@app.get("/api/system/storage")
async def api_system_storage():
    """Redis and the archive: sizes, counts, retention, backup"""
    return await _forward_get("/system/storage")


@app.get("/api/system/redis")
async def api_system_redis():
    """Redis's health: now, the active conditions, the monitor's history"""
    return await _forward_get("/system/redis")


@app.get("/api/system/workers-view")
async def api_system_workers_view():
    """The registered workers with their process - running here or gone, CPU,
    memory. A worker on another machine: its process is not looked at."""
    import asyncio as _asyncio
    import socket
    import psutil
    try:
        data = (await client.get("/workers/")).json()
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})
    here = socket.gethostname().split(".")[0]
    workers, procs = [], {}
    for w in data.get("workers", []):
        try:
            shards = json.loads(w.get("shards") or "[]")
        except (TypeError, ValueError):
            shards = []
        host = (w.get("worker_id") or "").rpartition("@")[2] or (w.get("host") or "")
        local = host.split(".")[0] == here or (w.get("host") in ("127.0.0.1", "localhost"))
        pid = int(w.get("pid") or 0) if str(w.get("pid") or "").isdigit() else 0
        entry = {"worker_id": w.get("worker_id"), "worker_type": w.get("worker_type"), "host": host or w.get("host"),
                 "pid": pid or None, "shards": shards, "started_at": w.get("started_at"), "local": local,
                 "running": None, "cpu_percent": None, "memory": None}
        if local and pid:
            try:
                p = psutil.Process(pid)
                entry["running"] = p.is_running() and p.status() != psutil.STATUS_ZOMBIE
                p.cpu_percent(None)                      # the first call starts the measurement
                procs[pid] = (p, entry)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                entry["running"] = False
        workers.append(entry)
    await _asyncio.sleep(0.3)
    for pid, (p, entry) in procs.items():
        try:
            entry["cpu_percent"] = round(p.cpu_percent(None), 1)
            entry["memory"] = p.memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            entry["running"] = False
    workers.sort(key=lambda w: (w["running"] is False, w["worker_type"] or "", w["worker_id"] or ""))
    return {"workers": workers, "host": socket.gethostname()}


@app.get("/metrics")
async def metrics_redirect(request: Request):
    """The old System pages - now /system"""
    return RedirectResponse(url="/system", status_code=302)


@app.get("/processes")
async def processes_redirect(request: Request):
    """The old System pages - now /system"""
    return RedirectResponse(url="/system", status_code=302)


@app.get("/handlers")
async def handlers_redirect(request: Request):
    """The old System page - now /system"""
    return RedirectResponse(url="/system", status_code=302)


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
async def task_detail(request: Request, task_id: str, embed: bool = False):
    """A task's page - loaded from the task's API (state, input and attempts,
    definition, events, logs). `embed=1`: without navigation and footer, for
    opening a task in place (the run page's Tasks tab)."""
    context = await get_base_context(request)
    context["task_id"] = task_id
    context["embed"] = embed
    return templates.TemplateResponse(request, "tasks/detail.html", context)


@app.get("/api/tasks/list")
async def api_tasks_list(limit: int = 100, status: Optional[str] = None,
                         exclude_label: Optional[List[str]] = Query(None), agents: bool = False):
    """Tasks with details, newest runs first; `exclude_label`: leave out runs
    with that label (the task list hides the test suite's runs)"""
    params = {"limit": limit, **({"status": status} if status else {}),
              **({"exclude_label": exclude_label} if exclude_label else {}),
              **({"agents": "true"} if agents else {})}
    try:
        data = (await client.get("/tasks/list", params=params)).json()
        return {"tasks": data.get("tasks", []), "total": data.get("total", 0), "more": data.get("more", False)}
    except Exception as e:
        logger.error(f"Failed to fetch tasks: {e}")
        return {"tasks": [], "total": 0}

# API proxy endpoints
@app.get("/api/workflows/list")
async def api_workflows_list(limit: int = 100, exclude_label: Optional[List[str]] = Query(None)):
    """Proxy to workflows API (declared before /api/workflows/{workflow_id});
    exclude_label: runs with that label left out on the server"""
    try:
        response = await client.get("/workflows/list", params={"limit": limit, **({"exclude_label": exclude_label} if exclude_label else {})})
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch workflows: {e}")
        return {"workflows": []}


@app.get("/api/workflows/{workflow_id}")
async def api_workflow_detail(workflow_id: str):
    """Proxy to workflow detail API"""
    try:
        response = await client.get(f"/workflows/{workflow_id}")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch workflow: {e}")
        return {"error": str(e)}


@app.get("/api/tasks/{task_id}")
async def api_task_detail(task_id: str):
    """Proxy to task detail API"""
    try:
        response = await client.get(f"/tasks/{task_id}")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch task: {e}")
        return {"error": str(e)}


@app.get("/api/tasks/{task_id}/logs")
async def api_task_logs(task_id: str):
    """Proxy to task logs API"""
    try:
        response = await client.get(f"/tasks/{task_id}/logs")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch task logs: {e}")
        return {"task_id": task_id, "logs": []}


@app.get("/api/tasks/{task_id}/events")
async def api_task_events(task_id: str):
    """Proxy to task events API"""
    try:
        response = await client.get(f"/tasks/{task_id}/events")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch task events: {e}")
        return {"task_id": task_id, "events": []}


@app.get("/api/workflows/{workflow_id}/events")
async def api_workflow_events(workflow_id: str):
    """Proxy to workflow events API"""
    try:
        response = await client.get(f"/workflows/{workflow_id}/events")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch workflow events: {e}")
        return {"workflow_id": workflow_id, "events": []}


@app.get("/api/health")
async def health_check():
    """Health check endpoint - returns detailed health"""
    try:
        response = await client.get("/health/detailed")
        return response.json()
    except Exception as e:
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "error": str(e)}
        )


# System logs endpoints
@app.get("/api/system/logs/errors")
async def api_system_logs_errors(
    limit: int = 50,
    offset: int = 0,
    workflow_id: Optional[str] = None,
    component: Optional[str] = None
):
    """Proxy to system error logs API"""
    try:
        params = {"limit": limit, "offset": offset}
        if workflow_id:
            params["workflow_id"] = workflow_id
        if component:
            params["component"] = component

        response = await client.get("/system/logs/errors", params=params)
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch error logs: {e}")
        return {"errors": [], "total": 0}


@app.get("/api/system/logs")
async def api_system_logs(
    level: str = "INFO",
    limit: int = 50,
    offset: int = 0,
    workflow_id: Optional[str] = None,
    component: Optional[str] = None,
    exclude_label: Optional[List[str]] = Query(None)
):
    """Proxy to system logs API (exclude_label: entries of runs with that label left out)"""
    try:
        params = {"level": level, "limit": limit, "offset": offset}
        if workflow_id:
            params["workflow_id"] = workflow_id
        if component:
            params["component"] = component
        if exclude_label:
            params["exclude_label"] = exclude_label

        response = await client.get("/system/logs", params=params)
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch logs: {e}")
        return {"logs": [], "total": 0}


@app.get("/api/system/logs/stats")
async def api_system_logs_stats(
    workflow_id: Optional[str] = None,
    component: Optional[str] = None
):
    """Proxy to system logs statistics API"""
    try:
        params = {}
        if workflow_id:
            params["workflow_id"] = workflow_id
        if component:
            params["component"] = component

        response = await client.get("/system/logs/stats", params=params)
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch log stats: {e}")
        return {"stats": {}, "total": 0}


# System metrics endpoints
@app.get("/api/system/metrics")
async def api_system_metrics():
    """Proxy to system metrics API"""
    try:
        response = await client.get("/system/metrics")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch system metrics: {e}")
        return {"workflows": {}, "tasks": {}}


@app.get("/api/system/metrics/workflows")
async def api_system_metrics_workflows(time_range: str = "24h"):
    """Proxy to workflow metrics API"""
    try:
        response = await client.get(f"/system/metrics/workflows?time_range={time_range}")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch workflow metrics: {e}")
        return {"time_range": time_range, "total_workflows": 0, "by_status": {}}


@app.get("/api/system/metrics/tasks")
async def api_system_metrics_tasks(time_range: str = "24h"):
    """Proxy to task metrics API"""
    try:
        response = await client.get(f"/system/metrics/tasks?time_range={time_range}")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch task metrics: {e}")
        return {"time_range": time_range, "total_tasks": 0, "by_status": {}, "by_protocol": {}}


@app.get("/api/system/queues")
async def api_system_queues():
    """Proxy to system queues API"""
    try:
        response = await client.get("/system/queues")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch queue data: {e}")
        return {"queues": {}}


@app.get("/api/system/resources")
async def api_system_resources():
    """Proxy to system resources API"""
    try:
        response = await client.get("/system/resources")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch resource data: {e}")
        return {}


async def _forward_post(path: str, body: Optional[dict] = None):
    """POST to the API and pass its status code and JSON body through."""
    try:
        response = await client.post(path, json=body)
        return JSONResponse(status_code=response.status_code, content=response.json())
    except Exception as e:
        logger.error(f"POST {path} failed: {e}")
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})


@app.post("/api/tasks/{task_id}/retry")
async def api_retry_task(task_id: str):
    """Retry a failed task (resumes its workflow)"""
    return await _forward_post(f"/tasks/{task_id}/retry")


@app.post("/api/workflows/{workflow_id}/retry")
async def api_retry_workflow(workflow_id: str):
    """Retry all failed tasks of a failed workflow"""
    return await _forward_post(f"/workflows/{workflow_id}/retry")


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


async def _forward_get(path: str):
    try:
        response = await client.get(path)
        return JSONResponse(status_code=response.status_code, content=response.json())
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})


@app.post("/api/workflows/{workflow_id}/replay")
async def api_replay_workflow(workflow_id: str, request: Request):
    """Replay a finished workflow as a new linked run (body: from_task, workflow)"""
    return await _forward_post(f"/workflows/{workflow_id}/replay", await _json_body(request))


@app.post("/api/tasks/{task_id}/replay")
async def api_replay_task(task_id: str, request: Request):
    """Run one task again on its own with its recorded input (body: params)"""
    return await _forward_post(f"/tasks/{task_id}/replay", await _json_body(request))


@app.get("/api/tasks/{task_id}/agent")
async def api_task_agent(task_id: str):
    """One agent (as on the run's Agents tab) - the Agents page opening a row"""
    return await _forward_get(f"/tasks/{task_id}/agent")


@app.get("/api/tasks/{task_id}/definition")
async def api_task_definition(task_id: str):
    """The task as defined (its node in the run's graph)"""
    return await _forward_get(f"/tasks/{task_id}/definition")


@app.get("/api/tasks/{task_id}/result")
async def api_task_result(task_id: str):
    """The task's result in full (a large one is a blob in Redis or the archive)"""
    return await _forward_get(f"/tasks/{task_id}/result")


@app.get("/api/tasks/{task_id}/attempts")
async def api_task_attempts(task_id: str):
    return await _forward_get(f"/tasks/{task_id}/attempts")


@app.get("/api/workflows/{workflow_id}/diff/{other_id}")
async def api_diff_workflows(workflow_id: str, other_id: str, request: Request):
    """Compare two runs task by task (scope, ignore, only as the API)"""
    try:
        response = await client.get(f"/workflows/{workflow_id}/diff/{other_id}",
                                    params=list(request.query_params.multi_items()))
        return JSONResponse(status_code=response.status_code, content=response.json())
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})


@app.get("/api/workflows/{workflow_id}/diff/{other_id}/tasks/{key:path}")
async def api_diff_task(workflow_id: str, other_id: str, key: str):
    """One task's values in both runs and how they differ"""
    from urllib.parse import quote
    return await _forward_get(f"/workflows/{workflow_id}/diff/{other_id}/tasks/{quote(key, safe='')}")


@app.get("/api/workflows/{workflow_id}/export")
async def api_export(workflow_id: str, request: Request):
    """The run as W3C PROV or an RO-Crate (format, profile) - the bytes as the
    API sends them, as a download"""
    try:
        response = await client.get(f"/workflows/{workflow_id}/export",
                                    params=list(request.query_params.multi_items()))
        headers = {k: v for k, v in response.headers.items() if k.lower() == "content-disposition"}
        return Response(content=response.content, status_code=response.status_code,
                        media_type=response.headers.get("content-type"), headers=headers)
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})


@app.get("/api/workflows/{workflow_id}/lineage")
async def api_workflow_lineage(workflow_id: str):
    return await _forward_get(f"/workflows/{workflow_id}/lineage")


@app.get("/api/workflows/{workflow_id}/report")
async def api_workflow_report(workflow_id: str):
    """The run's report: result, outcome, tasks, history, the definition as submitted"""
    return await _forward_get(f"/workflows/{workflow_id}/report")


@app.get("/api/workflows/{workflow_id}/result")
async def api_workflow_result(workflow_id: str, preview: int = 0):
    """The run's result in full (the report has a preview of a large one);
    `preview=N`: only its beginning (the Results list)"""
    return await _forward_get(f"/workflows/{workflow_id}/result" + (f"?preview={preview}" if preview > 0 else ""))


@app.get("/workflows/{workflow_id}/result/view", response_class=HTMLResponse)
async def workflow_result_view(request: Request, workflow_id: str):
    """The run's result in its own tab, formatted (highlighted JSON); Raw beside it"""
    context = await get_base_context(request)
    context.update(kind="workflow", item_id=workflow_id)
    return templates.TemplateResponse(request, "result_view.html", context)


@app.get("/tasks/{task_id}/result/view", response_class=HTMLResponse)
async def task_result_view(request: Request, task_id: str):
    """A task's result in its own tab, formatted"""
    context = await get_base_context(request)
    context.update(kind="task", item_id=task_id)
    return templates.TemplateResponse(request, "result_view.html", context)


@app.get("/api/workflows/{workflow_id}/agents")
async def api_workflow_agents(workflow_id: str, summary: bool = False):
    """The run's agents (derived - core/agents.py); summary: counts only"""
    return await _forward_get(f"/workflows/{workflow_id}/agents" + ("?summary=true" if summary else ""))


@app.get("/api/workflows/{workflow_id}/files")
async def api_workflow_files(workflow_id: str):
    """The files a run's tasks produced (core/files.py)"""
    return await _forward_get(f"/workflows/{workflow_id}/files")


@app.get("/files/{sha256}")
async def file_raw(sha256: str, name: str = "", download: bool = False):
    """A file of a run, its bytes as they are - shown in the browser (images,
    PDFs, text) or saved (download=true)."""
    try:
        response = await client.get(f"/files/{sha256}", params={"name": name, "download": str(download).lower()})
    except Exception as e:
        return Response(f"API not reachable: {e}", status_code=502, media_type="text/plain; charset=utf-8")
    headers = {k: v for k, v in response.headers.items()
               if k.lower() in ("content-disposition", "cache-control", "x-content-type-options",
                                "content-security-policy")}
    return Response(response.content, status_code=response.status_code, headers=headers,
                    media_type=response.headers.get("content-type", "application/octet-stream"))


@app.get("/workflows/{workflow_id}/result")
async def workflow_result_raw(workflow_id: str):
    """The run's result, only the value - text as text, anything else as JSON -
    in its own browser tab, to read or save in full"""
    try:
        response = await client.get(f"/workflows/{workflow_id}/result", params={"raw": "true"})
    except Exception as e:
        return Response(f"API not reachable: {e}", status_code=502, media_type="text/plain; charset=utf-8")
    return Response(response.content, status_code=response.status_code,
                    media_type=response.headers.get("content-type", "text/plain; charset=utf-8"))


@app.get("/tasks/{task_id}/result")
async def task_result_raw(task_id: str):
    """A task's result in full, only the value (as /workflows/<id>/result)"""
    try:
        response = await client.get(f"/tasks/{task_id}/result")
        data = response.json()
    except Exception as e:
        return Response(f"Result not available: {e}", status_code=502, media_type="text/plain; charset=utf-8")
    if response.status_code != 200:
        return Response(str(data.get("detail", data)), status_code=response.status_code, media_type="text/plain; charset=utf-8")
    value = data.get("result")
    if isinstance(value, str):
        return Response(value, media_type="text/plain; charset=utf-8")
    return Response(json.dumps(value, ensure_ascii=False, indent=2, default=str), media_type="application/json; charset=utf-8")


@app.get("/workflows/{workflow_id}/report.md")
async def workflow_report_markdown(workflow_id: str):
    """The run's report as Markdown - plain text in the browser, to read or save"""
    try:
        response = await client.get(f"/workflows/{workflow_id}/report", params={"format": "markdown"})
    except Exception as e:
        return Response(f"API not reachable: {e}", status_code=502, media_type="text/plain; charset=utf-8")
    return Response(response.text, status_code=response.status_code, media_type="text/plain; charset=utf-8")


@app.get("/api/workflows/{workflow_id}/history")
async def api_workflow_history(workflow_id: str):
    """The run's versions, verified (re-hashed, compared with the backup)"""
    return await _forward_get(f"/workflows/{workflow_id}/history?verify=true")


@app.get("/api/workers")
async def api_workers_list():
    """Registered workers (for the System page)"""
    try:
        response = await client.get("/workers/")
        return JSONResponse(status_code=response.status_code, content=response.json())
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"API not reachable: {e}"})


@app.post("/api/workers/{worker_id}/stop")
async def api_stop_worker(worker_id: str):
    """Stop one worker (exact id); `gleitzeit serve` won't restart it"""
    return await _forward_post(f"/system/workers/{worker_id}/stop?reason=stopped+from+the+UI")


@app.get("/api/system/logs/workflow/{workflow_id}")
async def api_workflow_logs(workflow_id: str, level: Optional[str] = None, limit: int = 50):
    """Proxy to the workflow log API (optionally filtered by level)"""
    try:
        params = {"limit": limit}
        if level:
            params["level"] = level
        response = await client.get(f"/system/logs/workflow/{workflow_id}", params=params)
        return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch logs for workflow {workflow_id}: {e}")
        return {"logs": [], "total": 0}


@app.post("/api/workflows/{workflow_id}/cancel")
async def api_cancel_workflow(workflow_id: str):
    """Proxy to workflow cancellation API"""
    try:
        response = await client.post(f"/workflows/{workflow_id}/cancel")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to cancel workflow: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": str(e)}
        )


@app.delete("/api/workflows/{workflow_id}")
async def api_delete_workflow(workflow_id: str):
    """Proxy to workflow deletion API"""
    try:
        response = await client.delete(f"/workflows/{workflow_id}")
        return response.json()
    except Exception as e:
        logger.error(f"Failed to delete workflow: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": str(e)}
        )


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket):
    """The API's event stream for the browser: relayed by the UI server, which
    authenticates to the API with the token (browsers only have the cookie)."""
    if not _websocket_allowed(websocket):
        await websocket.close(code=1008)
        return
    import websockets

    parsed = urlparse(API_BASE_URL)
    api_ws = f"{'wss' if parsed.scheme == 'https' else 'ws'}://{parsed.netloc}/ws/events"
    await websocket.accept()
    try:
        async with websockets.connect(api_ws, additional_headers={"X-API-Key": API_TOKEN}) as upstream:
            async def to_browser():
                async for message in upstream:
                    await websocket.send_text(message if isinstance(message, str) else message.decode())

            async def to_api():
                while True:
                    await upstream.send(await websocket.receive_text())

            tasks = [asyncio.ensure_future(to_browser()), asyncio.ensure_future(to_api())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except (WebSocketDisconnect, Exception) as e:
        logger.debug(f"Event relay closed: {e}")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.websocket("/ws/updates")
async def websocket_updates(websocket: WebSocket):
    """WebSocket endpoint for real-time updates"""
    if not _websocket_allowed(websocket):
        await websocket.close(code=1008)
        return
    await manager.connect(websocket)

    try:
        # Send initial connection message
        await websocket.send_json({
            "type": "connected",
            "message": "WebSocket connected successfully"
        })

        # Keep connection alive and listen for client messages
        while True:
            try:
                # Wait for messages from client (with timeout)
                data = await asyncio.wait_for(websocket.receive_json(), timeout=30.0)

                # Handle ping/pong to keep connection alive
                if data.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})

            except asyncio.TimeoutError:
                # Send periodic ping to keep connection alive
                await websocket.send_json({"type": "ping"})

    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        manager.disconnect(websocket)


# WebSocket polling removed - UI now connects directly to API WebSocket at port 8000
