"""Python-defined workflows against a running Gleitzeit (`gleitzeit serve`)."""

import asyncio
import json
import uuid

import pytest

import gleitzeit
from gleitzeit import shell, TaskFailed
from gleitzeit.client import GleitzeitClient
from conftest import API_URL

pytestmark = pytest.mark.api


@gleitzeit.task
def load():
    return {"rows": [1, 2, 3]}


@gleitzeit.task
def total(data, factor=1):
    return sum(data["rows"]) * factor


@gleitzeit.task
def as_json(value):
    return json.dumps({"value": value})


@gleitzeit.task
def explode():
    raise ValueError("boom")


@gleitzeit.workflow
def report(factor=2):
    t = total(load(), factor=factor)
    as_json(t)
    shell("echo", f"total: {t}", name="say")


def test_run_returns_results_by_task_id():
    run = report.run(factor=3, api_url=API_URL, timeout=60)
    assert run.ok, run.errors
    assert run["load"] == {"rows": [1, 2, 3]}
    assert run["total"] == 18
    assert run["as_json"] == '{"value": 18}'
    assert run["say"].stdout == "total: 18" and run["say"].exit_code == 0


async def test_run_async():
    run = await report.run_async(api_url=API_URL, timeout=60)
    assert run.ok and run["total"] == 12


def test_failed_task_raises_when_read():
    @gleitzeit.workflow
    def failing():
        explode()
    run = failing.run(api_url=API_URL, timeout=60)
    assert run.status == "failed" and "boom" in run.errors["explode"]
    with pytest.raises(TaskFailed, match="boom"):
        run["explode"]


def test_run_file(tmp_path):
    path = tmp_path / "wf.yaml"
    path.write_text(report.to_yaml(factor=5))
    run = gleitzeit.run_file(str(path), api_url=API_URL, timeout=60)
    assert run.ok and run["say"].stdout == "total: 30"


async def test_duplicate_workflow_id_is_rejected():
    wf_id = f"dup-{uuid.uuid4().hex[:8]}"
    definition = {"name": "dup", "tasks": [{"name": "a", "type": "python", "params": {"code": "result = 1"}}]}
    async with GleitzeitClient(API_URL) as c:
        await c.submit_workflow(definition, workflow_id=wf_id)
        with pytest.raises(Exception, match="409|already used"):
            await c.submit_workflow(definition, workflow_id=wf_id)
        await c.wait_for_workflow(wf_id, timeout=30)
        tasks = await c.get_workflow_tasks(wf_id)
    assert len(tasks) == 1


def test_run_with_skipped_branch_finishes():
    """completed_with_skips is a final status - waiting used to run into the timeout."""
    import time
    from gleitzeit import python, custom

    @gleitzeit.workflow
    def with_skip():
        data = python("result = {'v': 1}", name="data")
        check = custom("validation", name="check", method="validation/evaluate", depends_on=[data],
                       conditions=[{"expression": "v > 5", "name": "big"}], mode="all",
                       on_failure="skip", context={"v": "${data.v}"})
        python("result = 'never'", name="big_only", depends_on=[check])

    start = time.time()
    run = with_skip.run(api_url=API_URL, timeout=60)
    assert run.status == "completed_with_skips" and time.time() - start < 20
    assert run.tasks["big_only"]["status"] == "skipped"


# ---------------------------------------------------------------- map, loops, join rules

@gleitzeit.task
def words():
    return ["a", "bb", "ccc"]


@gleitzeit.task
def length(word, factor=1):
    return len(word) * factor


@gleitzeit.task
def broken():
    raise ValueError("down")


@gleitzeit.task
def both(a, b):
    return [a, b]


@gleitzeit.task
def check(text):
    return {"approved": len(text) >= 3}


@gleitzeit.task
def grow(text, notes):
    return text + "+"


def test_map_loop_and_a_tolerant_join_run():
    @gleitzeit.workflow
    def wf():
        sizes = gleitzeit.map(length, words(), factor=10)
        gleitzeit.map(lambda w: shell("echo", f"{w} #{gleitzeit.item_index}"), ["x", "y"], name="say")
        both(sizes, broken(), join="all_done", name="merged")

        def improve(previous):
            return grow(previous, check(previous))
        gleitzeit.loop(improve, start="a", until="check.approved == True", max_iterations=5)

    run = wf.run(api_url=API_URL, timeout=120)
    assert run.status == "completed_with_failures"           # broken failed, absorbed by all_done
    assert run["length"] == [10, 20, 30]
    assert [r.stdout for r in run["say"]] == ["x #0", "y #1"]
    assert run.results["merged"] == [[10, 20, 30], None]
    assert run["improve"] == "a+++"                           # approved at "a++", revised once more



