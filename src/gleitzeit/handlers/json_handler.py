"""
JSON tools (type: json): working with JSON data deterministically, each a
recorded step. Methods: json/repair (below); planned: json/validate (a JSON
Schema check - the second stage of checking a model's answer, for YAML).

json/repair - almost-valid JSON, repaired as a step of its own:

    - name: critique_json
      type: json
      method: json/repair
      params:
        text: "${critique.response}"

A model sometimes answers in almost-JSON: a trailing comma, single quotes, a
comment, `True` instead of `true`, a line break or a quote inside a text. A
repair changes data, so it is a task of its own: the run shows the text it
got, the JSON it made and what it changed - never done silently while
extracting (`extract: json`, core/json_answer.py).

Deterministic and syntactic only - what was written in the wrong notation,
never what was not written: a truncated answer, prose, a word outside quotes
or several JSON values fail the task (not retried - the text stays the same).

Result: {"json": ..., "repaired": true, "changes": ["trailing comma removed (line 3)", ...]}
(`repaired: false`, no changes, if the text was valid JSON already.)
"""

import logging
from typing import Any, Dict

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import json_answer
from ..core.models import Task, TaskResult, TaskStatus

logger = logging.getLogger(__name__)

NOT_RETRIED = "[TASK_RESULT_INVALID]"


@HandlerRegistry.register
class JsonHandler(BaseHandler):
    """JSON tools: json/repair - almost-valid JSON in a text, repaired
    (deterministic, syntactic only), with what was changed."""

    @classmethod
    def get_capabilities(cls) -> Dict[str, Any]:
        return {
            'protocol': 'json/v1',
            'task_types': ['json'],
            'methods': {
                'json/repair': {
                    'description': 'The JSON in a text, its notation repaired; what was changed',
                    'required': ['text'],
                    'optional': [],
                },
            },
        }

    async def execute(self, task: Task) -> TaskResult:
        if task.method != 'json/repair':
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"[METHOD_NOT_SUPPORTED] Unknown method: {task.method}")
        text = task.params.get('text')
        if isinstance(text, (dict, list)):
            # a reference to data that is JSON already (a result, not a text)
            return self.create_result(task=task, status=TaskStatus.COMPLETED,
                                      result={'json': text, 'repaired': False, 'changes': []})
        try:
            value, changes = json_answer.repair(text)
        except json_answer.RepairError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"{NOT_RETRIED} cannot repair: {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED,
                                  result={'json': value, 'repaired': bool(changes), 'changes': changes})
