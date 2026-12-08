# Monitoring Redis

Everything Gleitzeit knows lives in Redis: the runs, their queues, the logs.
The Redis monitor watches it. It is on by default (`redis.monitoring.enabled`);
`serve` starts one on every machine, and one of them works (a leader is
elected).

## What it looks at

Every 30 seconds (`interval_seconds`), in about 25 ms:

| | |
|---|---|
| **Redis** | reachable; latency (a PING's round trip); memory used, peak, limit (`maxmemory`) and eviction policy, fragmentation; keys evicted and expired; connections refused; clients; commands per second; persistence (the last save and its status, the append-only file); the slow log's length |
| **The queues** | every work stream of every shard, per consumer group: the **lag** (entries waiting for a worker), the **pending** entries (delivered, not acknowledged) and the age of the **oldest pending** one |

The queues tell you most:

- **A growing lag:** the workers do not keep up, or none is running.
- **An old pending entry:** a worker took it and has not finished; it may be
  stuck.

You see both before a run stalls.

## Conditions, in the logs

When something needs attention, the monitor writes a log line (component
`redis`): once when it starts or changes level, and once when it ends ("Back
to normal: ..."), not every 30 seconds. They appear in the UI's logs and go
to Loki ([logs](logs.md)).

| Condition | Level | When |
|---|---|---|
| memory | WARNING / ERROR | over 80 % / 95 % of `maxmemory`, or no limit set and more than 2 GB used (Redis can take the machine's memory and swap) |
| eviction policy | WARNING | a `maxmemory-policy` other than `noeviction`: Redis would delete keys when full, and runs and queued tasks would be lost |
| evictions | ERROR | Redis evicted keys since the last look |
| latency | WARNING | a PING takes over 100 ms |
| persistence | ERROR | Redis's last save or append-only write failed |
| refused connections | WARNING | Redis refused connections (`maxclients`) since the last look |
| lag | WARNING | more than 1,000 entries of a queue wait for a worker |
| pending | WARNING | an entry was delivered more than 30 minutes ago and is not acknowledged |

Thresholds: `redis.monitoring.limits` ([configuration](../configuration.md)).

**Redis unreachable:** nothing can be written to Redis while it is gone. The
monitor says so in its own log file (once). When Redis is back it records
the outage there: "Redis was unreachable for 45 s (since ...)". Workers and
waiting clients ride out such an outage ([recovery](recovery.md)).

## Where to see it

- **UI:** System, then Storage, then **Redis health**: active conditions,
  latency and throughput, the queues now, and charts of memory, waiting
  entries and latency over the kept samples (`keep_hours`, 48).
- **API:** `GET /system/redis` (now, conditions, history) and
  `GET /system/queues` ([api](../api.md)).
- **Prometheus:** `GET /metrics`, in text format.
  - `gleitzeit_redis_*`: up, latency, memory, keys, clients, evictions, persistence.
  - `gleitzeit_queue_{lag,pending,oldest_pending_seconds,length}`, per stream and group.
  - `gleitzeit_runs{status}`, `gleitzeit_workers{type}`, `gleitzeit_logs{level}`.
  - `gleitzeit_redis_conditions{level}`.

  Scrape it with the API token (`X-API-Key`).

For Redis's own internals (per-command statistics, replication, keyspace
details), run the standard
[redis_exporter](https://github.com/oliver006/redis_exporter) beside it.
Gleitzeit's monitor covers what only Gleitzeit knows: its queues, and what
Redis's state means for its runs.
