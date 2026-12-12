"""Claiming a run id (0.5.9): an id that was ever used is never used again.

A used id is always visible in at least one of its lifecycle records, each
created (and read back) before its predecessor is removed:

    Redis (the run's state; after the archival commit its tombstone)
      -> archive pointer (archived/<id>.json; earlier archives: runs/<id>.json)
      -> retired marker (core/retired_ids.py, when archive retention drops the run)

A claim of a chosen id reads them in that order - a record removed while it
reads has a successor that is visible already - and ends with an atomic
create-if-absent of the state in Redis. A run that went through its whole life
(created, finished, archived, purged) between the reads and the create would
not be seen by them; the archive is read once more after the create, and such
a claim is given back. Generated ids (UUIDs) are claimed by the create alone.
"""

from typing import Optional

from .sharding import default_sharding


class DuplicateWorkflowId(Exception):
    pass


# Give an id back that this claim created and nothing else wrote to yet.
_RELEASE_CLAIM = """
if redis.call('HLEN', KEYS[1]) == 1 and redis.call('HGET', KEYS[1], 'workflow_id') == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


async def _in_archive(archive, workflow_id: str, step=None) -> bool:
    """The pointer (or an earlier manifest), then the retired marker - in that
    order: retention creates the marker before it removes the pointer."""
    from . import retired_ids
    if archive is None:
        return False
    if await archive.is_archived(workflow_id):
        return True
    if step is not None:
        await step("pointer")
    return await retired_ids.is_retired(archive, workflow_id)


async def claim(redis, workflow_id: str, chosen: bool, archive=None, between=None, step=None) -> None:
    """Claim `workflow_id` for a new run: its state exists from now on (field
    workflow_id only). DuplicateWorkflowId if it was ever used; RetiredKeysUnavailable
    (retired_ids) if a chosen id cannot be checked. Tests: `between` runs
    between the reads and the create, `step(name)` after each read."""
    from .run_index import archived_index_key
    state = default_sharding.get_workflow_key("state", workflow_id).encode()
    if chosen:
        if await redis.exists(state):                                        # 1. Redis
            raise DuplicateWorkflowId(workflow_id)
        if await redis.zscore(archived_index_key(default_sharding.get_shard(workflow_id)),
                              workflow_id.encode()) is not None:
            raise DuplicateWorkflowId(workflow_id)
        if step is not None:
            await step("redis")
        if await _in_archive(archive, workflow_id, step):                    # 2. pointer, 3. retired
            raise DuplicateWorkflowId(workflow_id)
    if between is not None:
        await between()
    if not await redis.hsetnx(state, b"workflow_id", workflow_id.encode()):  # atomic create-if-absent
        raise DuplicateWorkflowId(workflow_id)
    if chosen and await _in_archive(archive, workflow_id):
        await redis.eval(_RELEASE_CLAIM, 1, state, workflow_id)
        raise DuplicateWorkflowId(workflow_id)


def get_claim_archive() -> Optional[object]:
    """The archive used for claims - the configured one (None: archiving off)."""
    from .archive import get_archive
    try:
        return get_archive()
    except Exception:
        return None
