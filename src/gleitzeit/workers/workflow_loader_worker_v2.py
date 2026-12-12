"""
Enhanced Workflow Loader Worker Gleitzeit

Reimplements WorkflowLoaderV2 functionality as a worker.
Properly structures tasks with protocol specifications for providers.
"""

import asyncio
import json
import logging
from typing import Dict, Any, Optional, List
from datetime import datetime
import yaml

from ..core import run_graph
from ..core import commits
from ..core import json_answer
import importlib.util
from pathlib import Path
import uuid

from .base import BaseWorker, WorkerConfig
from ..core.sharding import default_sharding
from ..core import run_guard
from ..core.run_guard import RUN_CLOSED
from ..core.errors import WorkflowValidationError, ConfigurationError, GleitzeitError, ResourceLimitError
from ..core.cache import get_workflow_cache
from ..core.file_operations import get_workflow_file_operations
from ..core.archive import mark_finished
from ..core.run_index import index_live
from ..handlers import handler_loader

logger = logging.getLogger(__name__)

# A run's state set to loaded - unless it has moved on (started, finished): a
# load processed again must not set a running run back (KEYS: state; ARGV: pairs)
_MARK_LOADED = RUN_CLOSED + """
if run_closed(KEYS[1]) then return -1 end        -- not claimed, deleted or archived: nothing written
local status = redis.call('HGET', KEYS[1], 'status')
if status and status ~= 'submitted' and status ~= 'loaded' and status ~= 'pending' then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV))
return 1
"""


class WorkflowLoaderConfig:
    """Configuration for workflow loader with resource limits"""

    # Resource limits
    MAX_TASKS_PER_WORKFLOW = 10000
    MAX_WORKFLOW_SIZE_MB = 100
    MAX_YAML_DEPTH = 50

    # Security
    ALLOWED_PATH_PREFIXES = []  # If set, restrict batch paths

    @classmethod
    def from_env(cls):
        """Load configuration from environment variables"""
        import os
        config = cls()

        if max_tasks := os.getenv('GLEITZEIT_MAX_TASKS_PER_WORKFLOW'):
            config.MAX_TASKS_PER_WORKFLOW = int(max_tasks)

        if max_size := os.getenv('GLEITZEIT_MAX_WORKFLOW_SIZE_MB'):
            config.MAX_WORKFLOW_SIZE_MB = int(max_size)

        if allowed_paths := os.getenv('GLEITZEIT_ALLOWED_PATHS'):
            config.ALLOWED_PATH_PREFIXES = allowed_paths.split(',')

        return config