@gleitzeit.task
def score(report):
    rounds = report["round"] + 1
    return {"round": rounds, "approved": rounds >= 2}


def test_run_result_and_until_on_the_result_fields():
    @gleitzeit.workflow
    def wf(start_round):
        return gleitzeit.loop(score, start={"round": start_round}, until="approved == True", max_iterations=5)

    run = wf.run(0, api_url=API_URL, timeout=120)
    assert run.status == "completed" and run.result == {"round": 2, "approved": True}


@gleitzeit.task
def notes_on(topic, question):
    if question == "bad":
        raise ValueError("no notes")
    return {"notes": f"{topic}/{question}"}


@gleitzeit.task
def write_up(notes, i):
    return notes["notes"].upper() + str(i)


@gleitzeit.task
def plus(text):
    return text + "+"


@gleitzeit.task
def joined(parts, previous):
    return previous + "".join(parts)


def test_map_bodies_and_nesting_run():
    @gleitzeit.workflow
    def wf(topic):
        def investigate(q):
            return write_up(notes_on(topic, q), gleitzeit.item_index)
        answers = gleitzeit.map(investigate, ["a", "bad", "b"], join="all_done")

        def polish(doc):
            return gleitzeit.loop(lambda prev: plus(prev), start=doc, until="len(plus) >= 3", max_iterations=3)
        polished = gleitzeit.map(polish, ["x", "yy"])

        def rnd(prev):
            return joined(gleitzeit.map(lambda t: plus(t), ["a", "b"]), prev)
        rounds = gleitzeit.loop(rnd, start="s", max_iterations=2)
        return gleitzeit.all(answers, polished, rounds, name="together")

    run = wf.run("spine", api_url=API_URL, timeout=120)
    assert run.status == "completed_with_failures"            # "bad" failed inside its item - tolerated
    answers, polished, rounds = run.result
    assert answers == ["SPINE/A0", None, "SPINE/B2"]
    assert polished == ["x++", "yy+"]
    assert rounds == "sa+b+a+b+"                               # a map in each of two iterations
    assert any(k.endswith("#2[1]") for k in run.tasks), sorted(run.tasks)


@gleitzeit.task
def subtasks():
    return [{"kind": "explain", "topic": "groups"}, {"kind": "compare", "topic": "streams"}]


@gleitzeit.task
def one(item):
    return item


@gleitzeit.task
def explain_it(s):
    return "explain " + s["topic"]


@gleitzeit.task
def compare_it(s):
    return "compare " + s["topic"]


def test_a_planner_with_routing_per_subtask_runs():
    """plan + map, with gz.when inside the map function: subtasks of different kinds."""
    @gleitzeit.workflow
    def wf():
        def work(item):
            return gleitzeit.when("kind == 'explain'", one(item), then=explain_it, otherwise=compare_it)
        return gleitzeit.map(work, subtasks(), join="all_done")

    run = wf.run(api_url=API_URL, timeout=120)
    assert run.status == "completed_with_skips" and run.result == ["explain groups", "compare streams"]


@gleitzeit.task
def facts(name):
    """A fact by name, e.g. "everest"."""
    return {"everest": 8849, "mont blanc": 4806}.get(str(name).lower(), "unknown")


@gleitzeit.task
def double(number):
    """Twice a number."""
    return 2 * float(number)


@gleitzeit.task
def scripted(state):
    """Stands in for a model: the next reply, by how many steps there are."""
    replies = ['not json at all',
               '{"tool": "search", "input": "x"}',
               'Sure: {"tool": "facts", "input": "everest"}',
               '{"tool": "double", "input": 8849}',
               '{"tool": "done", "input": "17698"}']
    return replies[len(state["steps"])]


def test_agent_loop_runs_tools_and_records_every_step():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.agent(scripted, tools=[facts, double], question="Everest, doubled?", max_rounds=8)

    run = wf.run(api_url=API_URL, timeout=120)
    state = run.result
    assert run.status == "completed_with_skips" and state["done"] is True and state["answer"] == "17698"
    assert [(s["tool"], s["result"]) for s in state["steps"]] == [
        ("invalid", 'the reply was not one JSON object {"tool": ..., "input": ...}'),
        ("invalid", "unknown tool 'search' - the tools are: facts, double"),
        ("facts", 8849), ("double", 17698.0), ("done", None)]
    assert state["tools"] == [{"name": "facts", "description": 'A fact by name, e.g. "everest".'},
                              {"name": "double", "description": "Twice a number."}]
    assert run.tasks["facts#3"]["status"] == "completed" and run.tasks["double#3"]["status"] == "skipped"


