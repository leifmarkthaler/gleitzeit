"""
Runs the code of one Python task. Started as its own process by PythonHandler:

    python -m gleitzeit.handlers.python_runner <workdir>

    <workdir>/code.py       the task's code
    <workdir>/inputs.json   inputs (results of dependencies, keyed by task id)
    <workdir>/result.json   written by this runner:
                            {"success": true,  "result": ...}
                            {"success": false, "error": "...", "traceback": "..."}

The same command runs on the host ("subprocess" mode) and inside the Gleitzeit
image ("container" mode). stdout/stderr belong to the task's code; the handler
captures them.

Semantics:
- the code runs in ONE namespace (functions it defines can call each other)
- `inputs` is a dict; `result` (or `output`) is the task's result, else None
- a result that cannot be serialized to JSON is an error
"""

import json
import os
import sys
import traceback
from pathlib import Path

CODE_FILE = "code.py"
INPUTS_FILE = "inputs.json"
RESULT_FILE = "result.json"


def run_user_code(code: str, inputs: dict) -> dict:
    """Execute task code and return the result envelope."""
    input_dir = os.environ.get("GLEITZEIT_INPUT_DIR")
    namespace = {"__name__": "__main__", "inputs": inputs if inputs is not None else {},
                 # files written here are kept with the run (core/files.py); None outside a worker
                 "output_dir": os.environ.get("GLEITZEIT_OUTPUT_DIR"),
                 # the files the task reads (files:) - input_dir/<task>/<name>
                 "input_dir": input_dir,
                 "input_files": sorted(str(p) for p in Path(input_dir).rglob("*") if p.is_file())
                                if input_dir and os.path.isdir(input_dir) else []}
    try:
        exec(compile(code, "<task>", "exec"), namespace)
    except BaseException as e:  # SystemExit etc. in task code are failures too
        return {"success": False, "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()}

    result = namespace["result"] if "result" in namespace else namespace.get("output")
    try:
        json.dumps(result)
    except (TypeError, ValueError) as e:
        return {"success": False, "error": f"Result is not JSON serializable: {e}", "traceback": ""}
    return {"success": True, "result": result}


def main(workdir: str) -> int:
    from .task_guard import watch
    watch()                       # die with the worker (handlers/task_guard.py)
    work = Path(workdir)
    code = (work / CODE_FILE).read_text()
    inputs_path = work / INPUTS_FILE
    inputs = json.loads(inputs_path.read_text()) if inputs_path.exists() else {}
    envelope = run_user_code(code, inputs)
    sys.stdout.flush()
    sys.stderr.flush()
    (work / RESULT_FILE).write_text(json.dumps(envelope))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
