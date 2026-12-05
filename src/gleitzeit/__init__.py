"""
Gleitzeit - Distributed Workflow Orchestration

A worker-based, horizontally scalable workflow orchestration system.
"""

__version__ = "0.1.1"

from .workers.base import BaseWorker, WorkerConfig
from .core.sharding import ShardingStrategy, default_sharding

# Writing workflows in Python (see gleitzeit/builder.py)
from .builder import (task, workflow, shell, http, ollama, python, custom, loop,
                      item_index, iteration,
                      run_file, run_file_async, Run, DefinitionError, TaskFailed)
from .builder import map_ as map  # gz.map(fn, items) - like Python's map; import gleitzeit as gz

__all__ = [
    "task", "workflow", "shell", "http", "ollama", "python", "custom", "map", "loop",
    "item_index", "iteration",
    "run_file", "run_file_async", "Run", "DefinitionError", "TaskFailed",
    "BaseWorker",
    "WorkerConfig",
    "ShardingStrategy",
    "default_sharding",
]