@gleitzeit.task
def broken_tool(x):
    """Always fails."""
    raise ValueError("nope")


@gleitzeit.task
def try_then_give_up(state):
    """Fake model: the failing tool first, then an answer."""
    return '{"tool": "broken_tool", "input": 1}' if not state["steps"] else '{"tool": "done", "input": "gave up"}'


def test_a_failing_tool_is_a_step_and_the_agent_goes_on():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.agent(try_then_give_up, tools=[broken_tool], question="?", max_rounds=3)

    run = wf.run(api_url=API_URL, timeout=120)
    assert [(s["tool"], s["result"]) for s in run.result["steps"]] == [("broken_tool", "the tool failed"),
                                                                       ("done", None)]
    assert run.status == "completed_with_failures"          # absorbed, not hidden


@gleitzeit.task
def tool_caller(state):
    """Fake tool-calling model: answers like Ollama's chat API (message.tool_calls)."""
    calls = [{"function": {"name": "facts", "arguments": {"name": "everest"}}},
             {"function": {"name": "double", "arguments": {"number": 8849}}}]
    step = len(state["steps"])
    return {"message": {"content": "", "tool_calls": [calls[step]]} if step < 2 else
            {"content": "Twice the height of Everest is 17698."}}


def test_agent_with_native_tool_calls():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.agent(tool_caller, tools=[facts, double], question="Everest, doubled?")

    state = wf.run(api_url=API_URL, timeout=120).result
    assert [(s["tool"], s["result"]) for s in state["steps"]] == [
        ("facts", 8849), ("double", 17698.0), ("done", None)]
    assert state["answer"] == "Twice the height of Everest is 17698."


def test_agent_limit():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.agent(scripted, tools=[facts, double], question="?", max_rounds=2)

    run = wf.run(api_url=API_URL, timeout=120)
    assert run.result["done"] is False and len(run.result["steps"]) == 2      # on_limit: complete


@gleitzeit.task
def nap(seconds):
    import time
    time.sleep(seconds)
    return seconds


@gleitzeit.task
def kind_of(kind):
    return {"category": kind}


@gleitzeit.task
def on_bug(t):
    return "bug"


@gleitzeit.task
def on_other(t):
    return "other"


def test_combinators_run():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.all(
            gleitzeit.first(nap, [0.2, 5, 5]),
            gleitzeit.quorum(2, nap, [0.1, 0.2, 5]),
            gleitzeit.all(words(), broken(), tolerate=True),
            gleitzeit.when("category == 'bug'", kind_of("bug"), then=on_bug, otherwise=on_other, name="r1"),
            gleitzeit.when("category == 'bug'", kind_of("idea", name="k2"), then=on_bug, otherwise=on_other, name="r2"),
            name="summary")

    run = wf.run(api_url=API_URL, timeout=120)
    first, quorum, tolerated, r1, r2 = run.result
    assert first == 0.2 and sorted(quorum) == [0.1, 0.2]
    assert tolerated == [["a", "bb", "ccc"], None] and (r1, r2) == ("bug", "other")
    assert run.status == "completed_with_failures"           # broken, tolerated by gz.all
    cancelled = [k for k, t in run.tasks.items() if t.get("status") == "cancelled"]
    assert len(cancelled) == 3                                 # the two slow racers, the slow third voter


@pytest.mark.asyncio
async def test_approval_waits_for_a_signal():
    @gleitzeit.workflow
    def wf():
        decision = gleitzeit.approval("ok-to-go", after=words())
        return both(words(name="w2"), decision)

    wf_id = await wf.submit_async(api_url=API_URL)
    async with GleitzeitClient(API_URL) as c:
        status = None
        for _ in range(240):                         # under the suite's load it can take a while
            # the task itself waiting - the run is "waiting" as soon as the task is
            # dispatched, a moment before it is registered for the signal
            tasks = {t["name"]: t["status"] for t in await c.get_workflow_tasks(wf_id)}
            if (status := tasks.get("ok-to-go") or next((v for k, v in tasks.items() if "approval" in k), None)) == "waiting":
                break
            await asyncio.sleep(0.25)
        assert status == "waiting", f"the approval never waited: {status} ({tasks})"
        sent = await c.send_signal(wf_id, "ok-to-go", {"approved": True})
        status = (await c.wait_for_workflow(wf_id, timeout=30)).status
        tasks = {t["name"]: t for t in await c.get_workflow_tasks(wf_id)}
        result = await c.get_task_result(tasks["both"]["task_id"], wf_id)
    assert sent["waiting_tasks"] == 1 and status == "completed"
    assert result == [["a", "bb", "ccc"], {"approved": True}]
