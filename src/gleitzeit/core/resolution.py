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
from .workflow_state import get_workflow_definition

logger = logging.getLogger(__name__)


def _short(value, limit: int = 200) -> str:
    """For logs: values can be large (LLM contexts, documents)."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} chars)"


async def task_keys(redis, workflow_id: str) -> Dict[str, str]:
    """{user task id: internal task id} for a workflow."""
    workflow = await get_workflow_definition(redis, workflow_id)
    return {t['key']: t['id'] for t in (workflow or {}).get('tasks', []) if t.get('key')}

async def resolve_task_parameters(redis, task: Dict, workflow_id: str) -> Dict:
    """
    Resolve parameter references in task parameters.

    Supports ${task_id.field} syntax to reference results from other tasks.
    Also automatically injects dependency results as 'inputs' for convenience.

    Args:
        task: Task dictionary with params to resolve
        workflow_id: ID of the workflow

    Returns:
        Task with resolved parameters
    """
    params = task.get('params', {})
    resolved_params = await _substitute_parameters(redis, params, workflow_id)
    task['params'] = resolved_params

    # Also resolve in args if present
    if 'args' in params:
        resolved_args = []
        for arg in params.get('args', []):
            resolved_arg = await _substitute_parameters(redis, arg, workflow_id)
            # If the resolved arg is a dict/list, JSON encode it for command line
            if isinstance(resolved_arg, (dict, list)):
                resolved_arg = json.dumps(resolved_arg)
            resolved_args.append(resolved_arg)
        task['params']['args'] = resolved_args

    # Automatically inject dependency results as inputs, keyed by the id the
    # user gave each dependency (inputs["fetch"]), not the internal UUID
    dependencies = task.get('dependencies', [])
    if dependencies:
        inputs = task['params'].get('inputs', {})
        id_to_key = {v: k for k, v in (await task_keys(redis, workflow_id)).items()}

        # Fetch results from each dependency
        for dep_id in dependencies:
            dep_key = id_to_key.get(dep_id, dep_id)
            task_status = await redis.hgetall(
                default_sharding.get_task_key(dep_id, workflow_id).encode()
            )

            if task_status and b'result' in task_status:
                # Parse the result
                try:
                    result_data = json.loads(task_status[b'result'].decode())
                    inputs[dep_key] = result_data
                    logger.debug(f"Injected {dep_key} result into inputs for task {task.get('id')}")
                except json.JSONDecodeError:
                    # If result is not JSON, add as string
                    inputs[dep_key] = task_status[b'result'].decode()

        # Update task params with inputs
        if inputs:
            task['params']['inputs'] = inputs

    return task

async def _substitute_parameters(redis, obj: Any, workflow_id: str) -> Any:
    """
    Recursively substitute parameter references in an object.

    Args:
        obj: Object to process (str, dict, list, or other)
        workflow_id: ID of the workflow

    Returns:
        Object with all parameter references resolved
    """
    if isinstance(obj, str):
        return await _substitute_string_parameters(redis, obj, workflow_id)
    elif isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            result[k] = await _substitute_parameters(redis, v, workflow_id)
        return result
    elif isinstance(obj, list):
        result = []
        for item in obj:
            result.append(await _substitute_parameters(redis, item, workflow_id))
        return result
    else:
        return obj

async def _substitute_string_parameters(redis, text: str, workflow_id: str) -> Any:
    """
    Substitute parameter references in a string.

    Args:
        text: String that may contain ${...} references
        workflow_id: ID of the workflow

    Returns:
        Resolved value (may be string or actual referenced object)
    """
    # Pattern for ${task-id.field} references
    pattern = r'\$\{([^}]+)\}'
    matches = re.findall(pattern, text)

    if not matches:
        return text

    for match in matches:
        ref_value = await _resolve_reference(redis, match, workflow_id)

        if ref_value is not None:
            # If entire string is just the reference, return actual value
            if text == f"${{{match}}}":
                logger.debug(f"Parameter substitution: ${{{match}}} -> {_short(ref_value)}")
                return ref_value
            # Otherwise, do string replacement (needs the text of a large value)
            else:
                if is_ref(ref_value):
                    ref_value = await load(redis, ref_value)
                replacement = json.dumps(ref_value) if not isinstance(ref_value, str) else ref_value
                logger.debug(f"Parameter substitution in string: ${{{match}}} -> {_short(replacement)}")
                text = text.replace(f"${{{match}}}", replacement)

    return text

async def _resolve_reference(redis, reference: str, workflow_id: str) -> Any:
    """
    Resolve a single parameter reference.

    Args:
        reference: Reference string (e.g., "task1.result")
        workflow_id: ID of the workflow

    Returns:
        Resolved value or None if not found
    """
    parts = reference.split('.')
    # References use the user's task id (${fetch.status}); a raw UUID also works
    ref_task_id = (await task_keys(redis, workflow_id)).get(parts[0], parts[0])
    field_path = parts[1:]

    # Get task result from Redis
    task_status = await redis.hgetall(default_sharding.get_task_key(ref_task_id, workflow_id).encode())

    if not task_status or b'result' not in task_status:
        logger.warning(f"Referenced task {ref_task_id} not found or has no result")
        return None

    # Parse the result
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

    # Navigate through field path
    current = result_data
    for field in field_path:
        if isinstance(current, dict) and field in current:
            current = current[field]
        elif isinstance(current, list) and field.lstrip("-").isdigit() \
                and -len(current) <= int(field) < len(current):
            current = current[int(field)]          # ${task.0}, ${task.items.-1}
        else:
            logger.warning(f"Field {field} not found in {ref_task_id} result")
            return None

    # a large field of a large result: stored once as well
    return await store_value(redis, workflow_id, current) if field_path else current
