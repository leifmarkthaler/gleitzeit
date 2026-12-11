# The Gleitzeit vocabulary

Namespace: **`https://w3id.org/gleitzeit/ns#`** (prefix `gz:`)

The terms Gleitzeit uses in its W3C PROV exports
([features/export.md](features/export.md)) beside PROV's own. Instances -
runs, attempts, results - are identified under `urn:gleitzeit:` (`run:`,
`value:`, `file:`, `agent:`), never under this namespace.

A term here keeps its meaning; a new meaning gets a new term.

## Types (`prov:type`)

| Term | Of | Meaning |
|---|---|---|
| `gz:Run` | activity | one run of a workflow |
| `gz:Attempt` | activity | one attempt to execute a task; a retried task has several |
| `gz:Redaction` | activity | the redaction of an export under the `redacted` profile - it generated every transformed value and file |
| `gz:GraphVersion` | entity | a version of a run's graph after the first: map items, loop rounds, tasks added at runtime (the first version is a `prov:Plan`) |
| `gz:Result` | entity | the result of an attempt - provenance identity; it is a `prov:specializationOf` its content |
| `gz:Value` | entity | a result's content, by its digest - content identity: two results with the same value share it |
| `gz:File` | entity | a file an attempt wrote |
| `gz:FileContent` | entity | a file's content, by its digest |
| `gz:RunResult` | entity | the run's result (the definition's `result:`) |
| `gz:EvidenceSeal` | entity | a seal of the run's records ([features/evidence.md](features/evidence.md)) |
| `gz:Export` | entity | the export itself: its profile and how its digests are made |
| `gz:DeclaredDependency` | influence | a dependency the definition declares but whose result the handler did not receive - not `prov:used` |

## The run and its history

| Term | Meaning |
|---|---|
| `gz:name` | a name - in the `metadata` profile a keyed pseudonym |
| `gz:status` | a run's, attempt's or task's status as Gleitzeit records it |
| `gz:replayOf` | the run this run replays |
| `gz:fromVersion` | the version of the original's graph a replay started from |
| `gz:version` | a graph version's number (0: as submitted) |
| `gz:commit` | a graph version's commit address in the run's history (keyed unless the profile is `full`) |
| `gz:cause` | why a graph version was made: `submitted`, `map`, `loop` (items or rounds made), `added` (tasks added at runtime) |
| `gz:time` | when a graph version was made |
| `gz:checked` | `false`: an author's name as its caller gave it, not a checked identity |
| `gz:role` | an agent's role (`worker`) |
| `gz:model` | the model an attempt used, as named in its parameters |

## Tasks, attempts, results

| Term | Meaning |
|---|---|
| `gz:task` | the task an attempt or result belongs to, by its key (map items `name[n]`, loop rounds `name#n`) |
| `gz:attempt` | the attempt's number; `gz:unknown` when not recorded |
| `gz:run` | the run an attempt belongs to (for attempts of another run, e.g. a reused result's) |
| `gz:protocol` | the handler that executed the attempt (`python/v1`, `llm/v1`, ...) |
| `gz:template` | the task a map item or loop round was made from |
| `gz:addedBy` | who added the task at runtime (unchecked) |
| `gz:error` | a failed attempt's error - its text, or only its kind in `metadata` |
| `gz:inputFingerprint` | the digest of what the attempt received: its resolved input and the files it read (keyed unless `full`) |
| `gz:final` | `true`: the result of the attempt that completed the task |
| `gz:reusedBy` | the replay that reused this result instead of computing it again |
| `gz:valueJson` | a small value itself, as JSON (`full`, `redacted`) |
| `gz:size` | a file's size in bytes |
| `gz:mime` | a file's media type |
| `gz:unknown` | a record that does not exist (a run from before it was recorded) - said, not inferred |

## The seal

| Term | Meaning |
|---|---|
| `gz:seal` | the seal's hash (`full` only) |
| `gz:evidenceRoot` | the Merkle root of the run's records (`full` only) |
| `gz:sealPseudonym` | `metadata`, `redacted`: the seal keyed with the export key - shows correspondence to whoever holds the key and the seal; not verifiable by itself |
| `gz:evidenceRootPseudonym` | `metadata`, `redacted`: the evidence root keyed with the export key - not a root to verify against |
| `gz:pseudonymised` | `true`: the seal's values are keyed pseudonyms, not the seal |
| `gz:graphHead` | the history's head the seal is bound to (keyed unless `full`) |
| `gz:sealedAt` | when the run was sealed |
| `gz:retrospective` | `true`: sealed after the fact (unchanged since then, not since the run ended) |
| `gz:sealSchema` | the seal's schema version |
| `gz:canonicalization` | how records are made canonical (RFC 8785) |
| `gz:merkle` | the Merkle tree's construction (RFC 6962) |

## The export and redaction

| Term | Meaning |
|---|---|
| `gz:exportProfile` | `metadata`, `redacted` or `full` |
| `gz:keyedDigests` | `true`: every digest is an HMAC under the export's key |
| `gz:rulesDigest` | the digest of the redaction rules, keyed with the export key - the rules themselves are not exported |
| `gz:transformed` | `true`: this content is not what was recorded - the redaction made it |
| `gz:recordedDigest` | the digest of what Gleitzeit recorded (keyed) - what integrity claims refer to |
| `gz:exportedDigest` | the digest of what is in the export |
| `gz:withheld` | `true`: this content is not in the export - only its keyed digest |
| `gz:valuesTransformed` | how many values the redaction changed |
| `gz:textsTransformed` | how many texts (names, error texts) it changed |
| `gz:filesTransformed` | how many files it changed |
| `gz:filesWithheld` | how many files it withheld |
