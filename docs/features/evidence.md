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
(`input_fingerprint` in the seal's rules). A seal without them - made by
0.5.9 or earlier - is checked under the earlier rules, so earlier seals
verify as they were made. The rules differ only for a mapping with a `$blob`
key that is not a genuine large value reference: the earlier rules reduced it
to that key alone and left out everything beside it; the current rules
compare it in full. Every other input has the same fingerprint under both.

One narrow limit remains. The [offline decision check](../patterns/model_decision.md#offline-check)
recomputes a model step's input fingerprint under the current rules. A
structured decision recorded before this change whose model input contains
such a literal `$blob` mapping - for example a JSON schema declaring a
property named `$blob` - can therefore be reported `inconsistent` ("given
another input") although its seal still verifies. Nothing is migrated and no
record is rewritten; the check does not fall back to the earlier rules, and
replay stays strict: such a model step is not reused, and a protected one is
refused. To inspect an affected record, work on a copy - an exported or
archived manifest - and check it with the release that produced it and its
own reader (`decisions.check` and `GET /workflows/{id}/history?verify=true`
of that release). What the earlier comparison did not see is the content
beside the `$blob` key: compare those values in the copy directly.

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
