# Exporting a run as W3C PROV

A run as **W3C PROV** - the standard vocabulary for provenance - so other
tools, triple stores and archives can read what it did. The export is
**reconstructed from the run's own records** (the same ones the report and
the diff read); nothing extra is recorded, and any run can be exported, live
or archived, also one from before the export existed.

```bash
gleitzeit export workflow-41c0... > run.prov.json                  # PROV-JSON, the default profile
gleitzeit export workflow-41c0... --format prov-n --profile full -o run.provn
gleitzeit export workflow-41c0... --key-file experiment.key -o run.json
gleitzeit export workflow-41c0... --format ro-crate --license https://spdx.org/licenses/CC-BY-4.0
```

In the web UI: the run's **Report** tab has download links (PROV-JSON and RO-Crate in the default
profile, the RO-Crate with everything). `GET /workflows/{id}/export?format=...&profile=...` - with a key of your own:
`POST /workflows/{id}/export` (`{"format", "profile", "key": <base64>}`; a key
never goes into a URL). In Python: `await client.export_run(id, format=..., profile=..., key=...)`.

| Format | |
|---|---|
| `prov-json` | PROV-JSON (W3C member submission) - no extra package |
| `prov-n` | PROV-N, the human-readable notation |
| `prov-jsonld` | PROV-JSON-LD |
| `prov-o` | PROV-O as Turtle (RDF) |

| `ro-crate` | a **Workflow Run RO-Crate** - see below |

`prov-n`, `prov-jsonld` and `prov-o` need `pip install 'gleitzeit[prov]'`.

## As a Workflow Run RO-Crate

For research repositories (WorkflowHub, Zenodo, ...): the run as a crate
following the **Provenance Run Crate** profile 0.6 (RO-Crate 1.3) - the way
Nextflow, Snakemake and other workflow systems publish runs. A zip with
`ro-crate-metadata.json`, the PROV document, the report (Markdown and JSON),
the workflow definition and a `README.md` - all under the same profile and
key: in `metadata` the definition file holds only the structure and the
report no texts or values; in `full` also the files the run wrote
(`files/<task id>/<name>`), linked from the attempts that wrote and read them.

The definition is the `ComputationalWorkflow` (its tasks `HowToStep`s, the
handlers the tools), every attempt a `CreateAction`, every task's execution a
`ControlAction`, the run an `OrganizeAction` of Gleitzeit. Checked in the test
suite with `roc-validator` against the profile's required checks, for both
profiles.

**A license is your decision**: RO-Crate requires one, Gleitzeit does not
choose it for your data - without `--license` the crate says "Not specified -
the depositor sets the terms".

## Profiles - what leaves the installation

| Profile | Contains | Not |
|---|---|---|
| `metadata` (default) | the structure: the run, every attempt, statuses, times, what used what; task types; **names as pseudonyms** (tasks, files, workers, authors - map items keep their position: `p3f1x2[2]`); **digests keyed** (HMAC) | values, file contents, file and task names, parameters, prompts, error texts (only their kind) |
| `redacted` | `full` under your rules - values, error texts, names, the definition, the report, text files | what the rules hide; binary files unless kept |
| `full` | everything recorded: names, small values (`gz:valueJson`), error texts, plain SHA-256 digests | - |

Identifiers never contain a name - they are built from the task's id. A
predictable value (a yes/no finding) cannot be guessed from a keyed digest.

**Run ids and the seal are keyed outside `full`** (since 0.5.8). A run id you
chose (`patient-4711-ct`) is replaced by a keyed pseudonym (`run-...`)
everywhere in `metadata` and `redacted` - the run's identifiers, its replay
relations (`gz:replayOf`, `gz:reusedBy`), the crate's name, identifier and
README, the reports, the download's file name - and inside other text where
it stands on its own or joined by `_` / `-` (`<id>_scan.png`); free text is
best effort (an id written differently is not found). The same run gets the same
pseudonym wherever it is named, also from another run's export under the same
key. The seal and the evidence root are exported as `gz:sealPseudonym` and
`gz:evidenceRootPseudonym`: HMACs under the export key, one per kind. They
are **not** roots to verify against - with the key and the seal you can show
that an export corresponds to a sealed run, nothing more; verifying the run's
evidence needs the run itself (or a `full` export). The key is never part of
the export.

**Pseudonymous is not anonymous.** The pseudonyms hide names, ids and
content; the structure stays - the number of tasks, their types and order,
the times, durations and statuses, which may be enough to tell whose run it
is to someone who knows the context. Treat a `metadata` or `redacted` export
as personal data where the run's subject is a person.

**The key.** By default a fresh key per export: the pseudonyms and keyed
digests of two exports differ, and cannot be matched to each other. **The
exports themselves can still be linked** - the run's and tasks' ids, the
times and the graph's shape are the same in both; the key hides names and
content, not which run it is.
With `--key-file` (your own key, at least 16 bytes) pseudonyms and digests are
the same in every export under that key - to compare the runs of one
experiment. There is no installation-wide key.

**A digest of anything the export does not show in the clear is keyed** -
in `metadata` all of them; in `redacted` a changed value's or file's recorded
digest, a withheld file's, the definition's commit addresses and its address
in the crate's report, the history's head and the input fingerprints. A plain SHA-256 of a predictable content -
a record number from a small range, a yes/no finding, a definition whose
redacted part is the only unknown - can be found by trying. Only `full`,
which shows everything, has plain digests. Whoever holds the key can check a
keyed digest against the records: keep it (`--key-file`) if you will need
to.

## Redacted

