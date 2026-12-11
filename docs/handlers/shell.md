# Shell handler

Runs a command-line program as a task (`type: shell`; also `cli`, `command`).
The only method is `shell/exec` (the default). The task fields are in
[workflows.md](../workflows.md).

```yaml
name: shell-example
tasks:
  - name: draft
    type: shell
    params:
      command: claude
      args: [-p, "Write a haiku about Redis. Answer with the haiku only.", --tools, ""]

  - name: count
    type: shell
    depends_on: [draft]
    params:
      command: wc
      args: [-w]
      stdin: ${draft.stdout}
```

A complete example: [examples/yaml/claude_text.yaml](../../examples/yaml/claude_text.yaml)
(`gleitzeit submit --show-result examples/yaml/claude_text.yaml`).

## No shell

The program is started directly, not through `sh`. `command` and `args` reach
it exactly as written, so a value containing `;`, `|`, `>`, `$(...)` or quotes
is plain text - also when it comes from another task's result
(`${draft.stdout}` inside an argument is safe). For pipes or redirection, run a
shell explicitly and on purpose:

```yaml
      command: sh
      args: [-c, "ls -1 | wc -l"]
```

## Parameters

| Parameter | |
|---|---|
| `command` | The program: a name looked up in `PATH` (`claude`), a path (`~/bin/tool`), or a list (`[uv, run]`) |
| `args` | List of arguments; non-strings (also a dict or list from a whole `${...}` reference) are passed as JSON |
| `stdin` | Text written to the program's standard input (non-strings as JSON) |
| `env` | Extra environment variables |
| `cwd` | Working directory |
| `parse` | `json`: also parse stdout into `result.json` (stdout must be JSON as a whole) |
| `extract` | `json`: find the JSON in stdout (fences, text around it) - for a model run as a program; with `invalid_json` - [JSON answers](../workflows.md#json-answers) |
| (environment) | `GLEITZEIT_OUTPUT_DIR`: a folder whose files are kept as files of the run ([files](../features/files.md)) |
| `files` | Files of tasks before it the program reads (`fetch/*.pdf`): in `$GLEITZEIT_INPUT_DIR/<task>/<name>` ([files](../features/files.md)) |
| `ok_exit_codes` | Exit codes that count as success (default `[0]`) |

The task's `timeout` (default `handlers.shell.config.default_timeout`, else
300 s) kills the program and everything it started. When the program exits,
what it left running ends with it (`nohup x &`, a background job) - a task's
processes do not outlive it; one that leaves the process group (`setsid`) is
not caught - but it cannot hold the task: its output is read for at most
2 s after the program exits. `params.timeout` is accepted but has no effect.

## Result

```json
{"stdout": "...", "stderr": "...", "exit_code": 0}
```

`stdout`/`stderr` without the trailing newline; with `parse: json` also
`json`, the parsed stdout. Other tasks use it as `${task.stdout}` in params or
`inputs["task"]["stdout"]` in Python code.

## Failures

- Exit code not in `ok_exit_codes` -> the task fails with
  `[TASK_EXECUTION_FAILED] <program> exited with code N: <end of stderr>`. Not
  retried: it is the program's own answer.
- Program not found -> `[CONFIGURATION_ERROR]`; not in `allowed_commands` ->
  `[FORBIDDEN]`; `parse: json` and stdout is not JSON ->
  `[TASK_RESULT_INVALID]`. Not retried.
- Timeout -> `[TASK_TIMEOUT]`, retried as configured
  ([retries](../features/retries.md)).

## Environment and security

The program runs as the user running Gleitzeit, with a minimal environment:
`PATH`, `HOME`, `USER`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`, `TZ` plus the task's `env` -
not the worker's variables (Redis URL, API keys). Programs that keep their own
login in your home directory (e.g. the Claude Code CLI, `gh`) work as in your
shell.

Anyone who can submit workflows can run programs this way. Restrict it in
`gleitzeit.yaml`:

```yaml
handlers:
  shell:
    config:
      default_timeout: 300             # seconds, for tasks without timeout:
      allowed_commands: [claude, jq]   # empty: any program
```

`allowed_commands` compares the program that would run - found with the
worker's own `PATH`, links followed - with the allowed programs found the same
way: a task cannot pass another `jq` by its path or by setting `PATH` in its
`env`. Loader variables (`LD_*`, `DYLD_*`) in a task's `env` are always
dropped. **It limits which programs start, not what they do:** an allowed
program that runs others (`find -exec`, `xargs`, `env`, `git -c alias...`,
`claude` with shell tools) runs what its arguments say. Allow only programs
whose arguments cannot start other programs, or use container mode.

## Example: the Claude Code CLI

`claude -p "<prompt>"` prints Claude's answer. Useful flags: `--model`
(`haiku`, `sonnet`, `opus`), `--tools ""` (text only: no file access, no
commands), `--output-format json` with `parse: json` (answer plus cost and
duration). The CLI must be installed and logged in for the user running
Gleitzeit.

## Example: Python with dependencies via uv

```yaml
  - name: report
    type: shell
    params:
      command: uv
      args: [run, scripts/report.py]
      cwd: ~/projects/reports
```
