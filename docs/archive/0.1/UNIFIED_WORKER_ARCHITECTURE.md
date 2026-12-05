# Unified Worker Architecture

## Overview

As of version 0.0.7, Gleitzeit uses a **unified worker architecture** where API, UI, and processing workers all follow the same self-registration pattern. This eliminates special-case code and makes the system more reliable and scalable.

## Key Concepts

### Everything is a Worker

In the unified architecture, there are no longer separate "services" and "workers". Instead:

- **API Worker** - Runs the Uvicorn API server and self-registers
- **UI Worker** - Runs the Uvicorn UI server and self-registers
- **Processing Workers** - Task execution, dependency resolution, etc.

All workers:
- Register themselves in Redis with `{shard:0}:worker:registry:{type}:{id}`
- Maintain their own heartbeat loop (30s interval, 60s TTL)
- Use `os.getpid()` for stateless registration (always current PID)
- Gracefully unregister on shutdown
- Are monitored and auto-restarted by AsyncServiceManager (at most 3 restarts per worker within 5 minutes; a worker stopped on request via the API/UI/`gleitzeit worker stop` is not restarted)

## Architecture Diagram

```
┌─────────────────────────────────────────────────────────┐
│              gleitzeit serve                            │
│            (serve_unified.py)                           │
│                                                         │
│  - Loads config                                         │
│  - Builds CLI override dict                             │
│  - Creates AsyncServiceManager                          │
│  - Calls manager.start_all(...)                         │
└─────────────────────────────────────────────────────────┘
                         │
                         ↓
┌─────────────────────────────────────────────────────────┐
│          AsyncServiceManager (Simplified)                │
│       (async_process_manager.py)                        │
│                                                         │
│  1. start_all() → start_essential_workers(overrides):   │
│     - Check for live workers of this host in Redis      │
│     - If workers exist: show message, exit              │
│     - Iterate workers from config                       │
│     - Apply CLI overrides (--api-port, etc.)            │
│     - Call start_worker() for each                      │
│                                                         │
│  2. start_worker(config):                               │
│     - Store config in Redis                             │
│     - Spawn: python -m gleitzeit.workers.runner         │
│     - Track subprocess                                  │
│                                                         │
│  3. monitor_loop():                                     │
│     - Check if workers died                             │
│     - Restart if needed                                 │
│     - Sleep, repeat                                     │
└─────────────────────────────────────────────────────────┘
                         │
         ┌───────────────┼───────────────┐
         │               │               │
         ↓               ↓               ↓
┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│ APIWorker    │ │ UIWorker     │ │ TaskWorker   │
│ (subprocess) │ │ (subprocess) │ │ (subprocess) │
│              │ │              │ │              │
│ - Uvicorn    │ │ - Uvicorn    │ │ - Process    │
│   API        │ │   UI         │ │   streams    │
│ - Self-      │ │ - Self-      │ │ - Self-      │
│   register   │ │   register   │ │   register   │
│ - Heartbeat  │ │ - Heartbeat  │ │ - Heartbeat  │
└──────────────┘ └──────────────┘ └──────────────┘
         │               │               │
         └───────────────┼───────────────┘
                         ↓
                  ┌─────────────┐
                  │   Redis     │
                  │  (Registry) │
                  │             │
                  │ All workers │
                  │ visible via │
                  │ gleitzeit ps│
                  └─────────────┘
```

## Configuration

### Adding Workers to Config

Workers are defined in `gleitzeit.yaml`:

```yaml
workers:
  # API service as worker
  - worker_type: api
    worker_class: gleitzeit.workers.api_worker.APIWorker
    count: 1
    extra:
      host: 0.0.0.0
      port: 8000
      dev_mode: false

  # UI service as worker
  - worker_type: ui
    worker_class: gleitzeit.workers.ui_worker.UIWorker
    count: 1
    extra:
      host: 0.0.0.0
      port: 8004
      api_port: 8000
      dev_mode: false

  # Processing workers
  - worker_type: task_execution
    worker_class: gleitzeit.workers.task_execution_worker.TaskExecutionWorker
    count: 2
    max_concurrent: 5
    batch_size: 10
    block_timeout: 5000
```