class WorkflowLoaderWorkerV2(BaseWorker):
    """
    Enhanced workflow loader worker with protocol-based task structuring.

    Reimplements WorkflowLoaderV2 features:
    - Proper protocol assignment for tasks
    - Security validation
    - Resource limits
    - Task transformation for providers
    """

    def __init__(self, config: WorkerConfig):
        super().__init__(config)
        # Use LRU cache for workflow caching
        cache_size = config.__dict__.get('workflow_cache_size', 1000)
        cache_ttl = config.__dict__.get('workflow_cache_ttl', 3600)  # 1 hour default
        self.workflow_cache = get_workflow_cache(max_size=cache_size, ttl=cache_ttl)
        self.loader_config = WorkflowLoaderConfig.from_env()

        # Use unified file operations with workflow context
        self.file_ops = get_workflow_file_operations()

        # Build protocol mappings from handler registry
        self._build_protocol_mappings()

        logger.info(f"Built protocol mappings from handler registry with {len(self.type_to_protocol)} task types")
        logger.debug(f"Protocol mappings: {self.type_to_protocol}")

    def _build_protocol_mappings(self):
        """Build protocol mappings from handler registry"""
        capabilities = handler_loader.get_all_capabilities()

        self.type_to_protocol = {}
        self.supported_methods = {}
        self.method_requirements = {}
        self.last_warnings: List[str] = []

        for protocol, caps in capabilities.items():
            # Map task types to protocols
            for task_type in caps.get('task_types', []):
                if task_type not in self.type_to_protocol:
                    self.type_to_protocol[task_type] = protocol

            # Track supported methods
            self.supported_methods[protocol] = list(caps.get('methods', {}).keys())

            # Track required params for each method
            for method_name, method_info in caps.get('methods', {}).items():
                if isinstance(method_info, dict):
                    self.method_requirements[method_name] = {
                        'required': method_info.get('required', []),
                        # 'params': {name: description} is the older way to list them
                        'optional': list(method_info.get('optional', []))
                                    + list((method_info.get('params') or {}).keys()),
                    }

    async def on_initialize(self):
        """Initialize workflow loader resources"""
        logger.info(f"WorkflowLoaderWorkerV2 initialized with max tasks: {self.loader_config.MAX_TASKS_PER_WORKFLOW}")
        logger.info(f"Workflow cache configured: size={self.workflow_cache.max_size}, ttl={self.workflow_cache.default_ttl}s")

        # Log available handlers
        logger.info(f"Available protocols: {list(self.supported_methods.keys())}")
        for protocol, methods in self.supported_methods.items():
            logger.debug(f"  {protocol}: {', '.join(methods)}")

    def get_base_streams(self) -> List[str]:
        """Return streams this worker consumes from"""
        return ["workflow:load"]

    async def process_message(self, stream: str, message_id: str, data: Dict) -> bool:
        """Process workflow load request

        Returns:
            True if message was processed successfully
            False if message should be retried
        """
        workflow_path = data.get('path')
        workflow_id = data.get('workflow_id', self.generate_workflow_id())
        workflow_format = data.get('format')

        if not workflow_path and not data.get('workflow'):
            logger.error(f"Missing workflow path or inline workflow in message {message_id}")
            # Log validation error to Redis
            await self.log_worker_error(
                "process_message",
                ValueError("Missing workflow path or inline workflow in message"),
                stream=stream,
                message_id=message_id
            )
            return True  # Malformed message, ACK to remove

        logger.info(f"Loading workflow {workflow_id} from {workflow_path or 'inline'}")

        # Log INFO: Workflow loading started
        await self.log_worker_info(
            "workflow_loading_started",
            f"Starting to load workflow {workflow_id}",
            workflow_id=workflow_id,
            source=workflow_path or "inline",
            stream=stream
        )

        raw_workflow = None  # Initialize to handle failures
        try:
            # Load workflow based on source
            if data.get('workflow'):
                # Inline workflow provided
                raw_workflow = data.get('workflow')
                if isinstance(raw_workflow, str):
                    # Try to parse as JSON, otherwise treat as YAML
                    try:
                        raw_workflow = json.loads(raw_workflow)
                    except json.JSONDecodeError:
                        # Might be YAML string or invalid - let validation handle it
                        import yaml
                        try:
                            raw_workflow = yaml.safe_load(raw_workflow)
                        except yaml.YAMLError:
                            raise WorkflowValidationError(
                                workflow_id=workflow_id,
                                validation_errors=["Invalid workflow format: not valid JSON or YAML"]
                            )
            else:
                # Load from path with validation
                raw_workflow = await self.load_workflow_from_path(
                    workflow_path,
                    workflow_format
                )

            # Loaded before (this message is processed again - an error after the
            # definition was stored): the stored definition, with the task ids it
            # was given then. Transformed again, every task got a new id - the run
            # held two sets of tasks, both ran, and their completions together
            # finished it early (audit 0.5.6, C1)
            stored = await self.redis.hget(default_sharding.get_workflow_key("data", workflow_id).encode(),
                                           b"workflow")
            if stored:
                logger.info(f"Workflow {workflow_id} was loaded before - continuing with its stored definition")
                self.last_warnings = []           # reported the first time

            # Transform and validate. Whatever goes wrong here goes wrong every
            # time for this definition: refused (with the reason, kept with the
            # run) - not retried, dead-lettered and left "submitted" for good
            try:
                workflow = json.loads(stored) if stored else await self.transform_workflow(raw_workflow, workflow_id)
                logger.debug(f"Transformed workflow {workflow_id}: "
                             f"{json.dumps(workflow, default=str)[:2000]}")
                validation_errors = self.validate_workflow(workflow)
            except (WorkflowValidationError, ConfigurationError, ResourceLimitError):
                raise
            except Exception as e:
                logger.exception(f"Workflow {workflow_id}: the definition could not be checked")
                raise WorkflowValidationError(workflow_id=workflow_id,
                                              validation_errors=[f"the definition could not be checked: {e}"])
            for warning in self.last_warnings:
                logger.warning(f"Workflow {workflow_id}: {warning}")
            if validation_errors:
                raise WorkflowValidationError(
                    workflow_id=workflow_id,
                    validation_errors=validation_errors
                )

            # Log DEBUG: Validation details
            await self.log_worker_debug(
                "workflow_validation_passed",
                f"Workflow {workflow_id} passed validation",
                workflow_id=workflow_id,
                task_count=len(workflow.get('tasks', [])),
                has_dependencies=any(t.get('dependencies') for t in workflow.get('tasks', []))
            )

            # Store workflow definition only (state is handled separately) - once
            if not stored:
                # only for a run that was claimed and still exists (core/run_guard.py)
                why = await run_guard.write(self.redis, workflow_id, [(
                    "HSET", default_sharding.get_workflow_key("data", workflow_id), b"workflow", json.dumps(workflow))],
                    kind="load")
                if why:
                    return True
            # The lookups first - a task id -> its run, a run -> its shard: once the
            # graph below is written the run's tasks are listed, and once it is
            # announced they run; a task looked up in between was "Task not found"
            # (GET /tasks/{id} - seen on a busy CI runner)
            await self.redis.hset(b"{shard:0}:index:workflow_shards", workflow_id.encode(),
                                  str(default_sharding.get_shard(workflow_id)).encode())
            await run_graph.index_tasks(self.redis, workflow_id,
                                        [t.get('id') for t in workflow.get('tasks', [])])

            # v0 of the run's history: the definition as submitted and its
            # tasks, content-addressed (core/commits.py)
            source = raw_workflow.get('workflow') if isinstance(raw_workflow.get('workflow'), dict) else raw_workflow
            await commits.commit_definition(self.redis, workflow_id, source, workflow.get('tasks', []))

            # Update consolidated state to loaded status - only a run not started
            # yet: loaded again after it started, it went back to "loaded"
            now = datetime.utcnow().isoformat()
            loaded = await self.redis.eval(
                _MARK_LOADED, 1, default_sharding.get_workflow_key("state", workflow_id).encode(),
                b"status", b"loaded",
                b"loaded_at", now.encode(),
                b"name", workflow.get('name', 'unnamed').encode(),
                b"description", workflow.get('description', '').encode(),
                b"version", workflow.get('version', '1.0.0').encode())
            if loaded == -1:
                await run_guard.refused(self.redis, "load", workflow_id, "gone or archived")
                return True

            # Emit to workflow:submitted stream (sharded)
            shard = default_sharding.get_shard(workflow_id)
            await self.redis.xadd(
                default_sharding.get_stream_key("workflow:submitted", workflow_id).encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"workflow": json.dumps(workflow).encode(),
                    b"timestamp": datetime.utcnow().isoformat().encode()
                }
            )

            # Add to per-shard workflow index for efficient listing
            await run_guard.write(self.redis, workflow_id, [("SADD", f"{{shard:{shard}}}:index:workflows", workflow_id)])
            # ... and to the time-ordered index lists page through
            await index_live(self.redis, workflow_id, data.get('submitted_at'))

            # Log WARNING: Large workflows
            task_count = len(workflow.get('tasks', []))
            if task_count > 100:
                await self.log_worker_warning(
                    "large_workflow_detected",
                    f"Workflow {workflow_id} has {task_count} tasks (>100)",
                    workflow_id=workflow_id,
                    task_count=task_count
                )

            # Log WARNING: Complex dependency graphs
            total_dependencies = sum(len(t.get('dependencies', [])) for t in workflow.get('tasks', []))
            avg_dependencies = total_dependencies / task_count if task_count > 0 else 0
            if avg_dependencies > 3:
                await self.log_worker_warning(
                    "complex_dependency_graph",
                    f"Workflow {workflow_id} has complex dependencies (avg {avg_dependencies:.1f} per task)",
                    workflow_id=workflow_id,
                    task_count=task_count,
                    total_dependencies=total_dependencies,
                    avg_dependencies=avg_dependencies
                )

            # Log INFO: Workflow loaded successfully
            await self.log_worker_info(
                "workflow_loaded_successfully",
                f"Workflow {workflow_id} loaded with {task_count} tasks",
                workflow_id=workflow_id,
                task_count=task_count,
                shard=shard,
                workflow_name=workflow.get('name', 'unnamed')
            )

            logger.info(f"Workflow {workflow_id} loaded and submitted to shard {shard} with indexes")
            return True  # Successfully processed

        except (WorkflowValidationError, ConfigurationError, ResourceLimitError) as e:
            # Validation/configuration/resource limit errors are unretryable
            logger.error(f"Workflow validation/configuration/resource limit failed: {e}")
            # Log to Redis for queryability
            await self.log_worker_error(
                "process_message",
                e,
                workflow_id=workflow_id,
                workflow_path=workflow_path,
                stream=stream,
                message_id=message_id
            )

            # Extract safe basic metadata from raw workflow (if available)
            workflow_name = "unnamed"
            workflow_description = ""
            if raw_workflow and isinstance(raw_workflow, dict):
                # Safely extract name and description
                workflow_name = str(raw_workflow.get('name', 'unnamed'))[:255]  # Limit length
                workflow_description = str(raw_workflow.get('description', ''))[:1000]  # Limit length

            # Save to consolidated state for failed validation
            await mark_finished(self.redis, workflow_id, status="failed")
            why = await run_guard.write(self.redis, workflow_id, [run_guard.hset(
                default_sharding.get_workflow_key("state", workflow_id), {
                    b"workflow_id": workflow_id.encode(),
                    b"status": b"failed",
                    b"name": workflow_name.encode(),
                    b"description": workflow_description.encode(),
                    b"error": str(e).encode(),
                    b"failed_at": datetime.utcnow().isoformat().encode(),
                    b"submitted_at": data.get('submitted_at', datetime.utcnow().isoformat()).encode(),
                    b"user_id": data.get('user_id', '').encode(),
                    b"total_tasks": b"0",
                    b"completed_tasks": b"0"})], kind="load_failure")
            if why:                              # not claimed, deleted or archived: nothing to record
                return True
            # what was refused - for its report (an agent's workflow, a typo): kept
            # with the run, up to 256 KB
            if raw_workflow is not None:
                try:
                    submitted = json.dumps(raw_workflow, default=str)
                    if len(submitted) <= 256 * 1024:
                        await run_guard.write(self.redis, workflow_id, [(
                            "HSET", default_sharding.get_workflow_key("state", workflow_id),
                            b"submitted_definition", submitted)])
                except (TypeError, ValueError):
                    pass

            # Add to workflow indexes even if validation failed
            # This allows the UI to show failed workflows
            shard = default_sharding.get_shard(workflow_id)

            # Add workflow to global shard mapping index
            await self.redis.hset(
                b"{shard:0}:index:workflow_shards",
                workflow_id.encode(),
                str(shard).encode()
            )

            # Add to per-shard workflow index for efficient listing
            await run_guard.write(self.redis, workflow_id, [("SADD", f"{{shard:{shard}}}:index:workflows", workflow_id)])
            # ... and to the time-ordered index lists page through
            await index_live(self.redis, workflow_id, data.get('submitted_at'))

            # Emit failure event to workflow:load:failed stream
            await self.redis.xadd(
                default_sharding.get_global_key("workflow:load:failed").encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"path": (workflow_path or "").encode(),
                    b"error": str(e).encode(),
                    b"error_type": b"validation",
                    b"timestamp": datetime.utcnow().isoformat().encode()
                }
            )

            # Emit to workflow:submitted stream so dependency_worker can create timeline event
            # Dependency worker will check the workflow status and emit WORKFLOW_FAILED event
            await self.redis.xadd(
                default_sharding.get_stream_key("workflow:submitted", workflow_id).encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"timestamp": datetime.utcnow().isoformat().encode()
                }
            )

            return True  # Don't retry validation errors

        except Exception as e:
            # Other errors might be retryable (network issues, etc.)
            logger.error(f"Failed to load workflow: {e}", exc_info=True)
            # Log to Redis for queryability
            await self.log_worker_error(
                "process_message",
                e,
                workflow_id=workflow_id,
                workflow_path=workflow_path,
                stream=stream,
                message_id=message_id
            )

            # Emit failure event
            await self.redis.xadd(
                default_sharding.get_global_key("workflow:load:failed").encode(),
                {
                    b"workflow_id": workflow_id.encode(),
                    b"path": (workflow_path or "").encode(),
                    b"error": str(e).encode(),
                    b"error_type": b"runtime",
                    b"timestamp": datetime.utcnow().isoformat().encode()
                }
            )
            return False  # Retry on runtime exceptions

    async def load_workflow_from_path(
        self,
        path: str,
        format: Optional[str] = None
    ) -> Dict:
        """Load workflow from file path using unified file operations"""
        try:
            # Use unified file operations for loading and validation
            file_result = await self.file_ops.load_file(
                path=path,
                encoding='utf-8',
                validate=True  # This handles security and size validation
            )

            content = file_result['content']
            file_path = Path(path)

            # Detect format if not specified
            if not format:
                if path.endswith('.yaml') or path.endswith('.yml'):
                    format = 'yaml'
                elif path.endswith('.json'):
                    format = 'json'
                elif path.endswith('.py'):
                    format = 'python'
                else:
                    format = 'yaml'

            # Parse based on format
            if format == 'yaml':
                return yaml.safe_load(content)
            elif format == 'json':
                return json.loads(content)
            elif format == 'python':
                return await self.load_python_workflow(path)
            else:
                raise ValueError(f"Unsupported workflow format: {format}")

        except GleitzeitError:
            # Re-raise Gleitzeit errors as-is (already properly formatted)
            raise
        except Exception as e:
            # Convert other errors to ConfigurationError for backward compatibility
            raise ConfigurationError(f"Failed to load workflow from {path}: {str(e)}")


    async def load_python_workflow(self, path: str) -> Dict:
        """Load workflow from Python file"""
        spec = importlib.util.spec_from_file_location("workflow", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # Look for workflow definition
        if hasattr(module, 'workflow'):
            return module.workflow
        elif hasattr(module, 'get_workflow'):
            return module.get_workflow()
        else:
            raise ValueError(f"No workflow found in Python file: {path}")

    async def transform_workflow(self, raw_workflow: Dict, workflow_id: str) -> Dict:
        """Transform raw workflow into protocol-based format"""
        # If the workflow is nested under a 'workflow' key (common in YAML files), extract it
        if 'workflow' in raw_workflow and isinstance(raw_workflow['workflow'], dict):
            raw_workflow = raw_workflow['workflow']

        workflow = {
            'id': workflow_id,
            'name': raw_workflow.get('name', 'unnamed'),
            'description': raw_workflow.get('description', ''),
            'version': raw_workflow.get('version', '1.0.0'),
            'created_at': datetime.utcnow().isoformat(),
            'tasks': []
        }
        if raw_workflow.get('result') is not None:
            workflow['result'] = raw_workflow['result']       # what the run returns (core/run_result.py)

        # Transform each task
        raw_tasks = raw_workflow.get('tasks', [])

        if len(raw_tasks) > self.loader_config.MAX_TASKS_PER_WORKFLOW:
            raise ResourceLimitError(
                resource_type="workflow_tasks",
                current_value=len(raw_tasks),
                limit=self.loader_config.MAX_TASKS_PER_WORKFLOW
            )

        # First pass: transform tasks and build name-to-ID mapping
        name_to_id_map = {}
        transformed_tasks = []
        self.naming_problems = ([], [])         # (errors, warnings) - reported by validate_workflow
        from ..core import naming
        self.naming_problems[0].extend(naming.unknown_fields(raw_workflow, naming.WORKFLOW_FIELDS, "The workflow"))
        if not raw_workflow.get('name'):
            # (it became 'unnamed', so the check in validate_workflow never fired)
            self.naming_problems[0].append("The workflow needs a name (name: ...)")

        for position, raw_task in enumerate(raw_tasks, start=1):
            task = await self.transform_task(raw_task, workflow_id)
            transformed_tasks.append(task)
            if task.get('key') == task['id']:
                self.naming_problems[0].append(f"Task {position} needs a name (name: fetch, ...)")
            # the task's name (core/naming.py) -> its generated ID
            if task.get('key') and task['key'] != task['id']:
                if task['key'] in name_to_id_map:
                    self.naming_problems[0].append(
                        f"Task name '{task['key']}' is used twice - names must be unique (depends_on and "
                        f"${{{task['key']}}} refer to one task)")
                name_to_id_map[task['key']] = task['id']

        def map_body_names(task, enclosing):
            """Dependencies in (nested) bodies: names of the body itself or of an
            enclosing body stay names (each instance resolves them), the
            workflow's tasks become their ids; a loop's start likewise."""
            body = (task['loop'].get('tasks', []) if isinstance(task.get('loop'), dict)
                    else task['tasks'] if task.get('type') == 'map' and isinstance(task.get('tasks'), list)
                    else None)
            if body is None:
                return
            local = set(enclosing) | {t.get('key') for t in body}
            for body_task in body:
                body_task['dependencies'] = [d if d in local else name_to_id_map.get(d, d)
                                             for d in body_task.get('dependencies') or []]
                map_body_names(body_task, local)
            if isinstance(task.get('loop'), dict):
                start = task['loop'].get('start')
                if isinstance(start, str) and start.startswith('${') and start.endswith('}'):
                    source = start[2:-1].split('.')[0]
                    if source in name_to_id_map and source not in enclosing:
                        task['loop']['start_task'] = name_to_id_map[source]

        # Second pass: update dependencies to use IDs instead of names
        for task in transformed_tasks:
            map_body_names(task, set())
            if task.get('dependencies'):
                updated_deps = []
                for dep in task['dependencies']:
                    # If dependency is a name, map it to ID; otherwise keep as is
                    dep_id = name_to_id_map.get(dep, dep)
                    updated_deps.append(dep_id)
                task['dependencies'] = updated_deps
            workflow['tasks'].append(task)

        return workflow

    async def transform_task(self, raw_task: Dict, workflow_id: str) -> Dict:
        """Transform raw task into protocol-based format"""
        # Always generate a new ID - don't use any ID from the file
        task_id = str(uuid.uuid4())
        if isinstance(raw_task.get('loop'), dict):
            return await self._transform_loop(raw_task, task_id, workflow_id)
        if 'map' in raw_task and isinstance(raw_task.get('tasks'), list):
            return await self._transform_map_body(raw_task, task_id, workflow_id)
        task_type = raw_task.get('type', 'python')

        # Get protocol for task type
        if 'protocol' in raw_task:
            protocol = raw_task['protocol']
        elif task_type in self.type_to_protocol:
            protocol = self.type_to_protocol[task_type]
        else:
            # Unknown task type - this is a validation error
            task_name = raw_task.get('name', raw_task.get('id', 'unknown'))
            available_types = ', '.join(sorted(self.type_to_protocol.keys()))
            raise WorkflowValidationError(
                workflow_id=workflow_id,
                validation_errors=[f"Task '{task_name}': unsupported task type '{task_type}'. Available types: {available_types}"]
            )

        # Create protocol-based task structure
        # The task's name ("fetch", "process", ...): results are exposed under it
        # - inputs["fetch"] and ${fetch.field}. Internally tasks are addressed by
        # the generated UUID.
        task_key = self._task_name(raw_task) or task_id

        task = {
            'id': task_id,
            'key': task_key,
            'workflow_id': workflow_id,
            'name': task_key,
            'description': raw_task.get('description', ''),
            'protocol': protocol,
            'method': self._get_method_for_task(raw_task, task_type),
            'params': self._get_params_for_task(raw_task, task_type),
            'dependencies': raw_task.get('depends_on', raw_task.get('dependencies', [])),
            'timeout': self._timeout(raw_task, protocol),
            'retry': self._create_retry_config(raw_task.get('retry', {}))
        }
        # join rules (core/joins.py) - kept only when given, so existing
        # definitions stay as they were
        if raw_task.get('join') is not None:
            task['join'] = raw_task['join']
        if raw_task.get('optional') is not None:
            task['optional'] = raw_task['optional']
        if raw_task.get('cancel_remaining') is not None:
            task['cancel_remaining'] = raw_task['cancel_remaining']
        if raw_task.get('replay') is not None:            # replay: always (docs/decisions/replay.md)
            task['replay'] = raw_task['replay']
        # map (core/mapping.py): the task is the collector and template of one task per item
        for field in ('map', 'max_items'):
            if field in raw_task:
                task[field] = raw_task[field]

        return task

    # handler settings that give a task's timeout when it sets none
    HANDLER_TIMEOUT_KEYS = {"python/v1": "default_timeout", "shell/v1": "default_timeout",
                            "ollama/v1": "timeout", "vllm/v1": "timeout",
                            "openai/v1": "timeout"}
    MAX_TASK_TIMEOUT = 3600

    def _timeout(self, raw_task: Dict, protocol: str) -> int:
        """The task's timeout in seconds: its own `timeout:`, else its handler's
        configured default (handlers.python.config.default_timeout, ...), else
        300. Resolved here so the handler and lost-task detection (the
        ReconciliationWorker) use the same value - the loader used to write 300
        always, so configured defaults never applied."""
        given = raw_task.get('timeout')
        if given is not None:
            if isinstance(given, bool) or not isinstance(given, (int, float)) \
                    or not 1 <= given <= self.MAX_TASK_TIMEOUT:
                if getattr(self, 'naming_problems', None) is None:
                    self.naming_problems = ([], [])
                self.naming_problems[0].append(
                    f"Task {raw_task.get('name')}: timeout must be a number of seconds from 1 to "
                    f"{self.MAX_TASK_TIMEOUT} (a longer wait: a signal or timer task)")
                return 300
            return int(-(-given // 1))          # whole seconds, rounded up (2.5 -> 3, not 2)
        key = self.HANDLER_TIMEOUT_KEYS.get(protocol)
        configured = None
        if key and hasattr(self, 'config') and hasattr(self.config, 'get_handler_config'):
            configured = self.config.get_handler_config(protocol).get(key)
        if isinstance(configured, (int, float)) and not isinstance(configured, bool) and configured >= 1:
            return int(min(configured, self.MAX_TASK_TIMEOUT))
        return 300

    def _task_name(self, raw_task: Dict) -> Optional[str]:
        """The task's name (core/naming.py); naming errors and warnings are
        collected for validate_workflow."""
        from ..core import naming
        name, errors, warnings = naming.resolve(raw_task)
        errors = errors + naming.unknown_fields(raw_task)
        problems = getattr(self, 'naming_problems', None)
        if problems is None:
            problems = self.naming_problems = ([], [])
        problems[0].extend(e for e in errors if e not in problems[0])
        problems[1].extend(w for w in warnings if w not in problems[1])
        return name

    async def _transform_loop(self, raw_task: Dict, task_id: str, workflow_id: str) -> Dict:
        """A loop task (core/loops.py): the collector, with its body transformed
        like tasks (dependencies on other body tasks stay local keys; on outer
        tasks they are mapped to ids in transform_workflow)."""
        key = self._task_name(raw_task) or task_id
        spec = {k: v for k, v in raw_task['loop'].items() if k != 'tasks'}
        body = []
        for raw in raw_task['loop'].get('tasks') or []:
            if isinstance(raw, dict):
                body.append(await self.transform_task(raw, workflow_id))
        spec['tasks'] = body
        task = {
            'id': task_id, 'key': key, 'workflow_id': workflow_id, 'name': key,
            'description': raw_task.get('description', ''), 'type': 'loop',
            'dependencies': raw_task.get('depends_on', raw_task.get('dependencies', [])),
            'loop': spec,
        }
        for field in ('join', 'map', 'cancel_remaining', 'optional'):   # refused by validation
            if field in raw_task:
                task[field] = raw_task[field]
        return task

    async def _transform_map_body(self, raw_task: Dict, task_id: str, workflow_id: str) -> Dict:
        """A map whose items are a small graph (`tasks:` - core/mapping.py): the
        collector, with its body transformed like tasks (dependencies on other
        body tasks stay local names; on outer tasks they are mapped to ids in
        transform_workflow)."""
        key = self._task_name(raw_task) or task_id
        body = [await self.transform_task(raw, workflow_id) for raw in raw_task['tasks'] if isinstance(raw, dict)]
        task = {
            'id': task_id, 'key': key, 'workflow_id': workflow_id, 'name': key,
            'description': raw_task.get('description', ''), 'type': 'map',
            'dependencies': raw_task.get('depends_on', raw_task.get('dependencies', [])),
            'tasks': body,
        }
        for field in ('map', 'max_items', 'join', 'cancel_remaining', 'optional', 'replay', 'method', 'params'):
            if field in raw_task:                     # method / params are refused by validation
                task[field] = raw_task[field]
        return task

    def _create_retry_config(self, retry_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Create proper retry configuration with exponential backoff."""
        # Map workflow retry configuration to format used by StatelessRetryService.
        # Also accepts that format itself (strategy/base_delay/max_retries), so a
        # stored definition can be submitted again unchanged (replay).
        if not isinstance(retry_dict, dict):
            retry_dict = {}          # reported by validation (core/naming.unknown_fields)
        strategy = retry_dict.get('backoff') or retry_dict.get('strategy') or 'exponential'
        if strategy not in ('linear', 'fixed', 'exponential_jitter'):
            # exponential (the default): with jitter unless `jitter: false` (it was ignored)
            strategy = 'exponential_jitter' if retry_dict.get('jitter', True) else 'exponential'

        return {
            'max_retries': retry_dict.get('max_attempts', 3) - 1 if 'max_attempts' in retry_dict else retry_dict.get('max_retries', 2),  # Default to 2 retries (3 attempts total)
            'strategy': strategy,
            'base_delay': retry_dict.get('delay', retry_dict.get('base_delay', 1.0)),
            'max_delay': retry_dict.get('max_delay', 30.0),
            'jitter': retry_dict.get('jitter', True),
            'multiplier': retry_dict.get('multiplier', 2.0)
        }

    def _get_method_for_task(self, raw_task: Dict, task_type: str) -> str:
        """Get the JSON-RPC method for a task"""
        if 'method' in raw_task:
            return raw_task['method']

        # Get protocol for this task type
        protocol = self.type_to_protocol.get(task_type)
        if not protocol:
            # Unknown task type - will be caught in validation
            return f"{task_type}/execute"

        # Get first available method for the protocol as default
        if protocol in self.supported_methods:
            methods = self.supported_methods[protocol]
            if methods:
                # Try to pick the most appropriate default method
                # Prefer 'execute' or 'sleep' methods as defaults
                for preferred in ['execute', 'sleep', 'wait', 'run', 'call']:
                    for method in methods:
                        if preferred in method:
                            return method
                # If no preferred method found, return first available
                return methods[0]

        # Fallback - construct a method name from protocol
        protocol_base = protocol.split('/')[0]
        return f"{protocol_base}/execute"

    def _get_params_for_task(self, raw_task: Dict, task_type: str) -> Dict:
        """Get the parameters for a task - just pass through as-is"""
        # Simply return params as provided - no transformation
        # The handler is responsible for validating its own params
        return raw_task.get('params', {})

    # Parameters that are code: a value spliced into them as text becomes part of
    # the program - a fetched page or a model's answer in `code` is Python source
    # (audit 0.5.6, S6). Such values go in through `inputs` (Python) / `args`
    # (shell) / the validation's `context`, where they stay data.
    CODE_PARAMS = {"python/execute": ("code",), "python/eval": ("expression",),
                   "shell/exec": ("command",), "validation/evaluate": ("conditions", "custom_logic")}
    # placeholders that are Gleitzeit's own values, not data from outside
    SAFE_REFERENCES = {"item_index", "iteration", "workflow"}

    def _code_reference_problems(self, method: Optional[str], params: Dict) -> List[str]:
        from ..core.resolution import REFERENCE
        problems = []
        data_roots = getattr(self, "_data_roots", set()) | {"item", "previous"}
        for name in self.CODE_PARAMS.get(method or "", ()):
            value = params.get(name)
            if name == "command" and isinstance(value, list):
                value = value[:1]                      # the program; the rest are arguments
            texts = value if isinstance(value, list) else [value]
            for text in texts:
                if not isinstance(text, str):
                    continue
                for ref in REFERENCE.findall(text):
                    root = ref.split(".")[0].split("[")[0]
                    if root in data_roots and root not in self.SAFE_REFERENCES:
                        where = {"command": "args", "conditions": "context",
                                 "custom_logic": "context"}.get(name, "inputs")
                        problems.append(f"'${{{ref}}}' in '{name}' would make data part of the code - "
                                        f"pass it through '{where}' (e.g. {where}: {{x: \"${{{ref}}}\"}})")
        return problems

    @staticmethod
    def _task_names(workflow: Dict) -> set:
        """Every task name of a definition, bodies of maps and loops included."""
        found = set()

        def walk(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key == "tasks" and isinstance(value, list):
                        for t in value:
                            if isinstance(t, dict):
                                found.update(str(t[k]) for k in ("key", "id", "name") if t.get(k))
                    walk(value)
            elif isinstance(obj, list):
                for value in obj:
                    walk(value)
        walk(workflow)
        return found

    def validate_workflow(self, workflow: Dict, _nested: bool = False) -> List[str]:
        """
        Validate workflow structure and task parameters.
        """
        errors = []
        if not _nested:
            self._data_roots = self._task_names(workflow)

        # Check required fields
        if not workflow.get('name'):
            errors.append("Workflow must have a 'name' field")

        # Validate tasks
        tasks = workflow.get('tasks', [])
        if not tasks:
            errors.append("Workflow must have at least one task")
            return errors

        # Errors name tasks by the id the author wrote (kept as `key`), not the internal one
        names = {t.get('id'): t.get('key') or t.get('id') for t in tasks}
        if not _nested:
            from ..core import run_result
            errors += run_result.problems(workflow.get('result'), list(names.values()))

        task_ids = set()
        for idx, task in enumerate(tasks):
            task_id = task.get('id')
            if not task_id:
                errors.append(f"Task at index {idx} must have an 'id' field")
                continue

            if task_id in task_ids:
                errors.append(f"Duplicate task ID: {names.get(task_id, task_id)}")
            else:
                task_ids.add(task_id)
            if task.get('type') in ('loop', 'map'):
                continue                    # a loop / map-with-body collector does no work itself (checked below)

            # Validate task type/protocol
            task_type = task.get('type')
            protocol = task.get('protocol')

            if task_type:
                # Map type to protocol
                protocol = self.type_to_protocol.get(task_type)
                if not protocol:
                    errors.append(f"Task {names.get(task_id, task_id)}: unsupported type '{task_type}'")
            elif not protocol:
                errors.append(f"Task {names.get(task_id, task_id)} must have either 'type' or 'protocol' field")
            else:
                # Validate that the protocol is supported
                if protocol not in self.supported_methods:
                    errors.append(
                        f"Task {names.get(task_id, task_id)}: unsupported protocol '{protocol}'. "
                        f"Available protocols: {', '.join(sorted(self.supported_methods.keys()))}"
                    )

            # Validate method and required parameters (the type's default method
            # if none is given - so a python task without `code` is caught here)
            method = task.get('method') or (self._get_method_for_task(task, task_type) if task_type and protocol else None)
            if method and protocol in self.supported_methods and method not in self.supported_methods[protocol]:
                errors.append(
                    f"Task {names.get(task_id, task_id)}: method '{method}' is not supported by {protocol}. "
                    f"Available: {', '.join(sorted(self.supported_methods[protocol]))}"
                )
            elif method and method in self.method_requirements:
                params = task.get('params', {})
                required_params = self.method_requirements[method].get('required', [])

                for param in required_params:
                    if param not in params:
                        errors.append(f"Task {names.get(task_id, task_id)}: missing required parameter '{param}' for method '{method}'")

                # Unknown parameters: a handler ignores them, so a typo or a
                # misplaced setting would silently do nothing
                known = set(required_params) | set(self.method_requirements[method].get('optional', [])) \
                    | self.COMMON_PARAMS | set(json_answer.PARAMS)     # checked by json_answer.problems
                for param in sorted(set(params) - known):
                    errors.append(f"Task {names.get(task_id, task_id)}: "
                                  + self._unknown_param_hint(param, method, known))
                problem = self._on_failure_problem(protocol, params)
                if problem:
                    errors.append(f"Task {names.get(task_id, task_id)}: {problem}")
                errors += [f"Task {names.get(task_id, task_id)}: {p}" for p in json_answer.problems(method, params)]
                from ..core import signals as _signals
                errors += [f"Task {names.get(task_id, task_id)}: {p}" for p in _signals.name_problems(method, params)]
                from ..core import files as run_files
                for param in run_files.READ_PARAMS:
                    errors += [f"Task {names.get(task_id, task_id)}: {p}"
                               for p in run_files.spec_problems(params.get(param), param)]
                if protocol == "http/v1":
                    errors += [f"Task {names.get(task_id, task_id)}: {p}" for p in run_files.http_problems(params)]
                errors += [f"Task {names.get(task_id, task_id)}: {p}"
                           for p in self._code_reference_problems(method, params)]

        graph_errors, self.last_warnings = self._check_graph(tasks, names, task_ids)
        errors += graph_errors
        if not _nested:
            naming_errors, naming_warnings = getattr(self, 'naming_problems', None) or ([], [])
            errors += naming_errors
            self.last_warnings += naming_warnings
        joins_errors, joins_warnings = self._check_joins(tasks, names)
        errors += joins_errors
        self.last_warnings += joins_warnings
        if not _nested:
            loop_errors, loop_warnings = self._check_loops(workflow, tasks, names)
            errors += [e for e in loop_errors if e not in errors]
            self.last_warnings += [w for w in loop_warnings if w not in self.last_warnings]

        # Validate dependencies reference existing tasks
        for task in tasks:
            task_id = task.get('id')
            if not task_id:
                continue  # Already reported as error in first loop

            dependencies = task.get('depends_on', task.get('dependencies', []))
            for dep in dependencies:
                if dep not in task_ids:
                    errors.append(f"Task {names.get(task_id, task_id)} has unknown dependency: {names.get(dep, dep)}")

        return errors

    @staticmethod
    def _body_of(task: Dict):
        if task.get('type') == 'loop' or isinstance(task.get('loop'), dict):
            return (task.get('loop') or {}).get('tasks') or []
        if 'map' in task and isinstance(task.get('tasks'), list):
            return task['tasks']
        return None

    def _check_loops(self, workflow: Dict, tasks: List[Dict], names: Dict[str, str]):
        """(errors, warnings) for loop tasks and maps with a body (core/loops.py,
        core/mapping.py): their own rules, then their first instance (iteration
        1 / item 0) validated as the graph it will be - and the maps / loops in
        it the same way (nesting, docs/decisions/control-flow.md, 2d)."""
        errors, warnings = [], []
        # body names become instance names (critique#2, research[0]): unique
        # across the run, at every depth
        # - also within one owner: a loop in a map body and a task in that loop's
        # body with the same name became one name and broke the loop (two
        # "final" tasks) - so: two different tasks, one name -> an error
        seen = {(t.get('key') or t.get('id')): ("the workflow", id(t)) for t in tasks}
        clash_within = []       # a name twice in one body: its first instance cannot be made

        def walk(task, owner):
            for b in self._body_of(task) or []:
                k = b.get('key')
                if k in seen and seen[k][1] != id(b):
                    where = seen[k][0]
                    used = "in its body already" if where == owner else f"by {where} already"
                    if where == owner:
                        clash_within.append(k)
                    errors.append(f"Task {owner}: body task '{k}' - the name is used {used} "
                                  f"(body task names are local, but unique in the run)")
                seen.setdefault(k, (owner, id(b)))
                walk(b, owner)
        for task in tasks:
            walk(task, names.get(task.get('id'), task.get('id')))
        if clash_within:        # the first instances could not be made consistently
            return errors, warnings
        collectors = [t for t in tasks if self._body_of(t) is not None]
        found_errors, found_warnings = self._check_bodies(workflow, list(tasks), collectors)
        return errors + found_errors, warnings + found_warnings

    def _check_bodies(self, workflow: Dict, context: List[Dict], collectors: List[Dict]):
        from ..core import loops, mapping
        errors, warnings = [], []
        names = {t.get('id'): t.get('key') or t.get('id') for t in context}
        outer_keys = list(names.values())
        for task in collectors:
            me = names.get(task.get('id'), task.get('id'))
            dep_keys = [names.get(d, d) for d in task.get('dependencies') or []]
            readable_body = [{**t, 'dependencies': [names.get(d, d) for d in t.get('dependencies') or []]}
                             for t in self._body_of(task)]
            if isinstance(task.get('loop'), dict):
                kind = "loop"
                problems = loops.check({**task, 'loop': {**task['loop'], 'tasks': readable_body}}, dep_keys,
                                       [k for k in outer_keys if k != me])
            else:
                kind = "map item"
                problems = mapping.check_body({**task, 'tasks': readable_body}, dep_keys)
            errors += [f"Task {me}: {p}" for p in problems]
            if problems:
                continue
            try:
                first = (loops.iteration_tasks(task, 1) if kind == "loop"
                         else mapping.item_tasks(task, None, 0, validating=True))
            except (loops.LoopError, mapping.MapError) as e:
                errors.append(f"Task {me}: {e}")
                continue
            first_names = [t['key'] for t in first]
            # A running run (tasks added through the API) has real instances of
            # this loop / map already - `decide#1`, `research[0]`: left out here,
            # else they and the made-up first instance share names, and references
            # resolve to the one of them a task does not depend on
            base = [t for t in context
                    if not any(level.get('task') == me for level in t.get('scope') or [])]
            saved = self.last_warnings
            nested = self.validate_workflow({**workflow, 'tasks': base + first}, _nested=True)
            errors += [f"Task {me} ({kind}): {e}" for e in nested if any(n in e for n in first_names)]
            warnings += [f"Task {me} ({kind}): {w}" for w in self.last_warnings if any(n in w for n in first_names)]
            self.last_warnings = saved
            inner = [t for t in first if self._body_of(t) is not None]
            if inner:                                   # maps / loops in the body: their first instance too
                more_errors, more_warnings = self._check_bodies(workflow, base + first, inner)
                errors += more_errors
                warnings += more_warnings
        return errors, warnings

    @staticmethod
    def _check_joins(tasks: List[Dict], names: Dict[str, str]):
        """(errors, warnings) for join rules and optional (core/joins.py)."""
        from ..core import joins
        from ..core.resolution import references
        errors, warnings = [], []
        from ..core import mapping
        for task in tasks:
            me = names.get(task.get('id'), task.get('id'))
            deps = task.get('dependencies') or []
            if mapping.is_map(task):
                errors += [f"Task {me}: {e}" for e in mapping.check(task, [names.get(d, d) for d in deps])]
                # a map's join rule applies to its instances (up to max_items of them)
                if 'join' in task:
                    limit = task.get('max_items') if isinstance(task.get('max_items'), int) else mapping.DEFAULT_MAX_ITEMS
                    problem = joins.check(task['join'], limit, task.get('cancel_remaining'))
                    if problem:
                        errors.append(f"Task {me}: {problem}")
                elif 'cancel_remaining' in task:
                    problem = joins.check(None, 1, task['cancel_remaining'])
                    if problem:
                        errors.append(f"Task {me}: {problem}")
                continue
            if 'join' in task:
                if not deps:
                    errors.append(f"Task {me}: a join rule needs dependencies")
                else:
                    problem = joins.check(task['join'], len(deps), task.get('cancel_remaining'))
                    if problem:
                        errors.append(f"Task {me}: {problem}")
                if deps and joins.tolerates_failure(task['join']):
                    # a dependency may have failed or been skipped - it has no result then
                    dep_keys = {names.get(d, d) for d in deps}
                    used = sorted({r.split('.')[0] for r in references(task.get('params') or {})} & dep_keys)
                    if used:
                        warnings.append(
                            f"Task {me}: join {task['join']!r} may run without some dependencies, "
                            f"but its params reference {', '.join('${' + u + '...}' for u in used)} - "
                            f"if that one did not complete, the task fails; read inputs[...] instead "
                            f"(inputs['_join'] says which completed)")
            if 'optional' in task and not isinstance(task['optional'], bool):
                errors.append(f"Task {me}: optional must be true or false")
            if 'cancel_remaining' in task and 'join' not in task:
                problem = joins.check(None, len(deps), task['cancel_remaining'])
                if problem:
                    errors.append(f"Task {me}: {problem}")
            if task.get('cancel_remaining') is True and 'join' in task:
                # a dependency another task needs as well would be cancelled for it too
                for d in deps:
                    others = [names.get(t.get('id'), t.get('id')) for t in tasks
                              if t is not task and d in (t.get('dependencies') or [])]
                    if others:
                        warnings.append(
                            f"Task {me}: cancel_remaining may cancel {names.get(d, d)}, which "
                            f"{', '.join(sorted(others))} depend(s) on as well")
        return errors, warnings

    # Parameters every task may have (`timeout` is read by several handlers)
    COMMON_PARAMS = frozenset({'timeout'})
    # What a validation's dependents do when it is invalid (DependencyWorker)
    ON_FAILURE = ("skip", "block", "fail", "continue")

    @classmethod
    def _on_failure_problem(cls, protocol: str, params: Dict) -> Optional[str]:
        """A validation task's `on_failure` must be one the DependencyWorker
        knows - any other value let the dependents run, as `continue` does, so
        a typo (`skp`) silently turned a skip into a run. A reference is
        resolved at run time and not checked here."""
        import difflib
        value = params.get('on_failure') if protocol == 'validation/v1' else None
        if value is None or (isinstance(value, str) and '${' in value) or value in cls.ON_FAILURE:
            return None
        close = difflib.get_close_matches(str(value), cls.ON_FAILURE, n=1, cutoff=0.6)
        hint = f" - did you mean {close[0]}?" if close else ""
        return f"on_failure must be one of {', '.join(cls.ON_FAILURE)}, not '{value}'{hint}"

    @staticmethod
    def _unknown_param_hint(param: str, method: str, known: set) -> str:
        import difflib
        if param == 'method' and method.startswith('http/'):
            return ("'method' is not a parameter - the HTTP method is the task's method: "
                    "`method: http/post` next to `type: http` (default http/get)")
        close = difflib.get_close_matches(param, sorted(known), n=1)
        return (f"unknown parameter '{param}' for {method}"
                + (f" - did you mean '{close[0]}'?" if close else "")
                + f" (parameters: {', '.join(sorted(known))})")

    @staticmethod
    def _check_graph(tasks: List[Dict], names: Dict[str, str], task_ids: set):
        """(errors, warnings): cycles, and references (`${task.field}`) to tasks the
        referencing task does not depend on (it could run before them). A `${name}`
        whose name is no task is plain text - a warning, as it may be a typo."""
        from ..core.resolution import references
        errors, warnings = [], []
        deps = {t['id']: [d for d in t.get('depends_on', t.get('dependencies', [])) if d in task_ids]
                for t in tasks if t.get('id')}

        # cycles (depth-first search; each cycle reported once)
        state, reported = {}, set()

        def visit(node, path):
            state[node] = 'active'
            for dep in deps.get(node, []):
                if state.get(dep) == 'active':
                    cycle = path[path.index(dep):] + [dep]
                    if frozenset(cycle) not in reported:
                        reported.add(frozenset(cycle))
                        errors.append("Circular dependency: " + " -> ".join(names.get(c, c) for c in cycle))
                elif dep not in state:
                    visit(dep, path + [dep])
            state[node] = 'done'
        for node in deps:
            if node not in state:
                visit(node, [node])

        def ancestors(node):
            seen, stack = set(), list(deps.get(node, []))
            while stack:
                n = stack.pop()
                if n not in seen:
                    seen.add(n)
                    stack.extend(deps.get(n, []))
            return seen

        by_key = {names.get(i, i): i for i in deps}
        for task in tasks:
            tid = task.get('id')
            if not tid:
                continue
            upstream = None
            # a map, a map body's task - or a task in a loop / map nested in a map item
            is_map = 'map' in task or any(level.get('kind') == 'map' for level in task.get('scope') or [])
            for ref in references(task.get('params') or {}):
                if is_map and (ref == 'item_index' or ref == 'item' or ref.startswith('item.')):
                    continue                    # the map's element, filled in per instance
                head = ref.split('.')[0]
                target = by_key.get(head) or (head if head in deps else None)
                me = names.get(tid, tid)
                if target is None and head == 'workflow':
                    if ref not in ('workflow.id', 'workflow.name'):
                        errors.append(f"Task {me}: ${{{ref}}} - use ${{workflow.id}} or ${{workflow.name}}")
                    continue
                if target is None:
                    warnings.append(f"Task {me}: ${{{ref}}} is not a reference ('{head}' is no task "
                                    f"of this workflow) - it stays as text. A typo? (write $${{...}} "
                                    f"to mark literal text)")
                    continue
                upstream = ancestors(tid) if upstream is None else upstream
                if target == tid:
                    errors.append(f"Task {me}: ${{{ref}}} refers to the task itself")
                elif target not in upstream:
                    errors.append(f"Task {me}: uses ${{{ref}}} but does not depend on '{head}' - "
                                  f"add depends_on: [{head}] (otherwise it may run first)")

            # files: / images: the files of a task upstream - or of a body task of a map upstream
            from ..core import files as run_files
            params_ = task.get('params') or {}
            specs = [(param, spec) for param in run_files.READ_PARAMS
                     for spec in run_files.specs_of(params_.get(param))
                     if not run_files.spec_problems(params_.get(param), param)]
            if specs:
                upstream = ancestors(tid) if upstream is None else upstream
                me = names.get(tid, tid)
                body_of = {}                     # body task name -> its map, for the maps upstream
                for up_id in upstream:
                    up_task = next((t for t in tasks if t.get('id') == up_id), {})
                    for body in up_task.get('tasks') or []:
                        if isinstance(body, dict) and (body.get('name') or body.get('key')):
                            body_of[body.get('name') or body.get('key')] = up_id
                # a map item's tasks (make[0]) are named in files: as in the body (make)
                body_names = {t.get('body_key'): t['id'] for t in tasks if t.get('body_key') and t.get('id')}
                for param, spec in specs:
                    source, _ = run_files.parse_spec(spec)
                    target = by_key.get(source) or body_names.get(source)
                    if target == tid:
                        errors.append(f"Task {me}: {param}: '{spec}' - a task cannot read its own files")
                    elif target in upstream or source in body_of:
                        continue
                    elif target is not None:
                        errors.append(f"Task {me}: reads files of '{source}' but does not depend on it - "
                                      f"add depends_on: [{source}] (otherwise it may run first)")
                    else:
                        errors.append(f"Task {me}: {param}: '{spec}' - '{source}' is no task before this one")
        return errors, warnings

    def generate_workflow_id(self) -> str:
        """Generate unique workflow ID"""
        return f"workflow_{uuid.uuid4().hex[:12]}"