# Logs

Gleitzeit has three kinds of records, each where it scales:

| | What | Where | Kept |
|---|---|---|---|
| **A run's events** | what happened in a run: tasks started, completed, failed, signals, commits | the run's event stream, on the run's shard ([events](events.md)) | with the run, archived with it |
| **Log lines** | what the workers report: errors, warnings, info, debug | Redis streams, on the shard of the line's run (below) | a window: hours to days |
| **Process log files** | each process's own output | `./logs/<process>_<start>.log` on its machine | rotated, the last starts |

## Log lines in Redis

A line is written on **one** shard: a run's line on the run's shard, a line
without a run on a shard picked by the process that writes it.

```
{shard:N}:logs:<level>          one stream per shard and level: debug, info, warning, error (+ critical)
{shard:N}:logs:run:<run id>     a run's own lines, every level
```

- **Nothing is central.** No global index and no shard every line writes to,
  so the log volume spreads over the shards like the runs do. In a Redis
  Cluster it spreads over the nodes. Both streams of a line are written by
  one script, in one hash slot.
- **The global view is assembled when read.** `GET /system/logs` (and the
  UI's logs page) reads the newest lines of every shard and merges them by
  time. The same goes for errors, a component's lines and a time range. A
  run's lines (`GET /system/logs/workflow/{id}`, a task's logs) come from its
  own stream.
- **Bounded.** Every write trims its stream to the level's retention and to
  its share of the level's cap (`logging.ttl.<level>`,
  `logging.max_entries.<level>`; [configuration](../configuration.md)). A
  run's stream holds its last 2,000 lines and is deleted with the run. The
  defaults keep debug 6 hours, info 48 hours, warning 7 days and error 30
  days, at most about 350,000 lines.
- **Counting** all lines of a level is cheap (the streams' lengths). Counting
  with a filter (a run, a component, a time range) reads the window.

What gets logged at which level: a task's start and completion, and the
dependents it released, are **debug** lines. The run's events record them
already, in more detail. Other debug lines are sampled (one in ten).

Since 0.5.3. Until 0.5.2 each line was two keys plus three index entries,
with the indexes and the metadata on shard 0. Every log line of every
machine wrote to shard 0 three times, and the indexes were never trimmed: a
day of benchmarks left 970,000 keys. Those keys expire by themselves, or
`gleitzeit clean --old-redis-logs` removes them now.

## Longer, or more: Loki

Redis is the window for the UI and the API. To keep logs longer or search
them at scale, export them: `logging.loki.enabled: true` starts an exporter
that reads every shard's streams through a consumer group (`loki`).

- **Position:** Redis keeps the exporter's position, so a restart neither
  loses lines nor sends them twice.
- **Acknowledgement:** a line is acknowledged only after Loki accepted it,
  and a failed push is sent again.
- **Failover:** a new leader (exporters elect one) takes over what the
  previous one read but did not acknowledge.

A line trimmed before it was exported (the exporter was down longer than the
retention) is lost to Loki, and the exporter says so in its log.

## Process log files

Each process's output goes to `./logs/<process>_<start time>.log`
(`logging.file_logging_enabled`).

- **Rotation:** a file is rotated at 10 MB into `.log.1` ... `.log.3`
  (`file_max_bytes`, `file_backups`).
- **Pruning:** at a start, only the files of the process's last 5 starts are
  kept (`file_keep`).
- **Reading:** `gleitzeit logs` shows them, and `gleitzeit clean --logs`
  removes them.
