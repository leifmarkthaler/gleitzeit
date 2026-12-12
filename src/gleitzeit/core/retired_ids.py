"""Run ids that were used and must never be used again (0.5.9).

A run id names a run for good: in exports, replays (`replay_of`), papers.
While a run is in Redis its state holds the id; once archived its archive
pointer does; when archive retention removes the pointer
(`archive.keep_in_archive_days`), a **retired marker** takes over first - so
there is no moment in which a used id is free.

A marker stores a keyed digest of the id (HMAC-SHA256), not the id: a chosen id
can identify someone (`patient-4711-ct`). This is pseudonymisation, not
anonymisation - whoever holds the key can test candidate ids against the
markers.

Keys: `archive.retired_id_keys` (default ~/.gleitzeit/retired-id-keys.json,
mode 0600), created when the first marker is written. Rotation adds a key and
keeps the old ones - markers made with an old key are checked with it (the
plain ids are gone, nothing can be re-keyed). Without the key of a key id the
archive has markers for, a chosen run id cannot be checked and is refused
(fail closed); generated ids need no check. In a deployment with several
machines every API process needs the same file.

Removing a marker (`gleitzeit retired remove`) makes the id usable again: an
old export naming it could then be confused with a new run. Each removal is
recorded in the archive under audit/retired-removed/.
"""

import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

DOMAIN = b"gleitzeit:retired-run-id:v1\x00"
KEYS_PREFIX = "retired/keys/"          # one object per key id that has markers


class RetiredKeysUnavailable(RuntimeError):
    """The archive has markers made with a key this process does not have."""


def keys_path(settings: Optional[Dict[str, Any]] = None) -> Path:
    path = os.environ.get("GLEITZEIT_RETIRED_ID_KEYS") or (settings or {}).get("retired_id_keys") \
        or "~/.gleitzeit/retired-id-keys.json"
    return Path(os.path.expanduser(path))


def load_keys(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    path = keys_path(settings)
    if not path.exists():
        return {"current": None, "keys": {}}
    return json.loads(path.read_text())


def _save(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def rotate_key(settings: Optional[Dict[str, Any]] = None) -> str:
    """Add a new key and make it current; old keys stay. Returns its id."""
    path = keys_path(settings)
    data = load_keys(settings)
    key_id = f"k{len(data['keys']) + 1}"
    while key_id in data["keys"]:
        key_id = f"k{secrets.token_hex(2)}"
    data["keys"][key_id] = {"secret": secrets.token_hex(32), "created": _now()}
    data["current"] = key_id
    _save(path, data)
    return key_id


def current_key(settings: Optional[Dict[str, Any]] = None):
    data = load_keys(settings)
    if not data.get("current"):
        rotate_key(settings)
        data = load_keys(settings)
    return data["current"], bytes.fromhex(data["keys"][data["current"]]["secret"])


def _digest(secret: bytes, workflow_id: str) -> str:
    return hmac.new(secret, DOMAIN + workflow_id.encode(), hashlib.sha256).hexdigest()


def marker_object(key_id: str, digest: str) -> str:
    return f"retired/{key_id}/{digest}.json"


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


async def retire(archive, workflow_id: str, archived_at: Optional[str] = None,
                 manifest: Optional[str] = None) -> str:
    """Write the id's marker (create-only) and read it back - before the archive
    pointer may be removed. `manifest`: the run's manifest digest (0.5.9 keeps
    a retired run's content - this is how an administrator still finds it).
    Returns the marker's object name."""
    key_id, secret = current_key(archive.settings)
    name = marker_object(key_id, _digest(secret, workflow_id))
    await archive.store.create(f"{KEYS_PREFIX}{key_id}", b"")
    await archive.store.create(name, json.dumps({"retired_at": _now(), "archived_at": archived_at,
                                                 "manifest": manifest}).encode())
    if not await archive.store.exists(name):
        raise RuntimeError("retired marker does not read back")
    return name


async def is_retired(archive, workflow_id: str) -> bool:
    """The id has a marker - with any key the archive has markers for.
    RetiredKeysUnavailable if one of those keys is missing here."""
    used = [k[len(KEYS_PREFIX):] for k in await archive.store.list(KEYS_PREFIX)]
    if not used:
        return False
    keys = load_keys(archive.settings)["keys"]
    missing = [k for k in used if k not in keys]
    if missing:
        raise RetiredKeysUnavailable(f"retired run-id key(s) {', '.join(missing)} are not in "
                                     f"{keys_path(archive.settings)} - chosen run ids cannot be checked")
    for key_id in used:
        if await archive.store.exists(marker_object(key_id, _digest(bytes.fromhex(keys[key_id]["secret"]),
                                                                       workflow_id))):
            return True
    return False


async def marker(archive, workflow_id: str) -> Optional[Dict[str, Any]]:
    """The retired run's marker (retired_at, archived_at, manifest digest) - or
    None. For an administrator: a retired run's content stays in the archive
    (no physical deletion in 0.5.9); its manifest is `manifests/sha256/<hex>.json`
    by this digest, or `runs/<id>.json` for a run archived before 0.5.9."""
    used = [k[len(KEYS_PREFIX):] for k in await archive.store.list(KEYS_PREFIX)]
    keys = load_keys(archive.settings)["keys"]
    for key_id in used:
        if key_id not in keys:
            raise RetiredKeysUnavailable(f"retired run-id key {key_id} is not available")
        data = await archive.store.get(marker_object(key_id, _digest(bytes.fromhex(keys[key_id]["secret"]),
                                                                    workflow_id)))
        if data is not None:
            return json.loads(data or b"{}")
    return None


async def remove(archive, workflow_id: str, reason: str, actor: str = "") -> int:
    """An administrator's decision: the id becomes usable again. Recorded."""
    used = [k[len(KEYS_PREFIX):] for k in await archive.store.list(KEYS_PREFIX)]
    keys = load_keys(archive.settings)["keys"]
    removed = 0
    for key_id in used:
        if key_id not in keys:
            raise RetiredKeysUnavailable(f"retired run-id key {key_id} is not available")
        digest = _digest(bytes.fromhex(keys[key_id]["secret"]), workflow_id)
        name = marker_object(key_id, digest)
        if await archive.store.exists(name):
            await archive.store.create(f"audit/retired-removed/{_now()}-{key_id}-{digest[:16]}.json", json.dumps(
                {"key_id": key_id, "digest": digest, "removed_at": _now(), "reason": reason,
                 "actor": actor or os.environ.get("USER", "")}).encode())
            await archive.store.delete(name)
            removed += 1
    return removed
