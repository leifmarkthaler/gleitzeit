"""
JSON tools (type: json): working with JSON data deterministically, each a
recorded step. Methods: json/repair (below) and json/validate - data checked
against a JSON Schema, the second stage of checking a model's answer
(whether it has the fields and values it should):

    - name: checked
      type: json
      method: json/validate
      params:
        data: "${verdict.json}"
        schema: {type: object, required: [approved], properties: {approved: {type: boolean}}}
        on_invalid: fail          # (default) or keep: {valid: false, errors: [...]}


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

import hashlib
import json
import logging
from typing import Any, Dict

from .base import BaseHandler
from .registry import HandlerRegistry
from ..core import json_answer, model_request, decision_reader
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
                'json/validate': {
                    'description': 'Data checked against a JSON Schema',
                    'required': ['data', 'schema'],
                    'optional': ['on_invalid'],
                },
                # the three steps of gz.model_decision around its model task (0.5.10)
                'json/model_request': {
                    'description': "A decision's request: selector, options and schema checked, the "
                                   "provider's constraint prepared - before inference",
                    'required': ['model', 'schema'],
                    'optional': ['options', 'constraints'],
                },
                'json/read': {
                    'description': "A decision's answer read whole: strict-v1 and compat-v0, one primary",
                    'required': ['reader'],
                    'optional': ['text', 'completion'],
                },
                'json/decision': {
                    'description': 'A structured decision: accepted proposal or rejection, with its evidence',
                    'required': ['request', 'answer', 'read', 'validation', 'reader'],
                    'optional': ['prompt'],
                },
            },
        }

    async def execute(self, task: Task) -> TaskResult:
        if task.method == 'json/validate':
            return self._validate(task)
        if task.method == 'json/model_request':
            return self._model_request(task)
        if task.method == 'json/read':
            return self._read(task)
        if task.method == 'json/decision':
            return self._decision(task)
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

    def _validate(self, task: Task) -> TaskResult:
        """{valid, json, errors}: valid - completed; not valid - the task fails
        (on_invalid: fail, the default; not retried - the data stays the same)
        or completes with valid: false (on_invalid: keep) for the workflow to
        decide (`when: ${checked.valid}`)."""
        data, schema = task.params.get('data'), task.params.get('schema')
        on_invalid = task.params.get('on_invalid') or 'fail'
        wrong = json_answer.validate_problems({'schema': schema, 'on_invalid': on_invalid})
        if wrong:                         # a schema given by reference, resolved only now
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error="[INVALID_PARAMS] " + "; ".join(wrong))
        errors = json_answer.validate(data, schema)
        if errors and on_invalid == 'fail':
            shown = "; ".join(errors[:5]) + (f"; and {len(errors) - 5} more" if len(errors) > 5 else "")
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"{NOT_RETRIED} not valid: {shown}",
                                      metadata={'errors': errors})
        return self.create_result(task=task, status=TaskStatus.COMPLETED,
                                  result={'valid': not errors, 'json': data, 'errors': errors})

    # ------------------------------------------------------------------ gz.model_decision (0.5.10)

    def _model_request(self, task: Task) -> TaskResult:
        """The request: refused here - before inference - if it cannot be sent faithfully."""
        p = task.params
        try:
            request = model_request.prepare(p.get('model'), p.get('schema'), p.get('options'),
                                            p.get('constraints') or 'require')
        except model_request.RequestError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED,
                                      error=f"{NOT_RETRIED} decision request refused: {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=request)

    def _read(self, task: Task) -> TaskResult:
        p = task.params
        try:
            reading = decision_reader.read_both(p.get('text'), p.get('reader'), p.get('completion'))
        except ValueError as e:
            return self.create_result(task=task, status=TaskStatus.FAILED, error=f"{NOT_RETRIED} {e}")
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=reading)

    def _decision(self, task: Task) -> TaskResult:
        """The decision: accepted (with the proposal) or rejected (with the stage and the reason) -
        never a proposal made up from a rejected answer - and the evidence to check it offline."""
        p = task.params
        request, answer, reading, validation = (p.get(k) or {} for k in ('request', 'answer', 'read', 'validation'))
        primary = p.get('reader')
        text = answer.get('response')
        completion = answer.get('completion')
        reached = bool(reading.get('accepted'))
        valid = bool(validation.get('valid')) if reached else None
        if not reached:
            primary_reading = (reading.get('readings') or {}).get(primary) or {}
            status = 'rejected'
            rejection = {'stage': 'completion' if primary_reading.get('syntax_ok') else 'syntax',
                         'reason': reading.get('reason')}
        elif not valid:
            status = 'rejected'
            rejection = {'stage': 'schema', 'reason': '; '.join(validation.get('errors') or []) or 'not valid'}
        else:
            status, rejection = 'accepted', None
        result = {
            'decision_id': f"{task.workflow_id}/{task.id}",
            'status': status,
            'proposal': reading.get('value') if status == 'accepted' else None,
            'rejection': rejection,
            'reader': primary,
            'readings': reading.get('readings'),
            'readers_agree': reading.get('agree'),
            'validation': {'reached': reached, 'valid': valid,
                           'errors': (validation.get('errors') or []) if reached else []},
            'model': {**(request.get('target') or {}),
                      'reported_model': (completion or {}).get('reported_model'),
                      'response_id': (completion or {}).get('response_id')},
            'completion': completion,
            'request': {'options': request.get('options'), 'constraints': request.get('constraints'),
                        'schema': request.get('schema'), 'wire_schema': request.get('wire_schema'),
                        'translations': request.get('translations')},
            'hashes': {'prompt_sha256': _sha256(p.get('prompt')), 'answer_sha256': _sha256(text),
                       'schema_sha256': _sha256(request.get('schema')),
                       'wire_schema_sha256': _sha256(request.get('wire_schema'))},
            'answer_chars': len(text) if isinstance(text, str) else None,
        }
        return self.create_result(task=task, status=TaskStatus.COMPLETED, result=result)


def _sha256(value: Any):
    """SHA-256 of the exact UTF-8 bytes of a text; of the canonical JSON of anything else; None for None."""
    if value is None:
        return None
    data = value if isinstance(value, str) else model_request.canonical(value)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()
