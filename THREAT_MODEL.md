# Threat model (Gleitzeit 0.5.9)

What Gleitzeit protects, against whom, and where its protection ends. It
describes the code as it is; planned changes are named as such. Details and
tests are linked; [docs/guarantees.md](docs/guarantees.md) is the short form.

## What is protected

| Asset | Where | Protected for |
|---|---|---|
| Run records (state, tasks, attempts, results, files) | Redis while live, the archive after | integrity checkable after the run finished (evidence seal) |
| Run history (definition, commits) | Redis, backed up to the archive while it runs | integrity checkable (hash chain + archived ref) |
| Evidence seals | Redis and the archive (written once) | integrity; deletion of the latest seal detectable only against an independent copy |
| Archived runs | the archive (manifests by digest, create-only pointers) | not replaced, not deleted (0.5.9 deletes nothing from the archive); readable without Redis |
| Run ids | Redis, archive pointers, retired markers | never reused |
| The API | HTTP | access with one installation-wide token |
| Exports (PROV, RO-Crate) | files handed out | `metadata` / `redacted` profiles pseudonymise run ids and keyed digests |

## Trust boundaries

**Inside** - trusted completely:

- **Redis** and anything that can write to it. Whoever writes Redis can change
  live records before they are sealed, rewrite seals together with the run's
  record of them, or bypass the checks of Gleitzeit's scripts.
- **Workers** and the machines they run on. A worker holds the Redis
  credentials. Task code in `subprocess` mode runs as the worker's user and can
  read what the worker can read (its HOME, the API token file); use
  `container` mode for code you do not trust.
- **The archive's storage administrator.** A filesystem or an S3 bucket
  without object lock can be rewritten by whoever administers it.

**Outside** - not trusted:

- **API clients** - they need the token; requests are validated (identifiers,
  definitions, file paths, URLs of HTTP tasks against the configured policy).
- **Workflow definitions and task results** - treated as data: never
  evaluated as code by the engine, values with Gleitzeit's internal shapes
  (blob references) refused from task output.
- **Recipients of exports** - see the export profiles.

## Threats and what answers them

| Threat | Answer | Limits |
|---|---|---|
| A late or stale writer (a frozen worker, a retry, a timer, a signal) changes a run after it was archived, or recreates it | every run-scoped write checks in its own script that the run exists and is not archived (`core/run_guard.py`); results bound to their attempt (`execution_id`) | trusted code only; a writer that bypasses the scripts is inside the boundary |
| An archiver that lost its lease deletes a run it no longer owns, or replaces the archived manifest | fenced lease, one atomic commit, content-addressed manifests, create-only pointer, purge only after read-back ([archive](docs/features/archive.md#the-archive-protocol-059)) | single Redis primary; failover not covered |
| An archiver paused past its time commits anyway (its own clock says it is in time) | a hard deadline recorded from Redis' `TIME` at acquisition; the commit script refuses at or past it; renewal never extends it | Redis' clock is trusted |
| A run leaves Redis while content its manifest names is missing from the archive | before the purge every blob (re-hashed), history object, seal and file is checked; restored only when Redis holds exactly the committed content; otherwise the run stays in Redis, is logged and listed by `gleitzeit doctor` | the check reads the archive as it is at that moment |
| A run is resumed while it is being archived | resume and archival commit are atomic and exclusive; resume starts a new finish generation | - |
| Garbage collection deletes data of a run being archived, or a manifest just published | garbage collection deletes nothing in 0.5.9 - it reports (`gc/report.json`); a test fails if code that deletes archive content appears outside the allowed classes (`tests/test_archive_deletion_guard.py`) | the archive grows; compaction is future work |
| Retention is mistaken for erasure (personal data believed removed) | retention is documented and warned about (serve, `gleitzeit doctor`) as retirement: hidden and refused, content kept | nothing is erased; only removing the storage erases |
| A retired run is read, replayed or its id reused | the retired marker decides, also when the pointer survived; API, replay and claims refuse it; without the keys, access fails closed (503); administrators inspect with `gleitzeit retired show` | whoever reads the storage directly reads its content |
| An object store silently overwrites the archive's records | create-only checked against the store at startup; a store that overwrites is refused, warned about at startup and in `gleitzeit doctor` (verified: filesystem, RustFS 1.0.6; unsupported: Garage v1.1.0, v2.1.0; unverified: AWS S3, MinIO) | the check is once per process |
| A run id is reused (a new run mistaken for an old one in exports, replays) | claimed atomically after reading live state, pointer and retired marker in lifecycle order; retention creates the marker before it removes the pointer | administrative removal of a marker frees the id (recorded) |
| Records changed after the run finished | evidence seal (Merkle root over per-task records, bound to the history head), checked on request and before archiving; anchored in the archive | changes before sealing; consistent rewrite of records, seals and the archive copy |
| Seals deleted or cut back | noticed against the run's own record of its latest seal and against the archive | not against an attacker with Redis write access (see guarantees) |
| A path or id walks out of its folder (`../`) | run ids validated (`fullmatch`, ASCII, no control characters), archive object names checked, digests validated, file paths confined | - |
| Identifiers with a trailing newline, other scripts' digits | `fullmatch`, ASCII classes; an AST test keeps `$` + `.match()` out of the source | - |
| Secrets leak into logs, errors, exports | URLs masked (user, password, secret query parameters), redaction profiles, keyed digests in exports | free text written by tasks is not scanned |
| A request without the token | every route but health, docs and icons refuses (tested route by route) | one token for the installation - no users, no roles (0.6.0) |
| Cross-site actions in the web UI | login cookie, CSRF check of the origin | session cookie is not server-side yet (0.6.0) |
| Tests run against a developer's Redis or server | the suite refuses a Redis not designated for tests and has no default server address; the host's default addresses appear only where an allow-list justifies them (`tests/test_no_default_addresses.py`); `scripts/test_stack.sh` | - |
| A Lua script fails after some of its writes (Redis does not roll back) | scripts ordered so that the repeated operation completes them; failures injected after every write in tests (test-only, refused on an undesignated Redis) | the DependencyWorker's counters: not repaired (keys type-checked first) |

## Not in scope (0.5.9)

- Authentication of people and services, permissions, groups - planned for
  0.6.0 with Grundwerk; today one token stands for every caller, and `author` /
  `sender` are names the caller gives.
- Signatures on seals and trusted timestamps (who sealed, when at the latest) -
  designed, not implemented.
- Confidentiality of data at rest in Redis or the archive - use the storage's
  encryption.
- Denial of service by a token holder (large workflows are bounded, not
  prevented).
- Redis Sentinel / Cluster failover guarantees.

## Reporting a vulnerability

SECURITY.md (where to report privately, which versions are supported) follows
with the 0.5.9 release - its address and support policy are the maintainer's
to set. Until then, please do not open a public issue for a vulnerability;
contact the maintainer through the GitHub profile of the repository owner.
