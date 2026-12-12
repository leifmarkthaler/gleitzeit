"""What an operator should know about the archive (0.5.9): shown at `gleitzeit
serve` startup and by `gleitzeit doctor`.

- Retention is logical retirement, not erasure: with `keep_in_archive_days`
  set, a run is hidden and refused - its content stays in the archive.
- The storage's support for create-only writes, which the archive protocol
  needs: verified on the filesystem and RustFS 1.0.6, unsupported on Garage
  v1.1.0 and v2.1.0 (archiving refused - finished runs stay in Redis),
  unverified on AWS S3 and MinIO.
- The archive's size (it only grows in 0.5.9), runs kept in Redis because
  their archive was incomplete, and the last garbage-collection report.
"""

import json
import time
from typing import Any, Dict, List, Optional, Tuple

Finding = Tuple[str, str]           # (level: ok | note | warn | problem, message)

# the result of the last create-only probe, written by serve at startup and by
# the archive worker; `gleitzeit doctor` only reads it
STORE_CHECK = b"{shard:0}:archive:store_check"

BACKEND_STATES = {
    "filesystem": "verified",
    "RustFS 1.0.6": "verified",
    "Garage v1.1.0, v2.1.0": "unsupported - overwrites on a create-only write; archiving is refused",
    "AWS S3": "unverified",
    "MinIO": "unverified",
}

REDIS_MEMORY_GUIDANCE = (
    "Finished runs stay in Redis while archiving is refused: plan Redis memory for them "
    "(`gleitzeit doctor` and System -> Storage show used memory), set maxmemory with the "
    "noeviction policy, and keep persistence on - or move the archive to a verified storage "
    "(filesystem or RustFS 1.0.6).")


def retention_warning(settings: Dict[str, Any]) -> Optional[str]:
    days = float(settings.get("keep_in_archive_days") or 0)
    if not days:
        return None
    return (f"archive.keep_in_archive_days is {days:g}: runs archived longer ago are RETIRED - hidden from "
            "lists and refused by the API, replay and id reuse - but their content STAYS in the archive. "
            "This is not erasure (before 0.5.9 it deleted them). The archive keeps growing; erase "
            "content only by removing the storage itself. See docs/features/archive.md.")


def backend_finding(settings: Dict[str, Any], create_only: Optional[bool]) -> Finding:
    """The storage's state; `create_only` is the probe's result (None: not checked)."""
    if create_only is False:
        return ("problem", "The archive storage overwrites on a create-only write (e.g. Garage v1.1.0/v2.1.0): "
                           "unsupported - archiving runs is refused. " + REDIS_MEMORY_GUIDANCE)
    if settings.get("backend") != "s3":
        return ("ok", "Archive storage: filesystem (verified)")
    endpoint = (settings.get("s3") or {}).get("endpoint") or "AWS S3"
    checked = "create-only writes checked" if create_only else "create-only writes not checked yet"
    return ("note", f"Archive storage: S3 at {endpoint} ({checked}). Verified: RustFS 1.0.6; "
                    "unverified: AWS S3, MinIO; unsupported: Garage v1.1.0, v2.1.0.")


async def check_store(redis, archive) -> bool:
    """Probe the storage (one probe object, written and removed) and record the
    result for doctor. Used at serve startup and by the archive worker."""
    ok = await archive.verify_create_only()
    if redis is not None:
        await redis.hset(STORE_CHECK, mapping={"create_only": "1" if ok else "0", "at": str(time.time())})
    return ok


async def findings(redis, settings: Dict[str, Any], archive) -> List[Finding]:
    """Read-only: nothing in Redis or the archive is changed."""
    from .archive import GC_REPORT
    from .archive_protocol import ARCHIVE_PROBLEMS
    out: List[Finding] = []
    if not settings.get("enabled"):
        out.append(("note", "Archive disabled (archive.enabled: false): finished runs stay in Redis"))
    warning = retention_warning(settings)
    out.append(("warn", warning) if warning else
               ("ok", "Retention: none (keep_in_archive_days 0) - archived runs stay listed and retrievable"))
    record = await redis.hgetall(STORE_CHECK) if redis is not None else {}
    probed = record.get(b"create_only")
    out.append(backend_finding(settings, None if probed is None else probed == b"1"))
    if archive is not None:
        try:
            sizes = {name: await archive.store.stats(prefix) for name, prefix in
                     (("manifests", "manifests/"), ("blobs", "blobs/"), ("objects", "objects/"),
                      ("files", "files/"), ("pointers", "archived/"), ("retired", "retired/"))}
            total = sum(s["bytes"] for s in sizes.values())
            capped = any(s.get("capped") for s in sizes.values())
            parts = ", ".join(f"{n} {s['count']}" for n, s in sizes.items())
            out.append(("note", f"Archive size: {total / 1e6:.1f} MB{' (at least - counting capped)' if capped else ''} "
                                f"({parts}); it only grows - nothing is deleted from it in 0.5.9"))
        except Exception as e:
            out.append(("warn", f"Archive storage not readable: {e}"))
        try:
            report = await archive.store.get(GC_REPORT)
            if report:
                r = json.loads(report)
                u = r.get("unreferenced") or {}
                out.append(("note", "Last garbage-collection report: unreferenced " +
                            ", ".join(f"{k} {v}" for k, v in u.items()) + " (reported, not deleted)"))
        except Exception:
            pass
    if redis is not None:
        problems = sorted(m.decode() for m in await redis.smembers(ARCHIVE_PROBLEMS))
        if problems:
            from .archive_protocol import state_key
            for wf in problems[:20]:
                text = await redis.hget(state_key(wf), "archive_problem")
                out.append(("problem", f"Run {wf} kept in Redis - its archive is incomplete: "
                                       f"{(text or b'').decode()[:300]}"))
            if len(problems) > 20:
                out.append(("problem", f"... and {len(problems) - 20} more run(s) with an incomplete archive"))
        else:
            out.append(("ok", "No run is held back by an incomplete archive"))
        info = await redis.info("memory")
        used, peak = info.get("used_memory", 0), info.get("maxmemory", 0)
        out.append(("note", f"Redis memory: {used / 1e6:.1f} MB used"
                            + (f" of {peak / 1e6:.0f} MB maxmemory" if peak else " (no maxmemory set)")))
    return out
