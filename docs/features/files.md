# Files

What a task produces besides its result - a downloaded paper, a rendered
letter, an image, a table - becomes a **file of the run**: stored by its
content, recorded with the task, listed for the run, shown in the UI, and part
of the report.

## Writing files

Python, shell and HTTP tasks get an empty **output folder** for each attempt.
Whatever is in it when the task completed is kept:

```python
@gz.task
def render(letter):
    import os
    with open(os.path.join(output_dir, "letter.md"), "w") as f:    # `output_dir` in Python code
        f.write(letter)
    return "rendered"
```

```yaml partial
- name: scan
  type: shell
  params:
    command: sh
    args: ["-c", "convert page.tif \"$GLEITZEIT_OUTPUT_DIR/page.png\""]   # $GLEITZEIT_OUTPUT_DIR

- name: paper
  type: http
  params:
    url: "https://example.org/paper.xml"
    save_as: paper.xml          # the response is stored as a file, not put into the result
```

- **Python**: `output_dir` in the code, `GLEITZEIT_OUTPUT_DIR` in the
  environment; in container mode the folder is mounted (`/output`).
- **Shell**: `GLEITZEIT_OUTPUT_DIR` in the program's environment.
- **HTTP**: `save_as: name` stores the response body; the result says what
  was saved - `{file, size, content_type, status, url}`. Names may have folders
  (`papers/PMC1.xml`), not `..` or an absolute path.
- Subfolders are kept (`data/a.json`).
- Only what is in the output folder is kept - nothing else on the disk. Files
  of a failed attempt are not kept.

## Stored by content

Each file is stored once by its SHA-256 - however many runs or tasks have it -
in the archive's storage: a folder (`archive.path`, `files/sha256/...`) or an
S3-compatible store (RustFS, MinIO, AWS S3) - one place, also when archiving
runs is turned off (`archive.enabled: false`). A file above 200 MB is recorded
(name, size) but not stored.

**Several machines need S3.** A worker stores the files of its tasks where its
archive settings say: with a folder on a worker on another machine, they land
on that machine's disk, where the API cannot read them. Give every machine the
same S3 archive (`archive.backend: s3`, e.g. RustFS - the Docker install has
one). A task worker whose Redis is on another host but whose archive is a
local folder warns about this when it starts.

The task's state keeps the records: `{name, sha256, size, mime, stored}`. A
replay that reuses a task reuses its files too (they are references by hash);
an archived run keeps them in its manifest.

## Reading files

| | |
|---|---|
| `GET /files` | the files of the newest runs, newest first (`exclude_label=test` leaves out the test suite's) |
| `GET /workflows/{id}/files` | the run's files: task, name, `sha256`, size, type - `count`, `bytes` |
| `GET /files/{sha256}?name=...` | a file's bytes, typed by its name; `&download=true` to save it |
| the report (`files`, Markdown: *Files*) | every file with its task and hash |
| the UI: **Files** (after Agents) | the files of all runs - search, by type (images, PDFs, text and data), each shown in place |
| the UI: the run's **Files** tab | the files with their task, size, type; images, PDFs, text, CSV, JSON (as text or a tree) shown, others downloaded |

## Not yet

- Files as inputs of other tasks (`${task.files...}`) - a file of one task
  handed to the next, also on another machine.
- Images for models (`images:` on model tasks) and OCR.
- A file worker for what can be derived from files afterwards - previews, text
  from PDFs, search.
- Files of an archived original carried into a replay (a live original's are).
