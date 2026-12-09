# Design: exporting a run as W3C PROV and RO-Crate

Status: **built** (0.5.5). User documentation: [features/export.md](../features/export.md).

## Principle

Gleitzeit keeps its own records and its own report
([reports.md](reports.md)) - they are the source of truth and stay as they
are. **PROV is reconstructed from them**: an export, computed from a run's
manifest (live or archived) and its report, the same way the report and the
diff are. Nothing new is recorded for it, nothing in the engine changed, and
an export can be made for any run that exists - including runs from before
the export existed.

## Why

- **Interoperability**: W3C PROV is the standard vocabulary for provenance;
  tools, triple stores and archives read it.
- **Research**: workflow systems used in science publish runs as **Workflow
  Run RO-Crate** - the *Provenance Run Crate* profile 0.6
  (`https://w3id.org/ro/wfrun/provenance/0.6`, on RO-Crate 1.3) describes each
  step's execution. A Gleitzeit run - an experiment, an agentic workflow in
  a paper - can be deposited in a research repository and read the same way.
- **Comparison**: Gleitzeit's records (inputs as received, the history,
  replay lineage, the seal) become visible in a shared vocabulary.

## 1. Source and writers

`core/export.prov_graph` turns a manifest - live, read consistently as the
diff's `snapshot`, or archived - into a **neutral graph** (entities,
activities, agents, relations). Writers:

- **PROV-JSON**, written by Gleitzeit itself - no dependency, the default.
- **PROV-N, PROV-JSON-LD, PROV-O (Turtle)** through the `prov` package
  (`pip install 'gleitzeit[prov]'`), loaded only for them.
- **RO-Crate** (`core/crate.py`): a zip with `ro-crate-metadata.json`, the
  PROV document (`provenance.json`), the report (Markdown and JSON), the
  definition (`workflow.json`), a README - and, under `full` / `redacted`,
  the results and the files the run wrote.

**Deterministic**: the same manifest, profile and key give the same bytes -
sorted, no export time inside; live and archived alike. The crate's only
export-specific field is its date (`datePublished`); its zip entries have
fixed times.

## 2. The mapping

**Two kinds of identifiers, kept apart:**

- **Instances** under `urn:gleitzeit:run:` - `<run>`,
  `<run>.task-<task id>.attempt-<n>`, its outputs `...attempt-<n>.result` and
  `...attempt-<n>.file-<n>`, history versions `<run>.version-<n>`, seals
  `<run>.seal-<v>`.
- **Vocabulary**: Gleitzeit's own terms under
  **`https://w3id.org/gleitzeit/ns#`** (`gz:`) - a permanent identifier,
  independent of any deployment or domain.

*Built differently from the draft:* identifiers use the **task id** (a UUID),
not the task's name. No name of a task or file is ever part of an
identifier, in any profile - so pseudonyms are only needed in attributes -
and map items' `[n]` (not allowed in PROV identifiers) never appear.

**Content identity is not provenance identity.** A result is an entity of the
attempt that produced it; its content is a second entity
(`urn:gleitzeit:value:<digest>`), which the result `specializationOf`. Two
runs producing the same value: two results, one content. Files likewise
(`urn:gleitzeit:file:<digest>`).