```
gleitzeit export workflow-41c0... --profile redacted --redaction rules.yaml --format ro-crate
```

```yaml
fields: [mrn, "*.birth_date", "patient.address"]   # their values replaced
remove_fields: [notes]                             # left out
patterns:                                          # regular expressions, in every text
  - pattern: '\b\d{2}\.\d{2}\.\d{4}\b'
    replace: "[DATE]"
  - pattern: 'MRN-\d+'                             # default: the replacement
replacement: "[REDACTED]"
withhold_files: ["*.dcm"]                          # never exported
keep_binary_files: ["*.png"]                       # binary files are withheld otherwise
```

- A **field** rule matches a key of a value - by its name or its dotted
  path (`patient.address`; `*` and `?` as in file globs), case-insensitively
  (`mrn` matches `MRN`): in results, the definition, the report, JSON files,
  JSON Lines files, the columns of a CSV file with a header, and JSON written
  as text inside a value (a model's answer `{"mrn": ...}`). Keys themselves
  are never changed - a key that is itself sensitive needs `remove_fields`. A path is counted from the
  value's own root - a task's result, the definition, a JSON file - also in
  the crate's `report.json` / `report.md`, where the run's result and the
  definition sit inside the report. A result too large to show in the report
  in full is redacted before its preview is cut.
- A **pattern** applies to every text: values, numbers (as their text -
  `1234567890` matches `\b\d{10}\b`), error texts, the definition's code and
  prompts, the report, text files, and the names of tasks, files, runs,
  workers and authors. Error texts and check texts get the patterns only. **Text in code or a prompt is only
  reached by a pattern** - a field rule matches keys, not what a program
  writes.
- **Files:** a text file (UTF-8) gets the patterns; a JSON or JSON Lines
  file also the field rules, a CSV file with a header its columns by name. A binary file (an image, a PDF) is withheld unless
  `keep_binary_files` names it - what the rules cannot read is not shipped.

**Redaction does not pretend to be the original.** A changed value or file is
its own entity, with `gz:recordedDigest` (what Gleitzeit recorded, keyed -
checkable with the key against the archive and the [seal](evidence.md)) and
`gz:exportedDigest` (what is in the export), `gz:transformed`; it was derived
from the recorded content and generated by a `gz:Redaction` activity. The
result still specialises its recorded content - integrity claims refer to
that. A withheld file keeps its recorded digest, marked `gz:withheld`.

The rules themselves are not exported - they can name what they hide. Their
digest is (`gz:rulesDigest`), keyed with the export key like the seal (a
plain digest let whoever guesses the rules - a list of names - confirm the
guess), with counts of what was changed. With the key and the rules file you
can show which rules an export was made with. Rules are
checked before anything is exported: unknown keys or a broken pattern are an
error, not an empty redaction. Over the API: `POST .../export` with
`redaction` in the body.

Redaction is as good as its rules: test them on a run before an export
leaves the house - `gleitzeit export ... --profile redacted` and read it.

## What the document says

- the run (`gz:Run`), its plan (the definition as submitted, `prov:Plan`, the
  run's association with Gleitzeit *had plan* it) and the history's versions
  (revisions; tasks added while it ran are attributed to the name their
  caller gave - `gz:checked false`, not a verified identity);
- **every attempt** of every task (`gz:Attempt`, informed by the run, with
  its worker and model), its status and times; the result entity only for
  the attempt that produced it (`gz:final`);
- **what each attempt used** - the results its handler actually received (a
  Python task gets every dependency's; another handler only the ones it
  references) and the files it read; a dependency it did not receive is
  only `gz:DeclaredDependency`; its result *was derived from* what it used;
- **content is not provenance**: a result *specialises* its content (a value
  or file by digest) - two runs producing the same value have two results
  and one content; a replay's **reused** result is the original run's result
  entity itself, with the attempt that produced it;
- the files written, the run's result, and the **evidence seals**
  ([evidence.md](evidence.md)) - seal, Merkle root, the rules (`full`; keyed
  pseudonyms otherwise, see above).

Missing records are said, not invented: a run from before attempts were
recorded has `gz:unknown` there, and nothing is inferred from what its
definition declared.

The same run, profile and key give the same bytes - live or archived.
Gleitzeit's own terms are in the namespace `https://w3id.org/gleitzeit/ns#` -
defined in [vocabulary.md](../vocabulary.md).

## Formal validation (PROV-CONSTRAINTS)

Only when asked - an ordinary export never starts Java:

```
gleitzeit export workflow-41c0... --validate -o run.json   # export, then check
gleitzeit prov validate run.provn                         # check a document
```

The check is ProvToolbox's validator (MIT, by the authors of PROV) in a
local container - no Java on the machine, no network (`--network none`),
nothing sent anywhere. Build the image once, from a source checkout:

```
docker build -t gleitzeit-prov-validator tools/prov-validator
```

Four outcomes, never mixed up - and the exit code says which:

| outcome | exit | |
|---|---|---|
| `valid` | 0 | consistent PROV: event ordering, uniqueness, impossibility and type constraints hold |
| `invalid` | 1 | with the validator's findings |
| `unavailable` | 2 | no Docker or no image - said, with how to get it; never a weaker check instead |
| `error` | 2 | the validator failed or timed out |

What is checked is the exported document - after its profile. For an
RO-Crate, its `provenance.json`. Valid PROV means a consistent document -
not that it is authentic (that is the [seal](evidence.md)), private or
reproducible. Gleitzeit's own tests check every kind of run - replays,
retries, map items, files - this way.


Design record: [decisions/export.md](../decisions/export.md).
