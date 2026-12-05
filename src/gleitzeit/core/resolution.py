"""
Resolving a task's parameters before it runs: `${task.field}` references are
replaced with upstream results, and the results of a task's dependencies are
injected as `params.inputs` (keyed by the ids the author wrote).

Used by the DependencyWorker before dispatching a task - and by the API to
reconstruct what a task received (results of completed tasks never change, so
resolving again gives the same input; nothing has to be copied per attempt).
"""

import json
import logging
import re
from typing import Any, Dict

from .blobs import is_ref, load, store_value
from .sharding import default_sharding

logger = logging.getLogger(__name__)


def _short(value, limit: int = 200) -> str:
    """For logs: values can be large (LLM contexts, documents)."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} chars)"


async def task_keys(redis, workflow_id: str) -> Dict[str, str]:
    """{user task id: internal task id} for a workflow (core/run_graph.py)."""
    from . import run_graph
    return await run_graph.task_keys(redis, workflow_id)

# `${task}` / `${task.field.0}` - a reference when `task` is a task of the
# workflow; any other `${...}` is plain text (Python f-strings, shell variables).
# `$${...}` is always a literal `${...}`.
REFERENCE = re.compile(r'(?<!\$)\$\{([^}]+)\}')
_ESCAPED = '$${'
# one pass over the author's text: an escaped `$${` or a reference - what a
# reference puts in is not scanned again (a result's text is data)
_TOKEN = re.compile(r'\$\$\{|\$\{([^}]+)\}')


_NOT_A_REFERENCE = object()
RUN = "workflow"            # ${workflow.id}, ${workflow.name} - the run itself


class _Missing:
    """A reference that cannot be resolved (distinct from a result that is None)."""

    def __init__(self, reason: str):
        self.reason = reason


def references(value: Any) -> list:
    """The references (`task.field`) in a value - for validation."""
    if isinstance(value, str):
        return REFERENCE.findall(value)
    if isinstance(value, dict):
        return [r for v in value.values() for r in references(v)]
    if isinstance(value, list):
        return [r for v in value for r in references(v)]
    return []


async def resolve_task_parameters(redis, task: Dict, workflow_id: str) -> Dict:
    """
    Resolve parameter references in task parameters.

    `${task_id.field}` is replaced with a value from another task's result; the
    results of the task's dependencies are injected as `params.inputs`.

    A reference that cannot be resolved (no such task or field, no result) is
    listed in `task["unresolved"]` - the TaskExecutionWorker fails the task with
    it instead of running it with the `${...}` text (as it used to).
    """
    unresolved: list = []
    params = task.get('params', {})
    resolved_params = await _substitute_parameters(redis, params, workflow_id, unresolved)
    task['params'] = resolved_params

    # Also resolve in args if present
    if 'args' in params:
        resolved_args = []
        for arg in params.get('args', []):
            resolved_arg = await _substitute_parameters(redis, arg, workflow_id, [])
            # If the resolved arg is a dict/list, JSON encode it for command line
            if isinstance(resolved_arg, (dict, list)):
                resolved_arg = json.dumps(resolved_arg)
            resolved_args.append(resolved_arg)
        task['params']['args'] = resolved_args

    if unresolved:
        task['unresolved'] = unresolved
    else:
        task.pop('unresolved', None)

    # Automatically inject dependency results as inputs, keyed by the id the
    # user gave each dependency (inputs["fetch"]), not the internal UUID. A key
    # the author set in `inputs` is kept: `inputs: {plan: "${plan.stdout}"}`
    # used to be overwritten by the whole result of the dependency "plan".
    dependencies = task.get('dependencies', [])
    if dependencies:
        inputs = task['params'].get('inputs', {})
        explicit = set(inputs) if isinstance(inputs, dict) else set()
        id_to_key = {v: k for k, v in (await task_keys(redis, workflow_id)).items()}
        # a dependency from the same map item / loop iteration appears under the
        # name the author wrote in the body (inputs["research"], not "research[0]")
        from . import run_graph, scopes
        graph = await run_graph.load(redis, workflow_id)
        me_scope = task.get('scope')

        def input_name(dep_id):
            dep = graph.task(dep_id) if graph else None
            if dep and me_scope and dep.get('scope') == me_scope:
                return scopes.author_name(dep)
            return id_to_key.get(dep_id, dep_id)

        # with a join rule: which dependencies completed, failed, were skipped...
        join_summary: Dict[str, list] = {}

        # Fetch results from each dependency (only completed ones have a result to pass on)
        for dep_id in dependencies:
            dep_key = input_name(dep_id)
            task_status = await redis.hgetall(
                default_sharding.get_task_key(dep_id, workflow_id).encode()
            )
            dep_status = (task_status or {}).get(b'status', b'pending').decode()
            join_summary.setdefault(dep_status, []).append(dep_key)

            if dep_key in explicit:
                continue                    # the author's value stays
            if task_status and b'result' in task_status and dep_status == 'completed':
                # Parse the result
                try:
                    result_data = json.loads(task_status[b'result'].decode())
                    inputs[dep_key] = result_data
                    logger.debug(f"Injected {dep_key} result into inputs for task {task.get('id')}")
                except json.JSONDecodeError:
                    # If result is not JSON, add as string
                    inputs[dep_key] = task_status[b'result'].decode()

        if task.get('join') is not None:
            inputs['_join'] = {k: sorted(v) for k, v in join_summary.items()}

        # Update task params with inputs
        if inputs:
            task['params']['inputs'] = inputs

    return task


async def _substitute_parameters(redis, obj: Any, workflow_id: str, unresolved: list) -> Any:
    """Recursively substitute references in an object (str, dict, list)."""
    if isinstance(obj, str):
        return await _substitute_string_parameters(redis, obj, workflow_id, unresolved)
    if isinstance(obj, dict):
        return {k: await _substitute_parameters(redis, v, workflow_id, unresolved) for k, v in obj.items()}
    if isinstance(obj, list):
        return [await _substitute_parameters(redis, item, workflow_id, unresolved) for item in obj]
    return obj


async def _substitute_string_parameters(redis, text: str, workflow_id: str, unresolved: list) -> Any:
    """Substitute references in a string.

    A string that is exactly one reference becomes the referenced value (any
    type); references inside text become text (JSON for non-strings).
    """
    matches = REFERENCE.findall(text)
    if not matches:
        return text.replace(_ESCAPED, '${') if _ESCAPED in text else text

    replacements: Dict[str, str] = {}
    for match in dict.fromkeys(matches):
        ref_value = await _resolve_reference(redis, match, workflow_id)
        if ref_value is _NOT_A_REFERENCE:
            continue            # ${name} where name is no task: plain text (f-strings, shells)
        if isinstance(ref_value, _Missing):
            unresolved.append(f"${{{match}}}: {ref_value.reason}")
            continue
        # If entire string is just the reference, return actual value
        if text == f"${{{match}}}":
            logger.debug(f"Parameter substitution: ${{{match}}} -> {_short(ref_value)}")
            return ref_value
        # Otherwise, do string replacement (needs the text of a large value)
        if is_ref(ref_value):
            ref_value = await load(redis, ref_value)
        replacements[match] = ref_value if isinstance(ref_value, str) else json.dumps(ref_value)
        logger.debug(f"Parameter substitution in string: ${{{match}}} -> {_short(replacements[match])}")

    def put_in(m):
        if m.group(1) is None:
            return '${'                                   # $${ - a literal ${
        return replacements.get(m.group(1), m.group(0))   # not a task / unresolved: the text stays
    return _TOKEN.sub(put_in, text)


async def _resolve_reference(redis, reference: str, workflow_id: str) -> Any:
    """The value a reference ("task", "task.field.0") points to, or _Missing."""
    parts = reference.split('.')
    # References use the user's task id (${fetch.status}); a raw UUID also works
    keys = await task_keys(redis, workflow_id)
    ref_task_id = keys.get(parts[0], parts[0])
    field_path = parts[1:]

    if parts[0] == RUN and RUN not in keys:
        # ${workflow.id} / ${workflow.name}: the run itself - e.g. for a task
        # that adds tasks to its own run (a planner). A task named "workflow" wins.
        if parts[1:] == ["id"]:
            return workflow_id
        if parts[1:] == ["name"]:
            name = await redis.hget(default_sharding.get_workflow_key("state", workflow_id).encode(), b"name")
            return name.decode() if name else None
        return _Missing(f"${{{reference}}}: use ${{workflow.id}} or ${{workflow.name}}")
    if parts[0] not in keys and parts[0] not in keys.values():
        return _NOT_A_REFERENCE    # not a task of this workflow: the text stays as it is
    task_status = await redis.hgetall(default_sharding.get_task_key(ref_task_id, workflow_id).encode())
    if not task_status:
        return _Missing(f"task '{parts[0]}' has not run")
    if b'result' not in task_status:
        status = task_status.get(b'status', b'').decode() or 'not finished'
        return _Missing(f"task '{parts[0]}' has no result (status: {status})")

    result_data = json.loads(task_status[b'result'].decode())

    # A large result is a blob reference: ${task} passes the reference on (the
    # executing worker reads it), ${task.field} reads the blob to take the field
    if is_ref(result_data) and field_path:
        result_data = await load(redis, result_data)

    # ${task} is the whole result. A leading ".result" that is not a key of the
    # result also means the result itself (${task.result}, ${task.result.id}).
    if field_path and field_path[0] == 'result' and not (
            isinstance(result_data, dict) and 'result' in result_data):
        field_path = field_path[1:]

    current = result_data
    for depth, field in enumerate(field_path):
        if isinstance(current, dict) and field in current:
            current = current[field]
        elif isinstance(current, list) and field.lstrip("-").isdigit() \
                and -len(current) <= int(field) < len(current):
            current = current[int(field)]          # ${task.0}, ${task.items.-1}
        else:
            where = ".".join([parts[0]] + field_path[:depth]) or parts[0]
            if isinstance(current, dict):
                known = ", ".join(sorted(map(str, current))[:20]) or "none"
                reason = f"'{field}' is not a field of {where} (fields: {known})"
            elif isinstance(current, list):
                reason = f"{where} is a list of {len(current)} - '{field}' is not an index of it"
            else:
                reason = f"{where} is {type(current).__name__}, it has no field '{field}'"
            return _Missing(reason)

    # a large field of a large result: stored once as well
    return await store_value(redis, workflow_id, current) if field_path else current
