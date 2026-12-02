# Gleitzeit Recovery System Documentation

## Overview

Gleitzeit recovers from failures at several levels so that messages are not lost
and failed or lost tasks are either retried or reported as failed. All recovery
state lives in Redis; workers keep none of it.

Delivery is **at-least-once**: a message can be processed more than once (e.g.
after a crash between processing and ACK), so message handlers are written to be
idempotent (a late or duplicate task result is dropped).

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [Recovery Levels](#recovery-levels)
3. [Message Flow](#message-flow)
4. [Configuration](#configuration)
5. [Implementation Details](#implementation-details)
6. [Monitoring](#monitoring)
7. [Troubleshooting](#troubleshooting)

## Architecture Overview

### Key Components

- **Redis Streams**: Message queue with consumer groups
- **BaseWorker**: Core worker implementation with recovery capabilities
- **PendingRecoveryMixin** (`workers/pending_recovery.py`): re-processes a worker's
  own pending messages and XCLAIMs the pending messages of dead workers
- **Worker registry** (`core/worker_registry.py`): which workers are alive
- **`gleitzeit serve`**: supervisor - starts the workers and restarts crashed ones
- **RetryWorker + StatelessRetryService**: retries transient task failures with backoff
- **WorkflowReconciliationWorker**: fixes inconsistent workflow status and detects lost task attempts

### Design Principles

1. **Stateless**: No persistent failure tracking in workers
2. **At-least-once delivery**: Consumer groups hand each message to one worker of
   the group; un-ACKed messages are delivered again
3. **Self-healing**: Automatic recovery at multiple levels
4. **No message loss**: Every failure path is covered

## Recovery Levels

### Level 1: ACK Control (Immediate)

**When**: Message processing fails
**How**: Worker returns `False` from `process_message()` (or raises)
**Result**: Message stays pending in Redis Stream and is processed again

```python
async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
    try:
        # Process message
        result = await self.handle_task(data)
        return True  # Success - ACK the message
    except Exception as e:
        logger.error(f"Processing failed: {e}")
        return False  # Failure - Don't ACK, leave for retry
```

**Benefits**:
- No data loss on failure
- Message remains in stream
- Re-processed by the worker's own-pending drain (Level 3)

### Level 2: New and Undelivered Message Processing

**When**: Normal operation
**How**: Workers read with `">"` cursor for new messages
**Result**: Worker processes all messages not yet delivered to its group

```python
def get_stream_patterns(self) -> Dict[bytes, bytes]:
    patterns = {}
    for base_stream in self.get_base_streams():
        for shard in self.assigned_shards:
            # Use ">" to read new messages (including those from before group creation)
            # The pending recovery mixin handles stuck messages separately
            patterns[f"{{shard:{shard}}}:{base_stream}".encode()] = b">"
    return patterns
```

Consumer groups are created with start id `0` (`XGROUP CREATE ... 0 MKSTREAM`),
so messages that were already in the stream when the group was created count as
undelivered and are read with `">"`.

### Level 3: Own Pending Messages (startup and every 30 seconds)

**When**: A worker restarts after a crash or stop, or a message's processing returned `False`
**How**: The worker re-reads its own pending entries list (PEL) with `XREADGROUP ... "0"`
**Result**: Messages that were in flight are processed again

A worker's consumer name is its `worker_id`, which is stable across restarts
(e.g. `task_execution-0`), so after a restart it finds the messages its previous
run was holding. The drain runs in the main loop **between** batches, so a
message is never processed twice concurrently. On shutdown a worker does *not*
remove itself from its consumer groups - that would discard its pending messages.

### Level 4: XCLAIM Recovery of Dead Workers (every 30 seconds)

**When**: A worker is gone for good (no worker registry entry, i.e. no heartbeat
for 60 s) and its messages have been idle for at least 60 s
**How**: A live worker of the same group claims them via XCLAIM
**Result**: The claimed messages land in the claimer's PEL and are processed by its next own-pending drain

```python
class PendingRecoveryMixin:
    OWN_PENDING_INTERVAL = 30.0   # seconds between re-reads of the own PEL
    RECOVERY_INTERVAL = 30.0      # seconds between dead-consumer checks
    CLAIM_MIN_IDLE_MS = 60_000    # only claim messages idle at least this long
    MAX_DELIVERIES = 5            # after this many deliveries -> dead letter queue

    async def recover_pending_messages(self):
        live = await self._live_consumers()          # registry index, no SCAN
        pending = await self._xpending_range(stream_key, group, min_idle_ms=self.CLAIM_MIN_IDLE_MS)
        ids = [msg_id for msg_id, consumer, _, _ in pending
               if consumer != me and not await self._consumer_alive(consumer, live)]
        await self.redis.execute_command(
            b"XCLAIM", stream_key, group, me, b"60000", *ids, b"JUSTID")
```

Live workers' messages are never claimed - they may still be working on them.
Whether a worker is alive is decided by its registry entry (see
[Worker Registry](#worker-registry)).

### Level 5: Retry of Failed Tasks (Configurable)

**When**: A task fails with a **transient** error (network error, timeout,
HTTP 5xx, lost attempt) and has retries left
**How**: The RetryWorker consumes `task:failed`, decides via `StatelessRetryService`
and schedules a retry timer; the TimerWorker re-queues the task to `task:ready`
**Result**: Automatic retry with increasing delays

Errors in the task's code or parameters (e.g. a Python exception, a validation
error) fail the task at once, regardless of `retry:`. A permanent failure is
emitted to `task:permanently_failed`; the DependencyWorker then fails the
workflow (hard-fail policy) and marks the tasks that will not run as `blocked`.
A failed workflow can be resumed with `POST /workflows/{id}/retry`.

```python
# RetryWorker (simplified)
decision, metadata = await self.retry_service.should_retry(context, task_retry)
if decision == RetryDecision.RETRY:
    # Retry timer: metadata hash + entry in the shard's due index {shard:N}:timer:due
    await schedule_timer(self.redis, workflow_id, task_id,
                         time.time() + metadata['delay'], {...})
else:
    await self._mark_permanently_failed(...)   # -> task:permanently_failed
```

**Retry Configuration** (on the task):
```yaml
retry:
  max_attempts: 3        # 1 run + up to 2 retries (or: max_retries: 2)
  backoff: exponential   # exponential (with jitter) | linear | fixed
  delay: 1.0             # base delay, seconds
  max_delay: 30.0        # maximum delay
  multiplier: 2.0        # exponential multiplier
```

See [retry_mechanism.md](retry_mechanism.md) for details.

### Level 6: Lost Task Attempts (Reconciliation, every 60 seconds)

**When**: A task is still `running` longer than its `timeout` + 60 s (default
timeout 300 s) - its worker died or its result never arrived
**How**: The ReconciliationWorker records the attempt as `lost` and reports it
on `task:failed` with `error_type: TaskLost` (and the resolved task payload)
**Result**: The RetryWorker retries it like any transient failure, or fails the
workflow when no retries are left. A result that still arrives later is dropped
as a duplicate.

The ReconciliationWorker also corrects workflow status/counters that disagree
with the task states.

## Understanding Redis Streams Cursors

### "0" vs ">"

Redis Streams consumer groups use cursors to determine what messages to read:

- **`"0"`**: Read only this consumer's **pending** messages (delivered to it but not ACKed)
  - Used for the own-pending drain (startup, failed messages, claimed messages)
  - Never returns new messages, so it cannot be the primary cursor

- **`">"`**: Read **new** messages (not yet delivered to any consumer in the group)
  - With the group created at id `0`, this includes messages that existed before the group
  - The primary cursor of every worker

### Why This Matters

Reading only with `"0"` would never see new messages; reading only with `">"`
would never re-process messages that were in flight when a worker stopped. The
worker loop uses both: `">"` for new messages and `"0"` for its own pending ones.

## Message Flow

### Success Path
```
New Message → XREADGROUP (">") → Process → Success → XACK → Complete
```

### Failure Paths

#### Processing Failure
```
New Message
  → XREADGROUP (becomes pending)
  → Process → returns False / raises
  → Don't ACK (stays pending)
  → Next own-pending drain (≤ 30s) re-reads it with "0"
  → Process again → Success → XACK
  (after 5 deliveries → dead letter queue + ACK)
```

#### Task Failure (Transient Error)
```
task:ready → TaskExecutionWorker → handler fails (e.g. timeout)
  → XADD task:failed, XACK task:ready
  → RetryWorker: should_retry → RETRY
  → retry timer in {shard:N}:timer:due
  → TimerWorker fires → XADD task:ready (same task message)
  → TaskExecutionWorker → Success
```

#### Worker Crash
```
New Message
  → XREADGROUP (becomes pending for task_execution-0)
  → task_execution-0 crashes
  → gleitzeit serve restarts it (same worker_id)
  → own-pending drain at startup reads with "0"
  → Gets its pending message
  → Process → Success → XACK
```

#### Permanent Worker Death
```
New Message
  → XREADGROUP (becomes pending for worker-1)
  → Worker-1 dies permanently
  → Its registry entry expires (60s without heartbeat)
  → Worker-2's recovery task runs (every 30s)
  → XPENDING finds the message (idle ≥ 60s), consumer not alive
  → XCLAIM transfers it to worker-2
  → Worker-2's own-pending drain processes it → Success → XACK
```

#### Lost Task Attempt
```
Task running, its worker dies after XACK (or its result is lost)
  → ReconciliationWorker: running > timeout + 60s
  → attempt recorded as "lost", XADD task:failed (error_type TaskLost)
  → RetryWorker retries it (or the workflow fails when no retries are left)
```

## Configuration

### Worker Configuration

```python
@dataclass
class WorkerConfig:
    worker_type: str
    worker_id: str
    consumer_group: str          # default: "<worker_type>-group"
    max_concurrent: int = 10
    batch_size: int = 10
    block_timeout: int = 5000    # milliseconds
    heartbeat_interval: int = 30 # seconds
```

### Recovery Configuration

```python
class PendingRecoveryMixin:
    OWN_PENDING_INTERVAL = 30.0   # seconds between re-reads of the own PEL
    RECOVERY_INTERVAL = 30.0      # seconds between dead-consumer checks
    CLAIM_MIN_IDLE_MS = 60_000    # only claim messages idle at least this long
    MAX_DELIVERIES = 5            # after this many deliveries -> dead letter queue
    PENDING_BATCH = 100           # messages per XREADGROUP/XPENDING page
```

These are class constants, not configuration file settings. The registry entry
TTL is `HEARTBEAT_TTL = 60` seconds (`core/worker_registry.py`); the lost-task
grace period is `LOST_GRACE_SECONDS = 60` (`workers/reconciliation_worker.py`).

### Retry Configuration

Retries are configured per task with `retry:` in the workflow definition (see
above and [retry_mechanism.md](retry_mechanism.md)). Without `retry:` a task gets
2 retries (exponential backoff with jitter, 1 s base delay, 30 s maximum).

## Implementation Details

### Consumer Groups

All workers of the same type share a consumer group:

```python
# Multiple TaskExecutionWorkers in same group
task_execution-0 ─┐
task_execution-1 ─┼─→ "task_execution-group"
task_execution-2 ─┘
```

Redis delivers each message to one consumer of the group.

### Pending Entries List (PEL)

When a worker reads a message with XREADGROUP:
1. Message immediately becomes "pending" for that worker
2. Message stays pending until ACK'd
3. Other workers of the group do not receive it with `">"`
4. XCLAIM can transfer ownership once the owner is dead

### Worker Registry

Every heartbeat (30 s) refreshes the worker's registry entry
`{shard:0}:worker:registry:<worker_type>:<worker_id>` (60 s TTL) and its score
in the index `{shard:0}:workers:alive` (sorted set: registry key -> time of the
last heartbeat). The **registry entry is the source of truth**: a worker is
alive exactly while its entry exists. The index only makes "which workers are
alive?" cheap (no keyspace SCAN); before claiming a consumer's messages, a worker
not found in the index is checked against its registry entry, so a lost index
entry never gets a live worker's messages claimed.

### Dead Letter Queue

A message delivered more than `MAX_DELIVERIES` (5) times is a poison message: it
is copied to the dead letter stream and ACKed so it stops blocking:

```python
async def _emit_to_dead_letter_queue(self, stream: str, msg_id: str, data: Any, error: str):
    await self.redis.xadd(
        b"dead_letter:tasks",
        {
            b"original_stream": stream.encode(),
            b"message_id": msg_id.encode(),
            b"workflow_id": workflow_id.encode(),
            b"task_id": task_id.encode(),
            b"error": error.encode(),          # e.g. "Gave up after 5 deliveries"
            b"failed_at": datetime.utcnow().isoformat().encode(),
            b"worker_id": self.config.worker_id.encode(),
            b"original_data": data_str.encode()
        }
    )
```

## Monitoring

### Health Checks

`gleitzeit serve` supervises the worker processes and restarts crashed ones.
Live workers are listed by the API (`GET /system/workers`, with the API token)
and by `gleitzeit worker list`; both read the worker registry.

Each worker also writes metrics on its heartbeat to
`{shard:0}:worker:metrics:<worker_id>` (`processed`, `failed`, `last_heartbeat`, ...).

### Recovery Events

Recovery is logged by the workers (logger `gleitzeit.workers.pending_recovery`):
re-processed own pending messages, messages claimed from dead consumers, and
messages moved to the dead letter queue. Lost task attempts appear as attempts
with status `lost` and as task failures with `error_type: TaskLost`.

### Monitoring Queries

Check pending messages:
```bash
# Count pending messages per stream
redis-cli XPENDING "{shard:0}:task:ready" task_execution-group

# Get detailed pending list
redis-cli XPENDING "{shard:0}:task:ready" task_execution-group IDLE 60000 - + 100
```

Check dead letter queue:
```bash
# Read recent DLQ entries
redis-cli XRANGE dead_letter:tasks - + COUNT 10
```

Check workers:
```bash
# Live workers (registry index)
redis-cli ZRANGE "{shard:0}:workers:alive" 0 -1 WITHSCORES

# Worker metrics
redis-cli HGETALL "{shard:0}:worker:metrics:task_execution-0"
```

## Troubleshooting

### Common Issues

#### Messages Stuck as Pending

**Symptom**: Messages remain pending indefinitely
**Cause**: The owning worker is still registered as alive (e.g. its process hangs
but keeps heartbeating), or no other worker of the group is running
**Solution**:
- Check the owner in `XPENDING` and whether it is in `{shard:0}:workers:alive`
- Restart or stop the worker (`POST /system/workers/{id}/restart` / `.../stop`, or `gleitzeit worker stop`)
- A stopped worker's messages are claimed after its registry entry expired (60 s) and they were idle for 60 s

#### Task Keeps Retrying / Never Retries

**Symptom**: A task is retried more or less often than expected
**Cause**: Only transient errors are retried; the number of retries comes from the task's `retry:`
**Solution**:
- Check the task's `retry:` (`max_attempts` / `max_retries`)
- Check the task's `error`/`retry_decision` fields: `skip` means the error was not retryable

#### Task "Running" Forever

**Symptom**: A task stays `running`
**Cause**: Its worker died after taking the message, or its result was lost
**Solution**:
- Wait: the ReconciliationWorker reports it as lost after `timeout` + 60 s
- Ensure the ReconciliationWorker is running

#### Messages Not Being Processed

**Symptom**: Messages exist in stream but workers don't process them
**Cause**: No worker of that type is running for the shard, or the consumer group was created/moved past the messages
**Diagnosis**:
```bash
# Check the consumer group
redis-cli XINFO GROUPS "{shard:0}:workflow:load"

# last-delivered-id vs. the stream's last entry; "lag" = undelivered messages
```

#### Workers Not Processing Their Own Pending

**Symptom**: Worker doesn't recover its own pending messages after restart
**Cause**: The worker was restarted with a different `worker_id` (consumer name)
**Solution**:
- Keep worker ids stable (as `gleitzeit serve` does)
- Otherwise the old consumer's messages are claimed once it counts as dead (Level 4)

### Manual Recovery

Force claim stuck messages:
```python
# Emergency manual claim
async def manual_claim(redis, stream, group, new_owner, min_idle=60000):
    pending = await redis.execute_command(
        b"XPENDING", stream, group, b"IDLE", str(min_idle), b"-", b"+", b"1000"
    )

    message_ids = [msg[0] for msg in pending]

    if message_ids:
        await redis.execute_command(
            b"XCLAIM", stream, group, new_owner,
            str(min_idle), *message_ids
        )
```

The claimed messages are processed when `new_owner` (a running worker's id)
drains its own pending messages.

### Debug Logging

Enable detailed recovery logging:
```python
import logging
logging.getLogger("gleitzeit.workers.pending_recovery").setLevel(logging.DEBUG)
logging.getLogger("gleitzeit.workers.base").setLevel(logging.DEBUG)
```

## Best Practices

1. **Set appropriate task timeouts**:
   - A task's `timeout` also decides when a lost attempt is detected (`timeout` + 60 s)

2. **Configure retries for transient failures**:
   - Use `retry:` on tasks that call external services
   - Exponential backoff (the default) for network errors and HTTP 5xx

3. **Monitor**:
   - Track pending queue depth
   - Alert on DLQ growth
   - Watch for lost task attempts

4. **Test failure scenarios**:
   - Kill workers during processing
   - Simulate network partitions
   - Test with high failure rates

## Summary

The Gleitzeit recovery system provides failure handling at several levels:

- **No message loss**: un-ACKed messages are re-processed by their worker or claimed from dead workers
- **Automatic recovery**: no manual intervention needed for crashes and transient errors
- **Lost attempts detected**: tasks never hang a workflow forever
- **Observable**: logs, the dead letter queue and task attempts show what happened

Every message is eventually processed successfully, moved to the dead letter
queue after 5 deliveries, or - for tasks - marked as permanently failed after
exhausting retries (or at once for non-transient errors).
