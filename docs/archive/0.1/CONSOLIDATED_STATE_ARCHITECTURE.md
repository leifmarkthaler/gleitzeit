# Gleitzeit Consolidated State Architecture

> Introduced in 0.0.7; updated for 0.0.8. The "Previous Architecture" and "Implementation Changes" sections describe the 0.0.7 migration and are kept for history.

## Overview

This document describes the consolidated state storage architecture implemented to resolve state fragmentation issues in Gleitzeit. The consolidation reduces complexity, improves consistency, and ensures workflow status is always available.

## Previous Architecture (Fragmented)

Previously, workflow state was fragmented across three Redis keys:

1. **`workflow:state:{id}`** - Initial submission metadata
2. **`workflow:data:{id}`** - Workflow definition AND runtime status
3. **`workflow:status:{id}`** - Task counts but NO status field until completion

This caused the "unknown" status issue where the API couldn't find the status field.

## New Consolidated Architecture

The consolidated architecture uses only two Redis keys:

### 1. `workflow:state:{id}` - All Runtime State

Contains all workflow runtime state and metrics in a single hash:

```redis
{
  # Identification
  "workflow_id": "uuid",
  "name": "Workflow Name",
  "description": "Workflow description",
  "version": "1.0.0",

  # Status Fields
  "status": "submitted|loaded|running|waiting|scheduled|completed|completed_with_skips|failed|cancelled",
  "submitted_at": "ISO timestamp",
  "started_at": "ISO timestamp",
  "loaded_at": "ISO timestamp",
  "completed_at": "ISO timestamp",
  "failed_at": "ISO timestamp (validation failure only)",
  "cancelled_at": "ISO timestamp (cancelled only)",

  # Task Metrics (live updated)
  "total_tasks": "10",
  "completed_tasks": "5",
  "failed_tasks": "0",
  "skipped_tasks": "0",
  "blocked_tasks": "0",
  "pending_tasks": "3",
  "running_tasks": "2",
  "waiting_tasks": "0",      # signal tasks
  "scheduled_tasks": "0",    # timer tasks

  # Tracking
  "worker_id": "worker-uuid",          # DependencyWorker that started the run
  "stream_message_id": "...",          # workflow:load entry written at submit

  # Error Info (if failed)
  "error": "Error message if validation failed",

  # Replays only (see ../../features/replay.md)
  "replay_of": "original workflow id",
  "replay_from_task": "...",
  "replay_of_task": "...",
  "replay_definition_changed": "0|1",
  "reused_tasks": "N"
}
```

### 2. `workflow:data:{id}` - Workflow Definition Only

Contains only the workflow definition (kept separate due to size):

```redis
{
  "workflow": "{JSON workflow definition}"
}
```

The stored definition is the one produced by the WorkflowLoader: each task has an internal UUID as `id`, the name you wrote as `key` (and `name`), its `params`, and `dependencies` (from `depends_on`) as internal ids. Per-task keys and task sets use the internal ids; results are exposed to other tasks under the task names (`inputs["fetch"]`, `${fetch.field}`).

## State Transitions

### Phase 1: Submission (API)
```python
# One transaction together with the workflow:load stream entry
workflow:state:{id} = {
  "workflow_id": id,
  "status": "submitted",
  "submitted_at": timestamp
}
workflow:state:{id} += {"stream_message_id": message_id}
```

### Phase 2: Loading (WorkflowLoader)
```python
# Updates state
workflow:state:{id} += {
  "status": "loaded",
  "loaded_at": timestamp,
  "name": name,
  "description": desc,
  "version": version
}

# Stores definition
workflow:data:{id} = {
  "workflow": workflow_json
}
```

If validation fails, the loader instead sets `status: "failed"`, `error`, `failed_at`, `total_tasks: 0` and the run is marked finished.

### Phase 3: Running (DependencyWorker)
```python
workflow:state:{id} += {
  "status": "running",      # or "waiting" (only signal tasks ready) / "scheduled" (only timers)
  "started_at": timestamp,
  "total_tasks": N,
  "completed_tasks": 0,     # in a replay: the number of reused tasks
  "running_tasks": M,
  "pending_tasks": N-M,
  # ... other counts
}
```

### Phase 4: Task Execution Updates
```python
# On task completion
HINCRBY workflow:state:{id} completed_tasks 1
HINCRBY workflow:state:{id} running_tasks -1

# On task failure (for good: retries exhausted or not retryable)
HINCRBY workflow:state:{id} failed_tasks 1
HINCRBY workflow:state:{id} running_tasks -1
# Hard-fail policy: the workflow fails at once, tasks that never started are
# set to "blocked", and blocked_tasks is updated

# On a skipped/blocked task (validation outcome): skipped_tasks / blocked_tasks
# are incremented for it and every task downstream of it
```

### Phase 5: Completion
```python
workflow:state:{id} += {
  "status": "completed|completed_with_skips|failed",
  "completed_at": timestamp,   # latest completed_at of its tasks
  "completed_tasks": ..., "skipped_tasks": ..., "blocked_tasks": ..., "failed_tasks": ...,
  "running_tasks": 0,
  "pending_tasks": 0
}
```

Cancellation (`POST /workflows/{id}/cancel`) sets `status: "cancelled"`, `cancelled_at` and `cancelled_reason`.