| Gleitzeit record | PROV | Provenance Run Crate |
|---|---|---|
| the run | activity `gz:Run` (start, end, status) | the workflow's `CreateAction` |
| the definition as submitted (v0) | entity `prov:Plan` (its commit address); the run `wasAssociatedWith` the engine with that plan | `ComputationalWorkflow` (`workflow.json`), its tasks `HowToStep`s |
| a history version | entity `gz:GraphVersion`, `wasDerivedFrom` its parent (`prov:Revision`); an addition `wasAttributedTo` its author, `gz:checked false` | - (in the PROV document) |
| an attempt | activity `gz:Attempt`, `wasInformedBy` the run; times, status; error (text in `full`, its kind in `metadata`) | `CreateAction` (instrument: the handler); the task's execution a `ControlAction` (instrument: its step) |
| the engine, workers, models | `prov:SoftwareAgent`s; an attempt `wasAssociatedWith` its worker and model | `SoftwareApplication`s; the engine's `OrganizeAction` |
| a result | entity `gz:Result` of its attempt (`gz:final` for the successful one), `wasGeneratedBy` it, `specializationOf` its content | `PropertyValue` in the `CreateAction`'s `result` |
| what an attempt consumed | `used` the results its handler **received** (core/fingerprint.py: a Python task all dependencies, another handler those its parameters reference) and the files it read; its result `wasDerivedFrom` them. A declared dependency not received: `wasInfluencedBy` (`gz:DeclaredDependency`), not `used` | the `CreateAction`'s `object` (files read) |
| files written | entities `gz:File` (name, size, type), `specializationOf` their content | `File`s in the crate (`files/<task id>/<name>`) |
| the run's result (`result:`) | entity `gz:RunResult`, `wasDerivedFrom` the results it is made of | the run's `result` |
| a replay | its run `wasInformedBy` the original run; `gz:replayOf`, `gz:fromVersion` | `isBasedOn` the original run |
| a reused result | **the original's result entity**, `wasGeneratedBy` the original's attempt (named from the original's records; `gz:unknown` if they are gone); `gz:reusedBy` the replay | - |
| a seal | entity `gz:EvidenceSeal` - seal, Merkle root, graph head, rules | - |

Reused vs computed again is visible by construction: a reused result is an
entity generated in another run; a result computed again is a new entity,
possibly with the same content.

*Not built:* a `prov:Bundle` per run (one document is one run), and
`gz:historyVerified` - the export does not verify; the history and the seal
are verified by `GET .../history?verify=true`, and the seals are in the
export.

## 3. Integrity, identity, missing evidence

- PROV has no integrity of its own. The export carries Gleitzeit's: values
  and files by SHA-256 (keyed in `metadata`), the history's commit
  addresses, the **evidence seals** ([evidence.md](evidence.md)). What that
  proves and what not is in [guarantees](../guarantees.md).
- **Missing historical evidence is marked, not reconstructed**: a run from
  before attempts were recorded exports `gz:unknown` there - no `used`
  relation is inferred from what the definition declared.
- **Agent identity**: a commit's author is the name its caller gave, not a
  checked identity (until users and groups, 0.6.0) - `gz:checked false`.
- What the input fingerprint does not see (package versions, a model's
  version at its provider, inputs a task fetched itself) is not in the export
  either - the crate's description says so.

## 4. Privacy: export profiles

Identifiers alone are not anonymous: names, definitions, prompts, error
messages and the report can carry sensitive text, and the hash of a
predictable value (a yes/no finding) can be guessed. **The report and the
definition in a crate follow the export's profile.**

| Profile | Contains | Not |
|---|---|---|
| `metadata` (default) | the structure: runs, attempts, statuses, times, relations, task types; names of tasks, files, runs, workers and authors as **keyed pseudonyms** (map items keep their position, `p3f1x2[2]`); digests **keyed** (HMAC) | values, file contents, parameters, prompts, the definition's content, error texts (their kind only), names |
| `redacted` | `full` under rules - values, error texts, names, the definition, the report, text files | what the rules hide; binary files unless kept |
| `full` | everything recorded; plain SHA-256 digests | - |

The profile is recorded in the export (`gz:exportProfile`); `full` is never
the default.

**The key**: a fresh random key per export by default - the pseudonyms and
keyed digests of two exports cannot be matched. *Narrowed after review:* the
exports themselves can be linked - run and task ids, times and the graph's
shape are the same; the key hides names and content, not which run it is.
A key of one's own (`--key-file`, at least 16 bytes; over the API only
in a POST body, never in a URL) makes pseudonyms and digests equal across
exports, to compare the runs of one experiment. No installation-wide key.

**A digest of content the export does not show in the clear is keyed**
(added after review): a plain SHA-256 of a predictable content can be found
by trying - a record number from a small range, a yes/no, a definition whose
redacted part is the only unknown. In `metadata` every digest is keyed; in
`redacted` a changed value's or file's recorded digest, a withheld file's,
the commit addresses, the history head (also in the crate's report) and the
input fingerprints. Only `full` has plain digests. The key's holder can check
them against the records.

**Redaction** (`core/redaction.py`): rules as YAML or JSON - `fields` (values
replaced, by key name or dotted path, glob-style), `remove_fields`,
`patterns` (regular expressions on every text, names included),
`withhold_files`, `keep_binary_files`. Decided while building:

- A **binary file is withheld** unless the rules keep it - what the rules
  cannot read is not shipped.
- A field rule matches keys of values; text in code or a prompt is only
  reached by a pattern (documented, and the tests show it).
- Rules are checked before anything is exported: unknown keys or a broken
  pattern are an error, never an empty redaction.
- **The rules are not exported** - they can name what they hide; their
  digest is (`gz:rulesDigest`), with counts of what was changed.

**Redaction does not pretend to be the original.** A changed value or file is
its own entity with `gz:recordedDigest` (what Gleitzeit recorded, keyed -
checkable with the key against the archive and the seal), `gz:exportedDigest` and `gz:transformed`;
it `wasDerivedFrom` the recorded content and `wasGeneratedBy` a `gz:Redaction`
activity of the export. The result still specialises the recorded content -
integrity claims refer to it, never to transformed content. A withheld file
keeps its recorded digest, marked `gz:withheld`.

## 5. Interfaces

```bash
gleitzeit export RUN --format prov-json|prov-n|prov-jsonld|prov-o|ro-crate \
                     --profile metadata|full|redacted [--redaction rules.yaml] \
                     [--key-file KEY] [--license URL] [--validate] [-o FILE]
gleitzeit prov validate document.provn
```

`GET /workflows/{id}/export?format=...&profile=...` (not `redacted`);
`POST /workflows/{id}/export` with `key`, `redaction`, `license` in the body;
`client.export_run(...)`; download links in the UI's Report tab. Live and
archived runs alike.

**The crate's licence** is the depositor's decision about their data, not
Gleitzeit's: `--license` sets it; without it the crate says "Not specified -
the depositor sets the terms" (RO-Crate requires a licence; Gleitzeit does
not choose one).

