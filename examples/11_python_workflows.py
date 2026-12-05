#!/usr/bin/env python3
"""
Python Workflows
================
Workflows written as Python functions: @gleitzeit.task functions run as tasks
on the workers, @gleitzeit.workflow functions say which tasks run with which
inputs. Passing one task's result to another makes it a dependency.

Prerequisites: Gleitzeit running (`gleitzeit serve`).
Docs: docs/PYTHON_API.md
"""

import json

import gleitzeit
from gleitzeit import shell


# -------------------------------------------------------------- tasks
# Plain functions. They run on a worker: they get their arguments, builtins and
# modules imported at the top of this file (json) - nothing else from it.

@gleitzeit.task
def numbers(count):
    return list(range(1, count + 1))


@gleitzeit.task
def square(values):
    return [v * v for v in values]


@gleitzeit.task
def cube(values):
    return [v ** 3 for v in values]


@gleitzeit.task
def summary(squares, cubes):
    return {"squares": sum(squares), "cubes": sum(cubes)}


@gleitzeit.task
def as_text(data):
    return json.dumps(data, sort_keys=True)


@gleitzeit.task
def word_count(text):
    return len(text.split())


@gleitzeit.task
def checked(value):
    if value < 0:
        raise ValueError(f"negative value: {value}")
    return value


# -------------------------------------------------------------- workflows

@gleitzeit.workflow
def math_pipeline(count=5):
    """Sequential and parallel: numbers -> (square, cube in parallel) -> summary."""
    values = numbers(count)
    summary(square(values), cube(values))


@gleitzeit.workflow
def word_counts(texts):
    """Built dynamically: one task per text (the loop runs while building)."""
    for i, text in enumerate(texts):
        word_count(text, name=f"count_{i}")


@gleitzeit.workflow
def with_programs():
    """Python tasks and command-line programs together."""
    data = summary(square(numbers(3)), cube(numbers(3)))
    shell("echo", f"squares={data.squares} cubes={data.cubes}", name="say")   # fields: data.squares
    shell("wc", "-c", stdin=as_text(data), name="size")                       # a result as stdin


@gleitzeit.workflow
def failing():
    """A task that fails: the run says which and why."""
    checked(-1)


def main():
    print("1. math_pipeline")
    run = math_pipeline.run(count=5)
    print(f"   {run.status}: {run['summary']}")

    print("2. word_counts (dynamic)")
    run = word_counts.run(["one two", "three four five", "six"])
    print(f"   {run.status}: {[run[f'count_{i}'] for i in range(3)]}")

    print("3. with_programs")
    run = with_programs.run()
    print(f"   {run.status}: {run['say'].stdout!r}, {run['size'].stdout.strip()} bytes")

    print("4. failing")
    run = failing.run()
    print(f"   {run.status}: {run.errors}")

    print("5. the same workflow as YAML (for `gleitzeit submit`)")
    print("   " + math_pipeline.to_yaml(count=2).replace("\n", "\n   ")[:400] + "...")

    print("6. a task function as plain Python (e.g. in tests)")
    print(f"   square.fn([1, 2, 3]) = {square.fn([1, 2, 3])}")


if __name__ == "__main__":
    main()
