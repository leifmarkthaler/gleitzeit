"""How durable is the Redis that Gleitzeit uses?

All live state - runs, tasks, results, attempts (and later the run graph's
commits) - is in Redis; its persistence is Gleitzeit's durability guarantee.
`gleitzeit serve` reports it at start (docs/decisions/control-flow.md,
"Persistence").
"""

from typing import Tuple

OK, NOTE, WARN, UNKNOWN = "ok", "note", "warn", "unknown"


def _value(config: dict, name: str) -> str:
    value = config.get(name, config.get(name.encode(), b""))
    return value.decode() if isinstance(value, bytes) else str(value or "")


def describe(client) -> Tuple[str, str]:
    """(level, message) for a synchronous redis client."""
    try:
        config = {**client.config_get("appendonly"), **client.config_get("save")}
    except Exception as e:                      # managed Redis often disables CONFIG
        return UNKNOWN, f"Redis persistence could not be checked ({e.__class__.__name__}) - make sure it persists to disk"
    return classify(_value(config, "appendonly"), _value(config, "save"))


def classify(appendonly: str, save: str) -> Tuple[str, str]:
    if appendonly.strip().lower() == "yes":
        return OK, "Redis persistence: append-only file (appendonly yes)"
    if save.strip():
        return NOTE, ("Redis persistence: snapshots only (save " + save.strip() + ") - a crash can lose "
                      "the live state since the last snapshot. Recommended: appendonly yes")
    return WARN, ("Redis persists nothing (appendonly no, no save rules) - a Redis restart loses all "
                  "runs, tasks and results. Set appendonly yes (redis.conf or CONFIG SET appendonly yes)")
