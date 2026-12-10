# Files

What a task produces besides its result - a downloaded paper, a rendered
letter, an image, a table - becomes a **file of the run**: stored by its
content, recorded with the task, listed for the run, shown in the UI, and part
of the report. Tasks after it can read it.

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

## Reading files

A Python or shell task lists the files of the run it reads - `files:`, each
`task` (all of its files) or `task/pattern`:

```yaml partial
- name: summarize
  type: python
  depends_on: [fetch]
  params:
    files: ["fetch/*.pdf"]
    code: |
      import os
      result = [os.path.getsize(p) for p in input_files]     # input_dir/fetch/<name>
```

```python
import gleitzeit as gz

@gz.task
def sizes():
    import os
    return {os.path.relpath(p, input_dir): os.path.getsize(p) for p in input_files}

@gz.workflow
def download(url):
    image = gz.http(url, save_as="image.png", name="fetch")
    return sizes(files=[image])            # or image["*.png"], or "fetch/*.png"

print(download.run("https://www.python.org/static/img/python-logo.png").result)
# {'fetch/image.png': 15770}
```

- The worker loads them by hash from the storage into an input folder,
  `<task>/<name>`: `input_dir` and `input_files` (their paths) in Python code,
  `$GLEITZEIT_INPUT_DIR` for a shell program; in container mode mounted
  read-only (`/input`). With an S3 archive this works on any machine.
- A source is a task upstream (it must depend on it - like `${task}`), a map
  (the files of all its items), or a map body's task: inside a map item that
  item's (`make` in item 3 is `make[3]`), after the map all items' -
  `make[0]/item.txt`, `make[1]/item.txt`, ...
- A pattern that matches no stored file fails the task at once (not retried) -
  except for a map that ran with no items: it has no files, the task gets none;
  the storage not reachable is retried.
- What a task read is recorded with it (`input_files`: task, name, SHA-256);
  the Files tab shows who read each file (*Read by*).
- A replay reuses a map item only if it would read the same files - by
  content: another code that writes the same file does not run the items
  again, a changed file does.

## Uploading files

An HTTP task sends files of the run - one as the request body, or several as
a form:

```yaml partial
- name: upload
  type: http
  method: http/put
  depends_on: [render]
  params:
    url: "https://storage.example.org/reports/letter.pdf"
    body_file: render/letter.pdf        # the body; Content-Type: application/pdf

- name: submit
  type: http
  method: http/post
  depends_on: [scan]
  params:
    url: "https://ocr.example.org/v1/documents"
    files: ["scan/*.png"]              # multipart/form-data, each part named "file"
    file_field: page
    data: {language: de}               # form fields
```

In Python: `gz.http(url, "put", body_file=render["letter.pdf"])`,
`gz.http(url, "post", files=[scan], data={...})`. Recorded like the other
inputs (*Read by*).

## Images for models

An Ollama or OpenAI-compatible task looks at images of the run - `images:`,
the same sources as `files:`:

```yaml partial
- name: describe
  type: ollama
  depends_on: [scan]
  params:
    model: qwen3.5:4b                   # a model with vision
    prompt: What does this page show?
    images: ["scan/*.png"]
```

```python
page = render(letter)                                       # writes page.png
gz.ollama("What does this page show?", "qwen3.5:4b", images=[page["*.png"]])
gz.openai("What does this page show?", "gemini-flash-lite-latest", images=[page])
```

- Ollama gets them as `images` (with the prompt, or the last user message of a
  chat), an OpenAI-compatible service as `image_url` parts (data URLs).
- Only images (by their type), up to 20 MB each; another file fails the task.
- Recorded like files: `input_files`, *Read by*; a replay compares them by
  content.

## Stored by content

Each file is stored once by its SHA-256 - however many runs or tasks have it -
in the archive's storage: a folder (`archive.path`, `files/sha256/...`) or an
S3-compatible store (RustFS, MinIO, AWS S3) - one place, also when archiving
runs is turned off (`archive.enabled: false`). A file above 200 MB is recorded
(name, size) but not stored. Files are not cleaned up: they stay when the
runs that wrote them are removed from the archive.

**Several machines need S3.** A worker stores the files of its tasks where its
archive settings say: with a folder on a worker on another machine, they land
on that machine's disk, where the API cannot read them. Give every machine the
same S3 archive (`archive.backend: s3`, e.g. RustFS - the Docker install has
one). A task worker whose Redis is on another host but whose archive is a
local folder warns about this when it starts.

The task's state keeps the records: `{name, sha256, size, mime, stored}`. A
replay that reuses a task reuses its files too (they are references by hash) - and a replay
that reuses a whole map (its items are not part of the replay) gives the tasks after it
the files of the original's items, also from an archived original;
an archived run keeps them in its manifest.

## Seeing files

| | |
|---|---|
| `GET /files` | the files of the newest runs, newest first (`exclude_label=test` leaves out the test suite's) |
| `GET /workflows/{id}/files` | the run's files: task, name, `sha256`, size, type - `count`, `bytes` |
| `GET /files/{sha256}?name=...` | a file's bytes, typed by its name; `&download=true` to save it. Served sandboxed (`Content-Security-Policy: sandbox`, PDFs excepted): an HTML or SVG file is shown, its scripts do not run |
| the report (`files`, Markdown: *Files*) | every file with its task and hash |
| the UI: **Files** (after Agents) | the files of all runs - search, by type (images, PDFs, text and data), each shown in place |
| the UI: the run's **Files** tab | the files with their task, size, type; images, PDFs, text, CSV, JSON (as text or a tree) shown, others downloaded |

## Not yet

- OCR (text from scans and PDFs) for models without vision.
- A file worker for what can be derived from files afterwards - previews, text
  from PDFs, search.
- A replay's Files tab lists only its own tasks' files - not those of a map it
  reused whole (they are the original's, read from there).