### Resume and archive

- **Resume** (`POST /workflows/{id}/retry`, `POST /tasks/{id}/retry`): a failed run is continued in place - its status goes back to `running`, `completed_at` is removed, `failed_tasks`/`blocked_tasks` are recomputed, and a `workflow:resumed` event is stored.
- **Archive**: a finished run stays in Redis for `archive.keep_in_redis_days` (completed 7, failed/cancelled 30 by default). The archive worker then writes it to the archive as a manifest and removes all of its keys - including `workflow:state` and `workflow:data` - from Redis. The API reads archived runs from the archive. See [features/archive.md](../../features/archive.md).

## Benefits of Consolidation

### 1. Single Source of Truth
- All runtime state in one location
- No synchronization issues between keys
- Status always available

### 2. Atomic Updates
- Single key updates are atomic
- No race conditions between state updates
- Consistent view of workflow state

### 3. Simplified API Queries
- Single Redis call for all state
- No need to check multiple keys
- Reduced latency

### 4. Better Monitoring
- All metrics in one place
- Easy to track workflow progress
- Simple health checks

## Implementation Changes

### DependencyWorker Changes

**Before:**
```python
# Created workflow:status without status field
await redis.hset("workflow:status:{id}", {
    "total_tasks": N,
    "completed_tasks": 0
    # NO status field!
})
```

**After:**
```python
# Creates consolidated state with status
await redis.hset("workflow:state:{id}", {
    "status": "running",  # Always included
    "total_tasks": N,
    "completed_tasks": 0,
    "running_tasks": M,
    # ... all fields
})
```

### API Changes

**Before:**
```python
# Had to check workflow:status (often missing status)
state = await redis.hgetall("workflow:status:{id}")
status = state.get("status", "unknown")  # Often "unknown"
```

**After:**
```python
# Single source with guaranteed status
state = await redis.hgetall("workflow:state:{id}")
status = state.get("status", "unknown")  # Always has value
```

## Migration Notes

### Backward Compatibility
- The API reads only `workflow:state`; a legacy `workflow:status` key is not used for status (it is removed with the run when it is archived or deleted)
- 0.0.7 data is picked up by 0.0.8; the indexes are backfilled on first start

### Performance Impact
- Reduced Redis calls (1 instead of 2-3)
- Smaller memory footprint (fewer keys)
- Faster API responses

## Redis Key Reference

### Per-Workflow Keys
```
{shard:X}:workflow:state:{workflow_id}    # All runtime state
{shard:X}:workflow:data:{workflow_id}     # Workflow definition
{shard:X}:workflow:dependency:graph:{id}  # Task dependencies (internal task ids)
{shard:X}:workflow:tasks:completed:{id}   # Completed task set
{shard:X}:workflow:tasks:failed:{id}      # Failed task set
{shard:X}:workflow:tasks:running:{id}     # Dispatched/running task set
{shard:X}:workflow:tasks:blocked:{id}     # Blocked task set
{shard:X}:workflow:tasks:skipped:{id}     # Skipped task set
{shard:X}:workflow:tasks:cancelled:{id}   # Cancelled task set
{shard:X}:workflow:blobs:{id}             # Large values of this run (blob digests)
{shard:X}:workflow:replay:{id}            # Replay plan (replays only)
{shard:X}:workflow:replays:{id}           # Replays of this run
{shard:X}:events:{id}                     # Workflow events
```

### Per-Task Keys
```
{shard:X}:task:status:{task_id}     # Task execution state (internal task id;
                                    # shard taken from the workflow id)
{shard:X}:task:attempts:{task_id}   # Attempts of the task
```

### Streams (Event-Driven)
```
{shard:X}:workflow:load        # Workflow submissions
{shard:X}:workflow:submitted   # Validated workflows
{shard:X}:task:ready           # Tasks ready for execution
{shard:X}:task:completed       # Completed tasks
{shard:X}:task:failed          # Failed task attempts (to the RetryWorker)
{shard:X}:task:permanently_failed  # Tasks that failed for good
{shard:X}:task:cancelled       # Cancelled tasks
{shard:X}:workflow:completed   # Completed workflows
{shard:X}:workflow:cancelled   # Cancelled workflows
{shard:X}:workflow:resume      # Resume requests (retry of a failed run)
```

## Testing

The consolidation has been tested with:
1. Unit test verifying state transitions
2. API read/write operations
3. Task execution flow
4. Workflow completion scenarios

Test file: `old_needs_check/test_state_consolidation.py` (not part of the maintained test suite)

## Monitoring Queries

### Check Workflow Status
```redis
HGET {shard:X}:workflow:state:{workflow_id} status
```

### Get Full Workflow State
```redis
HGETALL {shard:X}:workflow:state:{workflow_id}
```

### Monitor Progress
```redis
HMGET {shard:X}:workflow:state:{workflow_id} \
      completed_tasks running_tasks pending_tasks failed_tasks
```

## Conclusion

The consolidated state architecture eliminates the fragmentation that caused the workflow status display issue. By maintaining all runtime state in a single `workflow:state` key, the system ensures consistency, improves performance, and simplifies the codebase. The status field is now always present and correctly updated throughout the workflow lifecycle.