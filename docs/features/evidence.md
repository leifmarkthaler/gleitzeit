# The evidence seal

When a run has finished, Gleitzeit **seals** what it did: every task's input,
result, error, attempts and files - by their digests - under one hash. A
later change to any of it is detected, and named. Together with the run's
history (what should run, a hash chain since 0.3) the seal covers what did
run.

Nothing to configure: every run is sealed when it has finished and settled.

## What is sealed

One record per task - digests, no values:

| | |
|---|---|
| node | the task as it ran - type, method, parameters as written - by its address among the objects of the run's history (seal schema 2, since 0.5.7) |
| status, result, error | the result by its digest (a large value by its blob digest) |
| input | the input fingerprint - the parameters as the handler was given them and the files it read - **as recorded when the attempt ran**, and as reconstructed from the run's records |
| files | written and read, by name and SHA-256 |
| attempts | every attempt's record (worker, times, status, error) |
| reuse | `reused_from`, `reused_via`, `replay_decision` of a replay |

and one for the run: its final status and result, its lineage (a replay of
what, from which version), its checks, its times. A changed run outcome is
found even when every task's record is intact.

The records are canonical JSON (RFC 8785); their **Merkle root** (RFC 6962,
as in Certificate Transparency) and the history's head are sealed together:

```
seal = sha256(JCS {seal_schema, canonicalization, hash, merkle, run, version,
                   previous, finish_generation, retrospective, graph_head,
                   evidence_root, tasks, sealed_at})
```

The rules are inside the hash - a seal made now can be verified in years, by
any implementation of the two RFCs.

## When

- **When the run has finished and settled** - its final status written,
  every task final and every attempt closed (a run that failed fast can have
  siblings still writing their results; a task cancelled while it ran has its
  attempt closed when its handler stops; the seal waits for them).
- **A resumed run** (retry) is sealed again when it finishes again: seal 2
  names seal 1 - the seals of a run form a chain. Before a sealed run is
  reopened, its sealed state is kept in the archive as a snapshot, so the
  earlier seal stays checkable; if that cannot be stored, the retry is
  refused (409).
- **Runs finished before 0.5.5** (and runs that had not settled in time) are
  sealed by the archive worker, marked `retrospective`: unchanged since then,
  not since they ended.

## Anchored in the archive

A seal kept only in Redis proves little against someone who can change Redis.
Each seal is written to the archive (`seals/<run>/<version>.json`, written
once, read back) - its state goes `pending` → `sealed` → `anchored`. A check
sets `verified` or `mismatch`.

The archive is only as write-once as its storage: a filesystem or an
unprotected S3 bucket can be rewritten by whoever administers it. For real
immutability use **S3 Object Lock** (compliance mode) or an equivalent store.

## Verifying

```
GET /workflows/{id}/history?verify=true            # the graph's history and the evidence
GET /workflows/{id}/history?verify=true&deep=true  # also re-hash every value and file
```

`evidence` in the answer:

- `chain_verified` - every seal's hash, version and `previous`; the archive's
  copies (`anchored`); a seal the archive has but the run no longer has - its
  seals deleted, all or the latest - is found;
- `verified`, `changed` - the run's current records recomputed against the
  latest seal: which tasks (or the run's own record) no longer match. The
  records are recomputed from what is stored, not from a copy a process
  holds. Also a `problem`: the run's history no longer ends where the seal
  says (commits dropped), a task's definition is not one of the history's
  objects (changed beside the history), an earlier seal no longer matches its
  snapshot. A seal is checked with the records of its own schema - seals made
  before 0.5.7 (schema 1, without the node) verify as they were made;
- `inputs_differ` - tasks whose input recorded at execution differs from the
  one reconstructed from the records (a dependency's result changed since);
  the input is reconstructed under the input rules the seal names (below);
- `earlier` - each earlier seal against its snapshot (`no snapshot` for runs
  reopened before 0.5.5, or without an archive);
- `deep` - the standard check takes a value by the digest its record names;
  deep reads every blob and file and re-hashes it: a value changed in storage
  under its old address is found too.

The History tab of a run shows the outcome; the report names the seal.
Archived runs verify from their manifest - the same check.

A run whose seals were deleted is **never sealed again** - a new seal would
replace the evidence. When the archive holds a seal the run lacks, or a
different one under the same version, the run is marked `mismatch` with the
reason (`evidence_problem`) and logged once.

### Input rules and earlier records

A seal names the input-fingerprint rules its records were computed with
(`input_fingerprint` in the seal's rules). The seal check recognises one
format, the current one (`gleitzeit-input-fingerprint/3`); a seal that names
no format - made by 0.5.9 or earlier - or any other format, an unknown later
one included, is checked under the earlier rules. Earlier seals therefore
verify as they were made; nothing is promised for seals of later formats.

A **large value reference** has a reserved shape (`blobs.is_ref`): a mapping
whose `$blob` is a digest `sha256:` followed by 64 lowercase hex digits and
that has a `run` key; any further keys (`size`, ...) are ignored. Only that
shape stands for its content by its digest. The shape says nothing about
where the mapping came from: any task result or parameter of that shape is
compared as a reference.

The two rule sets differ only for mappings that are not such a reference:

- a mapping with a `$blob` key: the earlier rules reduced it to that key alone
  and left out everything beside it; the current rules compare it in full;
- a key made of one or more `$` followed by `blob` (`$blob`, `$$blob`,
  `$$$blob`, ...): the current rules add one `$` to it, so a literal mapping
  can never look like a reference - also when no `$blob` key is present,
  e.g. a mapping with only a `$$blob` key.

An input with neither has the same fingerprint under both rule sets; an input
with either gets the current format.

One narrow limit remains. The [offline decision check](../patterns/model_decision.md#offline-check)
recomputes a model step's input fingerprint under the current rules. A
structured decision recorded before this change whose model input contains
such a mapping or key - for example a JSON schema declaring a property named
`$blob` - can therefore be reported `inconsistent` ("given another input")
although its seal still verifies. Nothing is migrated and no record is
rewritten; the check does not fall back to the earlier rules, and replay stays
strict: such a model step is not reused, and a protected one is refused. To
inspect an affected record, work on a copy - an exported or archived manifest
- and check it with the original build or commit that produced it and its own
reader (its `decisions.check` and `GET /workflows/{id}/history?verify=true`).
Structured decisions came after v0.5.9, so that is the build the record was
made with, not a release. What the earlier comparison did not see is the
content beside the `$blob` key: compare those values in the copy directly.

**A run leaves Redis only sealed and verified (deep).** If its evidence does
not match its seal, it is not archived: it stays in Redis, marked `mismatch`
and logged as an error.

## Only declared inputs are evidence

The seal covers what Gleitzeit recorded: parameters and the files given with
`files:` / `images:`. A file a task opens by its own path, or a page it
fetches, is not recorded and is no evidence. `replay: always` keeps such a
task from being reused wrongly in a replay - it does not make that input
auditable. **Every input that matters for a result should be a declared
input.**

## Not in the seal

Signatures (who sealed), external timestamps and sealing while a run runs -
see [guarantees](../guarantees.md). Design record:
[decisions/evidence.md](../decisions/evidence.md).