## 6. Validation

| Check | What | Where |
|---|---|---|
| `prov` round trip | every format reads back | tests |
| RO-Crate | `roc-validator` 0.14, Provenance Run Crate 0.6, required checks - `metadata`, `full` and `redacted` crates | tests |
| PROV-CONSTRAINTS | ProvToolbox's validator - formal consistency | tests, and on request |
| invariants | the cases in section 8 | tests |

**Formal validation** (built differently from the draft): ProvToolbox's
validation library (MIT) behind a small command line of our own, in a local
container built from `tools/prov-validator` (Java 21, ProvToolbox from Maven
Central, pinned). Not a `-prov` variant of the Gleitzeit image - ProvToolbox
has no validation command line to install, and a separate image keeps Java
out of everything else.

- **Only when asked** (`--validate`, `gleitzeit prov validate`): an ordinary
  export never starts Java. Gleitzeit itself needs no Java.
- Run with `docker run --network none --read-only`, an argument list (no
  shell), a timeout, the document mounted read-only.
- **Four outcomes, never mixed up**, each with its exit code: `valid` (0),
  `invalid` (1, with findings: strict cycles in the event ordering, failed
  merges, type overlaps, malformed statements), `unavailable` (2 - no
  Docker or no image, with how to build it; never a weaker check instead),
  `error` (2 - a crash, a timeout, a verdict that contradicts its exit
  code).
- It checks **the exported document** - after its profile; for a crate, its
  `provenance.json`. PROV validity is not RO-Crate compliance; the two are
  checked separately.
- Valid PROV means a consistent document - not that it is authentic,
  private or reproducible; the output says so.
- The tests that need the image skip when it is not built.

## 7. Not in this design

- Importing PROV or crates - Gleitzeit's records stay the source.
- OpenLineage events (a later writer on the same graph).
- Signing exports - the content addresses, the hash chain and the seal are
  the integrity; signatures could follow with identities.
- Several runs as one crate (an experiment) - one crate per run.
- `publisher` and responsible `agent` in the crate (RO-Crate recommends
  them): Gleitzeit knows no responsible person before identities (0.6.0).

## 8. Acceptance tests (tests/test_export_e2e.py, test_prov_validation.py, test_redaction.py)

- `metadata`: no task name, file name, run name, worker, value or text in the
  PROV document or anywhere in the crate - the report included; digests
  keyed; equal under one key across two exports, different under two fresh
  keys.
- Two runs with the same value: two results, one content; a replay: the
  reused results are the original's entities, and the replay refers to its
  original run.
- A retried task: each attempt its own activity; the final one has the
  result.
- Files written and read: entities, `used` by the reader, in the full crate
  linked from the attempts that wrote and read them.
- The same run gives the same bytes, live and archived.
- Every format round-trips through `prov`.
- Crates of every profile pass roc-validator's required checks.
- Exports of original runs, replays, map items and retries are valid
  PROV-CONSTRAINTS - in `metadata` and `full`; a deliberately inconsistent
  document is `invalid`, an unreadable one `error`, a missing image
  `unavailable`.
- `redacted`: fields by name and path, patterns (also in names and code),
  removed fields, text and JSON files redacted, binary and withheld files
  not in the crate; a changed value has both digests, `gz:transformed`, is
  derived from the recorded content and generated by the redaction; the
  result still specialises the recorded content; the rules are not in the
  export, their digest is; bad rules are refused; nothing the rules name is
  anywhere in the crate.