### CLI Overrides

CLI flags override config values:

```bash
# Override API port
gleitzeit serve --api-port 8080

# Override UI port
gleitzeit serve --ui-port 8081

# Run in dev mode
gleitzeit serve --dev-mode

# Start only API/UI (no processing workers)
gleitzeit serve --api-only

# Start only processing workers (no API/UI)
gleitzeit serve --workers-only

# Skip UI
gleitzeit serve --no-ui
```

## Worker Types

Gleitzeit 0.0.8 has **12 worker types** organized into core execution workers (1-6), infrastructure workers (7-8), and support workers (9-12: reconciliation, archive, and the optional Loki exporter and Redis monitor). The replay, file loader, health monitor, time advance and workflow submission/monitor workers were removed in 0.0.8. All workers follow the same self-registration pattern.

### Core Execution Workers

#### 1. **Task Execution Worker**
**File:** `task_execution_worker.py`
**Purpose:** Executes tasks using registered handlers
**Listens to:** `{shard:X}:task:ready`
**Count:** 2+ (horizontally scalable)

**Responsibilities:**
- Load appropriate handler for task protocol
- Execute task with circuit breaker protection
- Store results in Redis
- Emit `task:completed` or `task:failed` events
- Handle timeouts and errors

**Related Docs:** [UNIFIED_WORKER_ARCHITECTURE.md](#), Handler documentation in `/docs/handlers/`

#### 2. **Dependency Worker**
**File:** `dependency_worker.py`
**Purpose:** Manages task dependencies and readiness
**Listens to:** `{shard:X}:workflow:submitted`, `{shard:X}:task:completed`, `{shard:X}:task:permanently_failed`, `{shard:X}:task:cancelled`, `{shard:X}:workflow:cancelled`, `{shard:X}:workflow:resume`
**Count:** 1-2

**Responsibilities:**
- Track task completion status (task sets `tasks:completed`, `tasks:failed`, ...)
- Check if task dependencies are satisfied
- Resolve input variables from dependency outputs (`inputs[...]`, `${task.field}` by user task id)
- Move ready tasks to execution queue
- Apply validation outcomes (skip/block downstream tasks) and the hard-fail policy (a task that fails for good fails the workflow; unstarted tasks are blocked)
- Resume failed workflows in place (`workflow:resume`) and apply replay plans at workflow start
- Update consolidated workflow state

**Related Docs:** [CONSOLIDATED_STATE_ARCHITECTURE.md](CONSOLIDATED_STATE_ARCHITECTURE.md)

#### 3. **Workflow Loader Worker**
**File:** `workflow_loader_worker_v2.py`
**Purpose:** Validates and loads workflow definitions
**Listens to:** `{shard:X}:workflow:load`
**Count:** 2+ (can scale with load)

**Responsibilities:**
- Validate workflow structure and syntax
- Transform tasks from simplified to protocol-based schema
- Verify handler capabilities for all tasks
- Store the definition (`workflow:data`) and the workflow/task indexes
- Emit `workflow:submitted` event

**Related Docs:** [WORKFLOW_VALIDATION_ARCHITECTURE.md](WORKFLOW_VALIDATION_ARCHITECTURE.md)

> **Not in 0.0.8:** nested workflows (`type: workflow`) were removed - the feature was never finished (the monitor worker was not even started, so parents waited forever). The 0.0.7 design is kept in `docs/archive/WORKFLOW_HANDLER_EXECUTION_FLOW.md`.

#### 4. **Timer Worker**
**File:** `timer_worker.py`
**Purpose:** Manages timer tasks (sleep, delayed execution)
**Listens to:** Per-shard due index of timers (sorted set by wake time; no stream, no keyspace SCAN)
**Count:** 2+ (horizontally scalable)

**Responsibilities:**
- Every second, read the timers whose wake time has passed from each shard's due index
- Atomically delete expired timers and wake tasks (each timer fires once, even with several workers)
- Support sleep and retry timer types
- Timer metadata stays the source of truth; the index is rebuilt from it periodically

**Related Docs:** [timer-system.md](../../features/timers.md)

#### 5. **Signal Worker**
**File:** `signal_worker.py`
**Purpose:** Manages signal communication (wait/send/broadcast)
**Listens to:** The set of announced (sent, not yet delivered) signals and the signal timeout index (no keyspace SCAN)
**Count:** 1 (uses leader election)

**Responsibilities:**
- Leader election for signal processing
- Match signal senders with waiters
- Handle broadcast signals across workflows
- Timeout expired signal waits
- Support scoped and broadcast signals

**Related Docs:** [SIGNAL_SEND_BROADCAST.md](../../features/signals.md)

#### 6. **Retry Worker**
**File:** `retry_worker.py`
**Purpose:** Handles task retries with exponential backoff
**Listens to:** `{shard:X}:task:failed`
**Count:** 1-2

**Responsibilities:**
- Classify errors: only transient errors are retried (network errors, timeouts, HTTP 5xx, lost task attempts); errors in task code fail the task at once
- Implement exponential backoff with jitter
- Track retry attempts and history
- Emit `task:permanently_failed` after max retries or for non-retryable errors (the DependencyWorker then fails the workflow)

**Related Docs:** [retry_mechanism.md](../../features/retries.md), [RECOVERY_SYSTEM.md](../../features/recovery.md)

### Infrastructure Workers

#### 7. **API Worker**
**File:** `api_worker.py`
**Purpose:** Serves REST API and WebSocket connections
**Port:** 8000 (default, configurable)
**Count:** 1 per machine (several machines behind a load balancer)

**Responsibilities:**
- Serve FastAPI REST API
- Handle WebSocket connections
- API token authentication (`X-API-Key` or `Authorization: Bearer`; all endpoints except `/health`, `/health/ready`, `/health/live`)
- Workflow submission endpoint
- Status and monitoring endpoints
- Port conflict detection

**Related Docs:** [api/QUICK_START.md](../../getting-started.md), [api/API_AUTHENTICATION.md](../../authentication.md)

#### 8. **UI Worker**
**File:** `ui_worker.py`
**Purpose:** Serves web UI for workflow monitoring
**Port:** 8004 (default, configurable)
**Count:** 1

**Responsibilities:**
- Serve HTML/CSS/JS frontend
- Real-time workflow status display
- Task timeline visualization
- Event log viewing
- Worker registry display

**Related Docs:** [UNIFIED_WORKER_ARCHITECTURE.md](#)

### Support Workers

#### 9. **Reconciliation Worker**
**File:** `reconciliation_worker.py`
**Purpose:** Keeps workflow status consistent and finds stuck workflows
**Scan Interval:** 60 seconds (configurable)
**Count:** 1 (several instances coordinate with per-shard locks)

**Responsibilities:**
- Re-check workflows by status index and correct task counts and status (hard fail, completion, waiting/scheduled)
- Detect lost task attempts (a task still running well past its timeout) and report them as failed, so they are retried
- Detect zombie workflows (no activity past `zombie_threshold`)

It does not delete anything - finished runs leave Redis through the archive worker.

**Configuration:**
```yaml
- worker_type: reconciliation
  worker_class: gleitzeit.workers.reconciliation_worker.WorkflowReconciliationWorker
  count: 1
  extra:
    scan_interval: 60
    zombie_threshold: 600
```

#### 10. **Archive Worker**
**File:** `archive_worker.py`
**Purpose:** Moves finished runs from Redis into the archive
**Interval:** `archive.interval_seconds`
**Count:** 1

**Responsibilities:**
- Archive runs finished longer ago than `archive.keep_in_redis_days` (completed 7, failed/cancelled 30 by default) as an immutable manifest plus content-addressed blobs, then remove them from Redis
- Trim fully processed work-stream entries older than `archive.keep_stream_entries_days`
- Drop archived runs past `archive.keep_in_archive_days` (0 = keep forever) and sweep unreferenced blobs
- On first start: index existing runs (backfill)

**Related Docs:** [features/archive.md](../../features/archive.md)

#### 11. **Loki Exporter Worker**
**File:** `loki_exporter_worker.py`
**Purpose:** Exports logs to Grafana Loki
**Poll Interval:** 5 seconds (configurable)
**Count:** 1

**Responsibilities:**
- Poll Redis for new logs
- Format logs for Loki ingestion
- Batch and push to Loki endpoint
- Add workflow/task metadata labels
- Handle Loki connection failures

**Note:** Configured via `logging.loki.enabled` in gleitzeit.yaml, not in workers list.

**Configuration:**
```yaml
logging:
  loki:
    enabled: true
    url: http://localhost:3100
    batch_size: 100
    poll_interval: 5
```

#### 12. **Redis Monitor Worker**
**File:** `redis_monitor_worker.py`
**Purpose:** Monitors Redis metrics
**Status:** Optional, started as a standalone process when `redis.monitoring.enabled: true`
**Count:** 0-1 (optional)

**Responsibilities:**
- Track stream lengths and lag
- Monitor memory usage
- Detect slow commands
- Alert on Redis issues
- Collect performance metrics

**Use Case:** Large deployments, performance tuning

## Worker Self-Registration

### How It Works

Each worker registers itself in Redis using the **worker registry pattern**:

**APIWorker Example:**
```python
async def _register_worker(self):
    """Register API worker in Redis - includes port info"""
    worker_info = {
        "worker_type": "api",
        "worker_id": self.config.worker_id,
        "status": "running",
        "pid": os.getpid(),  # ✅ ALWAYS CURRENT (stateless!)
        "host": self.host,
        "port": str(self.port),
        "started_at": self.start_time.isoformat(),
    }

    # Use worker registry pattern
    key = f"{{shard:0}}:worker:registry:api:{self.config.worker_id}"
    await self.redis.hset(key.encode(), mapping={
        k.encode(): str(v).encode() for k, v in worker_info.items()
    })
    await self.redis.expire(key.encode(), 60)  # 60s TTL

async def _heartbeat_loop(self):
    """Maintain heartbeat to prevent TTL expiry"""
    while self._running:
        await asyncio.sleep(30)  # Heartbeat every 30s
        await self._register_worker()  # Refresh registration
```

### Benefits of Self-Registration

1. **Stateless** - Uses `os.getpid()` directly, not memory
2. **No external heartbeat manager** - Each worker manages itself
3. **Graceful shutdown** - Workers unregister immediately
4. **Proven reliable** - Pattern works for 4+ hours in production
5. **Distributed-friendly** - No centralized state to synchronize

## Service Discovery

### Using `gleitzeit ps`

All workers are visible through the unified `ps` command:

```bash
$ gleitzeit ps

📊 Service Registry Status:
────��───────────────────────────────────────────────────────
Service         Host        Port    Mode      Status    Uptime
────────────────────────────────────────────────────────────
api             0.0.0.0     8000    native    ✅ healthy 2h 15m
ui              0.0.0.0     8004    native    ✅ healthy 2h 15m
python-1        localhost   N/A     docker    ✅ healthy 2h 15m
python-2        localhost   N/A     docker    ✅ healthy 2h 15m
timer-1         localhost   N/A     native    ✅ healthy 2h 15m

Summary: 5 healthy, 0 stale | Total registered: 5
```

### Registry Keys

**New unified pattern:**
```
{shard:0}:worker:registry:api:api-instance-a
{shard:0}:worker:registry:ui:ui-instance-a
{shard:0}:worker:registry:task_execution:<worker_id>
{shard:0}:worker:registry:timer:<worker_id>
```

**Old pattern (deprecated):**
```
service:registry:api
service:registry:ui
```

## Horizontal Scaling

### Multiple API Instances

Run API workers on several machines that share the same Redis (`gleitzeit serve` refuses to start a second set of workers on a host where Gleitzeit is already running, and `count` is ignored for the API/UI workers because they bind a fixed port):

```bash
# Machine A
gleitzeit serve --api-only --redis-url redis://redis-host:6379

# Machine B
gleitzeit serve --api-only --redis-url redis://redis-host:6379
```

All instances share:
- Same Redis
- Same worker pool
- Same service discovery

### Load Balancing

Use a load balancer (nginx, HAProxy) to distribute traffic:

```nginx
upstream gleitzeit_api {
    server machine-a:8000;
    server machine-b:8000;
}

server {
    listen 80;
    location / {
        proxy_pass http://gleitzeit_api;
    }
}
```

## Idempotent Behavior

### Native Mode is Safe to Run Twice

A second `gleitzeit serve` on the same machine does not start duplicate workers:

```bash
# Second run - detects the running workers and exits
$ gleitzeit serve
❌ Gleitzeit is already running on this machine (12 workers):
   - ... (PID 12345)
   Stop it first (Ctrl+C in its terminal), or use: gleitzeit serve --restart

# Stop the running services, then start again
$ gleitzeit serve --restart
🔄 Restarting: stopping running services...
```

### How It Works

1. **Check existing workers** - Reads the worker registry in Redis
2. **Verify they're alive** - Only entries of this host whose PID is a live Gleitzeit worker process (checked with `psutil`) count; entries of other hosts are ignored
3. **Exit** - If such workers exist and no `--restart` flag (`--restart` stops them first and cleans the local registry entries)

## Port Conflict Detection

### Workers Check Ports

Each worker checks if its port is available before starting:

**APIWorker:**
```python
async def on_initialize(self):
    """Initialize API application"""
    # Check if port is already in use
    if self._is_port_in_use(self.port, self.host):
        error_msg = f"Cannot start API: Port {self.port} is already in use. "
        error_msg += f"Either stop the existing service or use --api-port to specify a different port."
        self.logger.error(error_msg)
        raise RuntimeError(error_msg)

    # ... proceed with initialization
```

### Clear Error Messages

```bash
$ gleitzeit serve --api-port 8000
❌ Error: Process worker_api failed to start
   Cannot start API: Port 8000 is already in use.
   Either stop the existing service or use --api-port to specify a different port.
```

## Code Simplification

### Before: Separate Code Paths (~600 lines)

```python
# AsyncServiceManager (OLD)
class AsyncServiceManager:
    async def start_api(self, ...):      # 70 lines
        # Special API startup logic

    async def start_ui(self, ...):       # 70 lines
        # Special UI startup logic

    async def _service_heartbeat_loop(self, ...):  # 80 lines
        # External heartbeat management

    async def start_worker(self, ...):   # Generic worker startup
```

### After: Unified Worker Handling (~200 lines)

```python
# AsyncServiceManager (NEW)
class AsyncServiceManager:
    def _apply_overrides(self, worker_config, cli_overrides):
        """Apply CLI flags to any worker config"""
        # Unified override logic for all workers

    async def start_worker(self, worker_config):
        """Start ANY worker (API, UI, or processing)"""
        # Same code path for all workers!

    async def start_essential_workers(self, cli_overrides):
        """Start all workers from config"""
        for worker_config in self.config.get('workers', []):
            config = self._apply_overrides(worker_config, cli_overrides)
            await self.start_worker(config)
```

**Result:** ~400 lines of complex code removed! ✅

## Migration Guide

### From Old Architecture

**Old code (0.0.6):**
```python
# API/UI were special services
await manager.start_api(port=8000)
await manager.start_ui(port=8004)
await manager.start_essential_workers()

# External heartbeat loop
heartbeat_task = asyncio.create_task(manager._service_heartbeat_loop())
```

**New code (0.0.7+):**
```python
# Everything is a worker
await manager.start_all(api_port=8000, ui_port=8004, dev_mode=False)

# No external heartbeat - workers manage themselves!
```

### Updating Custom Deployments

1. **Update `gleitzeit.yaml`** - Add API/UI workers to config
2. **Remove old scripts** - No need for separate API/UI startup
3. **Use unified commands** - `gleitzeit serve` handles everything
4. **Update monitoring** - Use `gleitzeit ps` for all services

## Troubleshooting

### Services Won't Start

**Problem:** `Process worker_api died immediately with code 1`

**Check:**
1. Is port already in use? `lsof -i :8000`
2. Are workers already running? `gleitzeit ps`
3. Check logs: Workers log to Redis (queryable via UI)

**Solution:**
```bash
# Stop existing services
gleitzeit stop

# Or force restart
gleitzeit serve --restart
```

### Stale Registry Entries

**Problem:** `gleitzeit ps` shows workers that aren't running

**Cause:** Workers crashed without graceful shutdown

**Solution:**
```bash
# Registry entries expire on their own (60s TTL without heartbeat);
# show only live ones:
gleitzeit ps

# `gleitzeit serve --restart` also cleans this host's entries
```

### Multiple Instances Conflict

**Problem:** A second `gleitzeit serve` on the same machine

**Solution:** One `gleitzeit serve` per machine - it refuses to start next to running workers. Scale processing workers on one machine with their `count` in `gleitzeit.yaml`, or run further instances on other machines (`--port-offset` shifts the API/UI ports if needed).

## Performance Characteristics

### Memory Usage

**Same as before** - Each worker runs in separate subprocess:
- Main process: AsyncServiceManager (minimal memory)
- API worker: Uvicorn process
- UI worker: Uvicorn process
- N processing workers: One subprocess each

### Startup Time

**Potentially faster** - Workers start in parallel:
```
Before: API → wait 2s → UI → Workers (sequential)
After:  All workers spawn concurrently (parallel)
```

### Heartbeat Overhead

**Trade-off:**
- Before: 1 centralized heartbeat loop (30s interval)
- After: Each worker has own heartbeat (30s interval each)

**Impact:** More Redis writes, but better isolation and reliability

## Future Enhancements

### Planned Improvements

1. **Configurable TTL** - Make 60s TTL configurable per worker type
2. **Health checks** - Add HTTP health endpoints to workers
3. **Metrics tracking** - Include request counts in worker registration
4. **Process verification** - Verify PID before re-registration
5. **Load balancer integration** - Auto-register with load balancer

### Long-term Vision

- Migrate to service mesh (Consul, etcd) for production
- Kubernetes operator for cloud deployments
- Auto-scaling based on queue depth
- Cross-datacenter worker sharing

## Best Practices

### Development

```bash
# Use dev mode for hot reload
gleitzeit serve --dev-mode

# Check worker status frequently
watch -n 1 'gleitzeit ps'

# Use --restart for quick iteration
gleitzeit serve --restart --dev-mode
```

### Production

```bash
# Use systemd or supervisor for process management
# Let them handle restart on crash

# Monitor with gleitzeit ps
*/5 * * * * gleitzeit ps --format json > /var/log/gleitzeit-status.json

# Set up alerts for stale workers
# (TTL expired but process still in registry)
```

### Horizontal Scaling

```bash
# One serve per machine, all sharing one Redis
# Dedicated API machines (high availability)
gleitzeit serve --api-only      # Machine 1
gleitzeit serve --api-only      # Machine 2

# Dedicated worker machines (processing power)
gleitzeit serve --workers-only  # Machine 3
gleitzeit serve --workers-only  # Machine 4
```

## Summary

The unified worker architecture simplifies Gleitzeit by:

1. ✅ **Eliminating special cases** - API/UI/workers all the same
2. ✅ **Using proven patterns** - Self-registration works for 4+ hours
3. ✅ **Reducing code complexity** - ~400 lines removed
4. ✅ **Improving reliability** - Stateless heartbeat, graceful shutdown
5. ✅ **Enabling scaling** - Multiple API/UI instances work naturally
6. ✅ **Making it idempotent** - Safe to run multiple times

The result is a cleaner, more maintainable, and more scalable system! 🎉
