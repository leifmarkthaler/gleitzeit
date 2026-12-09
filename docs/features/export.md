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
```

`GET /workflows/{id}/export?format=...&profile=...` - with a key of your own:
`POST /workflows/{id}/export` (`{"format", "profile", "key": <base64>}`; a key
never goes into a URL). In Python: `await client.export_run(id, format=..., profile=..., key=...)`.

| Format | |
|---|---|
| `prov-json` | PROV-JSON (W3C member submission) - no extra package |
| `prov-n` | PROV-N, the human-readable notation |
| `prov-jsonld` | PROV-JSON-LD |
| `prov-o` | PROV-O as Turtle (RDF) |

The last three need `pip install 'gleitzeit[prov]'`.

## Profiles - what leaves the installation

| Profile | Contains | Not |
|---|---|---|
| `metadata` (default) | the structure: the run, every attempt, statuses, times, what used what; task types; **names as pseudonyms** (tasks, files, workers, authors - map items keep their position: `p3f1x2[2]`); **digests keyed** (HMAC) | values, file contents, file and task names, parameters, prompts, error texts (only their kind) |
| `full` | everything recorded: names, small values (`gz:valueJson`), error texts, plain SHA-256 digests | - |

Identifiers never contain a name - they are built from the task's id. A
predictable value (a yes/no finding) cannot be guessed from a keyed digest.

**The key.** By default a fresh key per export: two exports cannot be linked.
With `--key-file` (your own key, at least 16 bytes) pseudonyms and digests are
the same in every export under that key - to compare the runs of one
experiment. There is no installation-wide key.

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
  ([evidence.md](evidence.md)) - seal, Merkle root, the rules.

Missing records are said, not invented: a run from before attempts were
recorded has `gz:unknown` there, and nothing is inferred from what its
definition declared.

The same run, profile and key give the same bytes - live or archived.
Gleitzeit's own terms are in the namespace `https://w3id.org/gleitzeit/ns#`.

Coming: the run as a **Workflow Run RO-Crate** (for research repositories),
a `redacted` profile, and formal validation with ProvToolbox.
