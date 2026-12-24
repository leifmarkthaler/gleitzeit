"""
Gleitzeit - Distributed Workflow Orchestration

A worker-based, horizontally scalable workflow orchestration system.
"""

__version__ = "0.6.0"

from .workers.base import BaseWorker, WorkerConfig
from .core.sharding import ShardingStrategy, default_sharding

# Writing workflows in Python (see gleitzeit/builder.py)
from .builder import (task, workflow, shell, http, ollama, embed, openai, repair_json, validate_json, python, custom, loop,
                      model_decision,
                      item, item_index, iteration,
                      run_file, run_file_async, Run, DefinitionError, TaskFailed)
from .builder import map_ as map  # gz.map(fn, items) - like Python's map; import gleitzeit as gz
from .builder import all_ as all  # gz.all(*results) - shadows the builtin only as gleitzeit.all
from .builder import first, quorum, approval, when, agent, tool_specs
from .builder import pubmed  # gz.pubmed.search / fulltext / summary / abstract
from .builder import kev  # gz.kev.decide / permute / models
from .builder import openalex, arxiv, crossref, academic  # scholarly sources, academic search across them

__all__ = [
    "task", "workflow", "shell", "http", "ollama", "embed", "openai", "repair_json", "validate_json", "python", "custom", "map", "loop",
    "model_decision",
    "first", "quorum", "all", "approval", "when", "agent", "tool_specs", "pubmed", "kev", "openalex", "arxiv", "crossref", "academic",
    "item", "item_index", "iteration",
    "run_file", "run_file_async", "Run", "DefinitionError", "TaskFailed",
    "BaseWorker",
    "WorkerConfig",
    "ShardingStrategy",
    "default_sharding",
]