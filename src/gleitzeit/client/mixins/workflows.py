"""
Workflow operations mixin for Gleitzeit client.

Provides methods for submitting, querying, and managing workflows.
"""

import logging
import uuid
import asyncio

import aiohttp
from typing import Dict, Any, Optional, List
from dataclasses import dataclass

from ...core.statuses import WORKFLOW_FINAL
from .retry import OutcomeUnknownError, _check_replay, _check_run, _slow_read

logger = logging.getLogger(__name__)


@dataclass
class WorkflowResponse:
    """Workflow submission response."""
    workflow_id: str
    status: str
    message: str
    submitted_at: str


@dataclass
class WorkflowStatus:
    """Workflow status information."""
    workflow_id: str
    status: str
    created_at: str
    updated_at: str
    completed_at: Optional[str] = None
    error: Optional[str] = None
    progress: Optional[Dict[str, Any]] = None


class WorkflowMixin:
    """
    Workflow operations mixin.

    Provides methods for:
    - Submitting workflows
    - Querying workflow status
    - Canceling workflows
    - Batch operations
    - Workflow validation
    """

    async def submit_workflow(
        self,
        workflow: Dict[str, Any],
        workflow_id: Optional[str] = None,
        priority: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        labels: Optional[List[str]] = None,
    ) -> WorkflowResponse:
        """
        Submit a workflow for execution.

        Result Chaining:
            Results of a task's dependencies arrive in its `inputs`, keyed by the
            task ids you wrote; `${task.field}` in params inserts a value:
                ```python
                workflow = {
                    "name": "example",
                    "tasks": [
                        {"name": "generate", "type": "python",
                         "params": {"code": "result = {'number': 42}"}},
                        {"name": "process", "type": "python", "depends_on": ["generate"],
                         "params": {"code": "result = inputs['generate']['number'] * 2"}},
                    ],
                }
                ```

            To write workflows as Python functions (@gleitzeit.task,
            @gleitzeit.workflow, results by task id) see docs/PYTHON_API.md.

        Args:
            workflow: Workflow definition
            workflow_id: Optional workflow ID (generated if not provided)
            priority: Optional priority (higher = more important)
            metadata: Optional metadata to attach
            labels: Labels kept with the run (e.g. ["test"]); those in the
                environment variable GLEITZEIT_LABELS (comma-separated) are added -
                the test suite marks its runs so

        Returns:
            WorkflowResponse with submission details

        Raises:
            ValueError: If workflow is invalid
            AuthenticationError: If authentication fails
        """
        # Generate workflow ID if not provided
        if not workflow_id:
            workflow_id = f"workflow-{uuid.uuid4()}"

        request_data = {
            "workflow": workflow,
            "workflow_id": workflow_id
        }

        if priority is not None:
            request_data["priority"] = priority

        if metadata:
            request_data["metadata"] = metadata

        import os
        all_labels = list(dict.fromkeys(list(labels or []) + [
            l.strip() for l in os.environ.get("GLEITZEIT_LABELS", "").split(",") if l.strip()]))
        if all_labels:
            request_data["labels"] = all_labels

        try:
            response = await self._request(
                "POST",
                "/workflows/submit",
                json_data=request_data
            )

            logger.info(f"Submitted workflow {workflow_id}: {response.get('status')}")
            return WorkflowResponse(**response)

        except OutcomeUnknownError as e:
            e.run_id = workflow_id
            e.checks = [f"gleitzeit workflow status {workflow_id} --api-url {self.api_url}"]
            logger.error(f"Submitting workflow {workflow_id}: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to submit workflow {workflow_id}: {e}")
            raise

    async def submit_workflows_batch(
        self,
        workflows: List[Dict[str, Any]],
        max_concurrent: int = 5
    ) -> List[WorkflowResponse]:
        """
        Submit multiple workflows concurrently.

        Args:
            workflows: List of workflow definitions
            max_concurrent: Maximum concurrent submissions

        Returns:
            List of WorkflowResponse objects
        """
        semaphore = asyncio.Semaphore(max_concurrent)

        # each run's id chosen before it is sent: a failed item keeps it, so an
        # unknown outcome can be checked (each item is sent at most once)
        ids = [f"workflow-{uuid.uuid4()}" for _ in workflows]

        async def submit_with_semaphore(workflow: Dict[str, Any], workflow_id: str) -> WorkflowResponse:
            async with semaphore:
                return await self.submit_workflow(workflow, workflow_id=workflow_id)

        tasks = [submit_with_semaphore(w, i) for w, i in zip(workflows, ids)]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        responses = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Failed to submit workflow {i} ({ids[i]}): {result}")
                # Create error response
                responses.append(WorkflowResponse(
                    workflow_id=ids[i],
                    status="outcome_unknown" if isinstance(result, OutcomeUnknownError) else "failed",
                    message=str(result),
                    submitted_at=""
                ))
            else:
                responses.append(result)

        return responses

    async def get_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """
        Get workflow details.

        Args:
            workflow_id: Workflow ID

        Returns:
            Workflow information
        """
        return await self._request(
            "GET",
            f"/workflows/{workflow_id}"
        )

    async def get_workflow_status(self, workflow_id: str) -> WorkflowStatus:
        """
        Get workflow status.

        Args:
            workflow_id: Workflow ID

        Returns:
            WorkflowStatus object
        """
        response = await self.get_workflow(workflow_id)

        state = response.get('state', {})
        data_section = response.get('data', {})

        status = state.get('status') or response.get('status', 'unknown')
        created_at = state.get('submitted_at') or response.get('created_at', '')
        updated_at = state.get('updated_at') or response.get('updated_at', '')
        completed_at = data_section.get('completed_at') or response.get('completed_at')
        error = state.get('error') or data_section.get('error') or response.get('error')

        return WorkflowStatus(
            workflow_id=response.get("workflow_id", workflow_id),
            status=status,
            created_at=created_at,
            updated_at=updated_at,
            completed_at=completed_at,
            error=error,
            progress=response.get("progress")
        )

    async def get_workflow_tasks(self, workflow_id: str) -> List[Dict[str, Any]]:
        """
        Get all tasks for a workflow.

        Args:
            workflow_id: Workflow ID

        Returns:
            List of task information
        """
        response = await self._request(
            "GET",
            f"/workflows/{workflow_id}/tasks"
        )
        return response.get("tasks", [])

    async def add_tasks(self, workflow_id: str, tasks: List[Dict[str, Any]],
                        author: Optional[str] = None) -> Dict[str, Any]:
        """Add tasks to a running workflow (a new version of its graph).

        Tasks are given as in a definition and may depend on existing tasks by
        their names. Returns {"workflow_id", "version", "commit", "tasks":
        [{"name", "task_id"}], "warnings"}; raises if they are invalid or the
        workflow is not running.
        """
        with _check_run(self, workflow_id):
            return await self._request("POST", f"/workflows/{workflow_id}/tasks",
                                       json_data={"tasks": tasks, "author": author})

    async def send_signal(self, workflow_id: str, name: str, payload: Optional[Dict[str, Any]] = None,
                          sender: Optional[str] = None) -> Dict[str, Any]:
        """Send a signal to a running workflow (e.g. approve a step a
        `signal/wait` task waits for). Kept until a task waits for it."""
        with _check_run(self, workflow_id):
            return await self._request("POST", f"/workflows/{workflow_id}/signals/{name}",
                                       json_data={"payload": payload or {}, "sender": sender})

    async def get_workflow_history(self, workflow_id: str, verify: bool = False,
                                   timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        """The workflow's versions: v0 (as submitted) and each commit on top
        (cause, author, time, tasks). With verify=True the history is re-hashed
        and the result is {"versions", "verified", "problems"} - an expensive
        read: `timeout` seconds (default: the client's), not retried."""
        response = await self._request("GET", f"/workflows/{workflow_id}/history",
                                       params={"verify": "true"} if verify else None,
                                       **(_slow_read(timeout) if verify else {}))
        return response if verify else response.get("versions", [])

    async def get_workflow_report(self, workflow_id: str, format: str = "json", timeout: Optional[float] = None):
        """The run's report (docs/decisions/reports.md): the result, the outcome, every
        task, the history - a dict; format="markdown" gives the Markdown text.
        An expensive read (minutes on large runs): `timeout` seconds (default:
        the client's), not retried - a retry would compute it again."""
        return await self._request("GET", f"/workflows/{workflow_id}/report", params={"format": format},
                                   **_slow_read(timeout))

    async def get_workflow_graph(self, workflow_id: str, version: Optional[int] = None) -> Dict[str, Any]:
        """The workflow's graph at a version (default: the latest)."""
        return await self._request("GET", f"/workflows/{workflow_id}/graph",
                                   params={"version": version} if version is not None else None)

    async def cancel_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """
        Cancel a workflow.

        Args:
            workflow_id: Workflow ID

        Returns:
            Cancellation result
        """
        with _check_run(self, workflow_id):
            response = await self._request(
                "POST",
                f"/workflows/{workflow_id}/cancel"
            )
        logger.info(f"Cancelled workflow {workflow_id}")
        return response

    async def pause_workflow(self, workflow_id: str, reason: Optional[str] = None,
                             by: Optional[str] = None) -> Dict[str, Any]:
        """Pause a running workflow: no new task of it starts until resume_workflow.
        Tasks running now finish; timers keep running, signals are received."""
        with _check_run(self, workflow_id):
            return await self._request("POST", f"/workflows/{workflow_id}/pause",
                                       json_data={"reason": reason, "by": by})

    async def resume_workflow(self, workflow_id: str, by: Optional[str] = None) -> Dict[str, Any]:
        """Resume a paused workflow (a failed one: retry_workflow)."""
        with _check_run(self, workflow_id):
            return await self._request("POST", f"/workflows/{workflow_id}/resume", json_data={"by": by})

    async def archive_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """Archive one finished run now (instead of after keep_in_redis_days):
        it moves to the archive and stays readable there."""
        return await self._request("POST", f"/workflows/{workflow_id}/archive")

    async def archive_workflows(self, workflow_ids: Optional[List[str]] = None, *,
                                finished_after: Optional[str] = None, finished_before: Optional[str] = None,
                                older_than_hours: Optional[float] = None, status: Optional[List[str]] = None,
                                all_finished: bool = False, dry_run: bool = False,
                                limit: int = 100) -> Dict[str, Any]:
        """Archive finished runs now - by id, or by finish time (ISO 8601; no
        zone: UTC) and status. At most `limit` per call; the answer's
        `remaining` says how many selected runs are left for another call."""
        body = {"workflow_ids": workflow_ids, "finished_after": finished_after, "finished_before": finished_before,
                "older_than_hours": older_than_hours, "status": status, "all_finished": all_finished,
                "dry_run": dry_run, "limit": limit}
        return await self._request("POST", "/workflows/archive",
                                   json_data={k: v for k, v in body.items() if v not in (None, [])})

    async def cancel_workflows_batch(
        self,
        workflow_ids: List[str],
        max_concurrent: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Cancel multiple workflows concurrently.

        Args:
            workflow_ids: List of workflow IDs
            max_concurrent: Maximum concurrent cancellations

        Returns:
            List of cancellation results
        """
        semaphore = asyncio.Semaphore(max_concurrent)

        async def cancel_with_semaphore(workflow_id: str) -> Dict[str, Any]:
            async with semaphore:
                try:
                    return await self.cancel_workflow(workflow_id)
                except Exception as e:
                    return {"workflow_id": workflow_id, "error": str(e)}

        tasks = [cancel_with_semaphore(wid) for wid in workflow_ids]
        return await asyncio.gather(*tasks)

    # How long waiting rides out an unreachable server when no timeout is given
    UNREACHABLE_TIMEOUT = 600

    @staticmethod
    def _server_away(e: BaseException) -> bool:
        """The server cannot be reached (restarting, gone for a moment) - not an
        answer about the run: connection errors, timeouts, 5xx."""
        import aiohttp
        if isinstance(e, aiohttp.ClientResponseError):
            return e.status >= 500
        return isinstance(e, (aiohttp.ClientConnectionError, asyncio.TimeoutError, ConnectionError))

    async def wait_for_workflow(
        self,
        workflow_id: str,
        timeout: Optional[float] = None,
        poll_interval: float = 2,
        unreachable_timeout: Optional[float] = None,
    ) -> WorkflowStatus:
        """
        Wait for a workflow to finish.

        The run goes on in the server while this waits: a server that cannot be
        reached for a while (restarted, a network hiccup) is waited for - it
        used to end the wait with "Cannot connect to host" while the run went
        on. It gives up at `timeout`, or - without one - after the server was
        unreachable for `unreachable_timeout` seconds (default 600).

        Raises:
            TimeoutError: the run did not finish within `timeout`
            ConnectionError: the server stayed unreachable (the run may still go on)
        """
        loop = asyncio.get_event_loop()
        start_time = loop.time()
        away_since = None
        away_limit = unreachable_timeout or self.UNREACHABLE_TIMEOUT

        while True:
            try:
                status = await self.get_workflow_status(workflow_id)
            except Exception as e:
                if not self._server_away(e):
                    raise
                now = loop.time()
                if away_since is None:
                    away_since = now
                    logger.warning(f"Server unreachable while waiting for {workflow_id} ({e}) - the run goes "
                                   f"on there; waiting for the server")
                if not timeout and now - away_since > away_limit:
                    raise ConnectionError(
                        f"The server was unreachable for {away_limit:.0f} s while waiting for {workflow_id}; "
                        f"the run may still be going on - wait_for_workflow('{workflow_id}') waits again") from e
            else:
                if away_since is not None:
                    logger.warning(f"Server reachable again after {loop.time() - away_since:.0f} s")
                    away_since = None
                # the one list (core/statuses.py) - completed_with_skips was missing
                # here once, so waiting ran into the timeout
                if status.status in WORKFLOW_FINAL:
                    return status

            if timeout and (loop.time() - start_time) > timeout:
                raise TimeoutError(f"Workflow {workflow_id} did not complete within {timeout} seconds")

            await asyncio.sleep(poll_interval)

    async def replay_workflow(self, workflow_id: str, from_task: Optional[str] = None,
                              workflow: Optional[Dict[str, Any]] = None,
                              version: Optional[Any] = None, reuse_items: bool = False,
                              require_reuse: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        Replay a finished workflow as a new run linked to it (the original is not
        changed). Tasks that need not run again reuse the original's results.

        Args:
            workflow_id: The run to replay
            from_task: Re-run this task (your task id) and everything downstream;
                default: everything, or - with `workflow` - what changed
            workflow: A corrected definition (default: the original one)
            version: Start from this version of the run's history - v0 (default)
                plus the tasks added up to it; "head": all added tasks
            reuse_items: map / loop items of forced tasks (a plain replay, below
                from_task) are reused when their recorded input is the same
                instead of run (default: they run)
            require_reuse: tasks, or instances of a map or loop body
                ("choice_model#1", "fetch[0]"), that must take the original's
                result - each is reused or refused before it can reach a handler,
                never run (docs/features/replay.md, "Required reuse"). The server
                is asked first whether it supports this; one that does not gets
                no replay request (required_reuse.Unsupported).

        Returns:
            {"workflow_id": <new run>, "rerun": [...] (scheduled), "check": [...] (may run,
             by recorded input), "reused": [...], "version": n, "changed": [...], ...}
        """
        body: Dict[str, Any] = {}
        if version is not None:
            body["version"] = version
        if reuse_items:
            body["reuse_items"] = True
        if from_task:
            body["from_task"] = from_task
        if workflow is not None:
            body["workflow"] = workflow
        names = None
        if require_reuse is None:
            with _check_replay(self, f"run {workflow_id}", workflow_id):
                return await self._request("POST", f"/workflows/{workflow_id}/replay", json_data=body)
        from ...core import required_reuse
        names = required_reuse.check_names(require_reuse)          # one copy; ValueError: nothing is sent
        await self._require_feature(required_reuse.FEATURE)
        body["require_reuse"] = names
        # its own endpoint: a server without it (an older one, also behind a newer one that
        # answered the feature probe) creates nothing - never the ordinary endpoint instead
        try:
            with _check_replay(self, f"run {workflow_id}", workflow_id):
                answer = await self._request("POST", f"/workflows/{workflow_id}/replay/protected", json_data=body)
        except aiohttp.ClientResponseError as e:
            if e.status in (404, 405) and "Workflow" not in (e.message or ""):
                raise required_reuse.Unsupported(
                    f"The server has no protected replay endpoint (an older version answered) - nothing was "
                    f"submitted") from e
            raise
        if answer.get("require_reuse") != names:
            from ...core import required_reuse
            raise required_reuse.Unsupported(
                f"The server answered the replay of {workflow_id} without confirming require_reuse - run "
                f"{answer.get('workflow_id')} may run as an ordinary replay; cancel it")
        return answer

    async def _require_feature(self, feature: str) -> None:
        """The server lists `feature` (GET /system/features) - else required_reuse.Unsupported,
        before anything else is sent."""
        from ...core import required_reuse
        try:
            features = (await self._request("GET", "/system/features")).get("features") or []
        except aiohttp.ClientResponseError as e:
            if e.status == 404:
                features = []
            else:
                raise
        if feature not in features:
            raise required_reuse.Unsupported(
                f"The server does not support {feature} (an older version, or one without it) - nothing was "
                f"submitted")

    async def get_required_reuse(self, workflow_id: str) -> Dict[str, Any]:
        """What became of each name a replay required to be reused: `tasks` {name: {outcome:
        reused | refused | skipped | blocked | cancelled | not reached | pending | ran, reason,
        reused_from, reused_via}}, `counts`, `satisfied` (all reused), `finished`."""
        return await self._request("GET", f"/workflows/{workflow_id}/required-reuse")

    async def diff_runs(self, a: str, b: str, scope: str = "outputs", ignore: Optional[List[str]] = None,
                        only_changed: bool = True, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Compare run `a` with run `b` task by task (docs/decisions/diff.md):
        `outcome` same / different / inconclusive for `scope` (result, checks,
        outputs, all), `roots`, `tasks` with their classification."""
        params = [("scope", scope), ("only", "changed" if only_changed else "all")]
        params += [("ignore", p) for p in ignore or []]
        # an expensive read: `timeout` seconds (default: the client's), not retried
        return await self._request("GET", f"/workflows/{a}/diff/{b}", params=params, **_slow_read(timeout))

    async def diff_task(self, a: str, b: str, key: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        """The values of one task (by name) in both runs and how they differ."""
        from urllib.parse import quote
        return await self._request("GET", f"/workflows/{a}/diff/{b}/tasks/{quote(key, safe='')}",
                                   **_slow_read(timeout))

    async def export_run(self, workflow_id: str, format: str = "prov-json", profile: str = "metadata",
                         key: Optional[bytes] = None, license: Optional[str] = None,
                         redaction: Optional[Dict[str, Any]] = None) -> bytes:
        """The run as W3C PROV (docs/features/export.md): format prov-json |
        prov-n | prov-jsonld | prov-o, or ro-crate (a Workflow Run RO-Crate, a
        zip); profile metadata (default) | full | redacted (with
        `redaction`: the rules - docs/features/export.md).
        `key`: your own key for pseudonyms and keyed digests (exports under one
        key are comparable) - sent in the body. Returns the document's bytes."""
        import base64
        body = {"format": format, "profile": profile}
        if license:
            body["license"] = license              # ro-crate: a URL or a text
        if key is not None:
            body["key"] = base64.b64encode(key).decode()
        if redaction is not None:
            body["redaction"] = redaction
        # A read (the run is only read): retried as one
        return await self._request_bytes("POST", f"/workflows/{workflow_id}/export", json_data=body,
                                         read_only=True)

    async def get_lineage(self, workflow_id: str) -> Dict[str, Any]:
        """Where a run comes from (replay_of chain) and its replays."""
        return await self._request("GET", f"/workflows/{workflow_id}/lineage")

    async def retry_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """
        Resume a failed workflow: run its failed tasks again, then the tasks
        that were blocked because of them. Completed tasks are not run again.

        Args:
            workflow_id: Workflow ID

        Returns:
            {"workflow_id", "status": "retrying", "retried_tasks": [...]}
        """
        with _check_run(self, workflow_id):
            return await self._request("POST", f"/workflows/{workflow_id}/retry")

    async def list_workflows(
        self,
        limit: int = 100,
        offset: int = 0,
        status: Optional[str] = None,
        full_data: bool = False
    ) -> List[Any]:
        """
        List workflows.

        Args:
            limit: Maximum number of workflows
            offset: Offset for pagination
            status: Optional status filter
            full_data: If True, return full workflow data; if False, return just IDs

        Returns:
            List of workflow IDs or workflow data objects
        """
        # Step 1: Get workflow IDs
        params = {"limit": limit, "offset": offset}
        if status:
            params["status"] = status

        response = await self._request(
            "GET",
            "/workflows/list",
            params=params
        )

        workflow_ids = response.get("workflow_ids", [])

        if not full_data or not workflow_ids:
            # Return just the IDs
            return workflow_ids

        # Step 2: Get full workflow data for those IDs
        workflows_response = await self._request(
            "POST",
            "/workflows/",
            json_data={"workflow_ids": workflow_ids},
            read_only=True                   # a lookup: a read, retried as one
        )

        return workflows_response.get("workflows", [])
