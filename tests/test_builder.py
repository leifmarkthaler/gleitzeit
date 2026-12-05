"""Writing workflows in Python (gleitzeit/builder.py) - building only, no server."""

import json
import math
import os.path

import pytest
import yaml

import gleitzeit
from gleitzeit import DefinitionError, shell, http, python

SCALE = 10      # a module-level value a task must not use silently


@gleitzeit.task
def load():
    return {"rows": [1, 2, 3]}


@gleitzeit.task(timeout=60, retry=2)
def total(data, factor=1):
    return sum(data["rows"]) * factor


@gleitzeit.task
def rooted(x):
    return math.sqrt(x) + len(json.dumps([x]))


@gleitzeit.workflow
def report(topic="sums"):
    """Totals and a remark."""
    t = total(load(), factor=2)
    shell("echo", f"{topic}: {t}", name="say")


def run_code(code, args):
    """Execute a task's generated code the way the python handler does."""
    scope = {"inputs": {"__args__": args}}
    exec(code, scope)
    return scope["result"]


def test_graph_from_data_flow():
    d = report.to_dict()
    assert d["name"] == "report" and d["description"] == "Totals and a remark."
    tasks = {t["name"]: t for t in d["tasks"]}
    assert list(tasks) == ["load", "total", "say"]
    assert tasks["total"]["depends_on"] == ["load"]
    assert tasks["total"]["params"]["inputs"]["__args__"] == {"data": "${load}", "factor": 2}
    assert tasks["total"]["timeout"] == 60 and tasks["total"]["retry"] == {"max_attempts": 3}
    assert tasks["say"] == {"name": "say", "type": "shell", "depends_on": ["total"],
                            "params": {"command": "echo", "args": ["sums: ${total}"]}}


def test_workflow_arguments():
    assert report.to_dict(topic="x")["tasks"][2]["params"]["args"] == ["x: ${total}"]


def test_fields_and_explicit_order():
    @gleitzeit.workflow
    def wf():
        a = shell("date")
        b = shell("echo", a.stdout, name="echo_a")
        python("result = 1", depends_on=[b])
        shell("echo", a["exit_code"])
    tasks = wf.to_dict()["tasks"]
    assert [t["name"] for t in tasks] == ["date", "echo_a", "python", "echo"]
    assert tasks[1]["params"]["args"] == ["${date.stdout}"] and tasks[1]["depends_on"] == ["date"]
    assert tasks[2]["depends_on"] == ["echo_a"]
    assert tasks[3]["params"]["args"] == ["${date.exit_code}"]


def test_generated_code_runs_the_function():
    code = report.to_dict()["tasks"][1]["params"]["code"]
    assert "@gleitzeit" not in code and code.startswith("def total(data, factor=1):")
    assert run_code(code, {"data": {"rows": [1, 2, 3]}, "factor": 2}) == 12


def test_module_imports_are_sent():
    code = rooted.code
    assert code.splitlines()[:2] == ["import json", "import math"]
    assert run_code(code, {"x": 4}) == 2 + 3


def test_task_function_runs_locally():
    assert total.fn({"rows": [2, 3]}, factor=3) == 15


def test_yaml_is_a_workflow_file():
    assert yaml.safe_load(report.to_yaml()) == report.to_dict()


def test_results_are_not_values():
    @gleitzeit.workflow
    def wf():
        if total(load()) > 3:
            shell("echo", "big")
    with pytest.raises(DefinitionError, match="cannot be used as values"):
        wf.to_dict()


def test_task_using_a_script_variable_is_refused():
    with pytest.raises(DefinitionError, match="uses SCALE"):
        @gleitzeit.task
        def scaled(x):
            return x * SCALE


def test_task_calling_another_task_is_refused():
    with pytest.raises(DefinitionError, match="another task"):
        @gleitzeit.task
        def twice():
            return load() * 2


def test_attribute_names_are_not_mistaken_for_globals():
    @gleitzeit.task
    def keys(d):
        import os
        return sorted(d.load) + [os.path.sep]      # `.load` is an attribute, not the task
    assert "import" not in keys.code.split("def")[0]


def test_closures_are_refused():
    factor = 3
    with pytest.raises(DefinitionError, match="enclosing function"):
        @gleitzeit.task
        def mul(x):
            return x * factor


def test_duplicate_and_unknown_ids():
    @gleitzeit.workflow
    def dup():
        shell("echo", name="a")
        shell("echo", name="a")
    with pytest.raises(DefinitionError, match="used twice"):
        dup.to_dict()

    @gleitzeit.workflow
    def unknown():
        shell("echo", name="a", depends_on=["ghost"])
    with pytest.raises(DefinitionError, match="unknown task"):
        unknown.to_dict()


def test_dollar_braces_of_no_task_are_text():
    @gleitzeit.workflow
    def wf():
        a = shell("date")
        python('print(f"${amount}")', name="price")             # an f-string, not a reference
        shell("sh", "-c", "echo ${HOME} $${a}", f"{a}", name="mixed")
    tasks = {t["name"]: t for t in wf.to_dict()["tasks"]}
    assert "depends_on" not in tasks["price"]
    assert tasks["mixed"]["depends_on"] == ["date"]           # only the real reference


def test_values_must_be_json():
    @gleitzeit.workflow
    def wf():
        total(object())
    with pytest.raises(DefinitionError, match="only JSON"):
        wf.to_dict()


def test_tasks_only_inside_workflows():
    with pytest.raises(DefinitionError, match="inside a @gleitzeit.workflow"):
        load()
    with pytest.raises(DefinitionError, match="run"):
        report()


def test_http_method_and_retry():
    @gleitzeit.workflow
    def wf():
        http("https://example.com", "POST", json={"a": 1}, retry=0)
    t = wf.to_dict()["tasks"][0]
    assert (t["type"], t["method"], t["retry"]) == ("http", "http/post", {"max_attempts": 1})
    assert t["params"] == {"url": "https://example.com", "json": {"a": 1}}


# ---------------------------------------------------------------- map, loops, join rules

@gleitzeit.task
def word_list():
    return ["a", "bb"]


@gleitzeit.task
def size(word, factor=1):
    return len(word) * factor


@gleitzeit.task
def pair(a, b):
    return [a, b]


@gleitzeit.task
def judge(text):
    return {"ok": len(text) > 2}


@gleitzeit.task
def rewrite(text, notes):
    return text + "+"


def test_gz_map_over_a_task_function_and_a_one_task_function():
    @gleitzeit.workflow
    def wf():
        words = word_list()
        gleitzeit.map(size, words, factor=2, max_items=10, join="all_done")
        gleitzeit.map(lambda w: shell("echo", f"{w} {gleitzeit.item_index}"), ["x", "y"], name="say")

    tasks = {t["name"]: t for t in wf.to_dict()["tasks"]}
    assert tasks["size"]["map"] == "${word_list}" and tasks["size"]["max_items"] == 10
    assert tasks["size"]["join"] == "all_done" and tasks["size"]["depends_on"] == ["word_list"]
    assert tasks["size"]["params"]["inputs"]["__args__"] == {"word": "${item}", "factor": 2}
    assert tasks["say"]["map"] == ["x", "y"] and tasks["say"]["params"]["args"] == ["${item} ${item_index}"]
    assert "max_items" not in tasks["say"] and "depends_on" not in tasks["say"]     # default; item is no task


def test_gz_map_over_several_tasks_is_a_map_with_a_body():
    @gleitzeit.workflow
    def wf():
        prefix = python("result = 'p'", name="prefix")

        def two(word):
            return size(size(word, factor=prefix), factor=gleitzeit.item_index)
        return gleitzeit.map(two, ["x"])
    tasks = wf.to_dict()["tasks"]
    m = tasks[-1]
    assert m["name"] == "two" and m["map"] == ["x"] and "params" not in m and "depends_on" not in m
    first, second = m["tasks"]
    assert (first["name"], second["name"]) == ("size", "size_2")
    assert "depends_on" not in m and first["depends_on"] == ["prefix"]       # the workflow's task: kept
    assert second["depends_on"] == ["size"]                                    # ${item_index}: no task


def test_gz_map_and_gz_loop_nest():
    @gleitzeit.workflow
    def wf():
        def polish(doc):
            return gleitzeit.loop(lambda prev: size(prev), start=doc, until="size > 3", max_iterations=3)
        per_doc = gleitzeit.map(polish, ["a"])

        def rnd(prev):
            return gleitzeit.map(lambda x: size(x), [prev, prev])
        rounds = gleitzeit.loop(rnd, start="s", max_iterations=2)
        return size(per_doc, factor=rounds)
    tasks = {t["name"]: t for t in wf.to_dict()["tasks"]}
    inner = tasks["polish"]["tasks"][0]
    assert inner["name"] == "loop" and inner["loop"]["start"] == "${item}"
    assert "depends_on" not in inner                                           # ${item}: no task
    assert tasks["rnd"]["loop"]["tasks"][0]["map"] == ["${previous}", "${previous}"]
    names = [t["name"] for t in tasks.values()]
    assert "size" not in names and len(set(names)) == len(names)               # body names stay taken


def test_placeholders_are_exported():
    assert str(gleitzeit.item.title) == "${item.title}"
    assert (str(gleitzeit.item_index), str(gleitzeit.iteration)) == ("${item_index}", "${iteration}")


def test_gz_map_body_errors():
    def build(fn):
        @gleitzeit.workflow
        def wf():
            return gleitzeit.map(fn, ["x"])
        return wf.to_dict

    def two_ends(word):
        size(word)
        return size(word)
    with pytest.raises(DefinitionError, match="every other task must lead to it"):
        build(two_ends)()
    with pytest.raises(DefinitionError, match="its last task"):
        build(lambda w: size(w).field)()

    @gleitzeit.workflow
    def inside():
        gleitzeit.map(lambda w: size(size(w, name="inner")), ["x"], name="m")
        return size("y", factor="${inner}")
    with pytest.raises(DefinitionError, match="inside a map or loop body"):
        inside.to_dict()


def test_the_returned_result_and_a_task_as_loop_body():
    @gleitzeit.workflow
    def wf():
        return gleitzeit.loop(judge, start="ab", until="ok == True", max_iterations=3)

    definition, returned = wf._build()
    loop_task = definition["tasks"][0]
    assert loop_task["name"] == "judge_loop" and [b["name"] for b in loop_task["loop"]["tasks"]] == ["judge"]
    assert loop_task["loop"]["until"] == "ok == True" and returned._task == "judge_loop"

    @gleitzeit.workflow
    def bad():
        word_list()
        return 3
    with pytest.raises(DefinitionError, match="return a task's result"):
        bad.to_dict()


def test_a_tolerant_join_passes_results_through_inputs():
    @gleitzeit.workflow
    def wf():
        pair(size("abc"), size("de", name="other"), join="any_succeeded")

    t = {t["name"]: t for t in wf.to_dict()["tasks"]}["pair"]
    assert t["join"] == "any_succeeded" and t["depends_on"] == ["size", "other"]
    assert t["params"]["inputs"]["__args__"] == {"a": {"$result": "size", "path": []},
                                                  "b": {"$result": "other", "path": []}}
    namespace = {"inputs": {"__args__": t["params"]["inputs"]["__args__"], "size": 3}}   # other did not complete
    exec(t["params"]["code"], namespace)
    assert namespace["result"] == [3, None]


def test_a_loop_records_its_body_once():
    @gleitzeit.workflow
    def wf():
        def improve(previous):
            return rewrite(previous, judge(previous))
        gleitzeit.loop(improve, start=word_list(), until="judge.ok == True", max_iterations=3)

    loop_task = {t["name"]: t for t in wf.to_dict()["tasks"]}["improve"]
    assert loop_task["depends_on"] == ["word_list"]
    spec = loop_task["loop"]
    assert spec["start"] == "${word_list}" and spec["until"] == "judge.ok == True" and spec["max_iterations"] == 3
    assert [b["name"] for b in spec["tasks"]] == ["judge", "rewrite"]
    assert spec["tasks"][1]["depends_on"] == ["judge"]


def test_a_loop_body_must_return_its_last_task():
    @gleitzeit.workflow
    def wf():
        def body(previous):
            first = judge(previous)
            rewrite(previous, first)
            return first
        gleitzeit.loop(body, max_iterations=2)
    with pytest.raises(DefinitionError, match="last"):
        wf.to_dict()


# ---------------------------------------------------------------- combinators

def test_combinators_build_on_map_and_join_rules():
    @gleitzeit.workflow
    def wf():
        gleitzeit.first(size, ["a", "bb"])
        gleitzeit.first(size("x", name="sx"), size("y", name="sy"), name="race")
        gleitzeit.quorum(2, size, ["a", "b", "c"])
        gleitzeit.all(size("p", name="sp"), size("q", name="sq"), tolerate=True, name="both")
        gleitzeit.approval("go", after=word_list())
        gleitzeit.when("ok == True", judge("abc"), then=lambda v: size("z", name="yes_branch"), name="route")

    t = {t["name"]: t for t in wf.to_dict()["tasks"]}
    assert t["first_size_candidates"]["join"] == "first_succeeded" and t["first_size_candidates"]["cancel_remaining"]
    assert t["first_size"]["depends_on"] == ["first_size_candidates"]
    assert t["race"]["join"] == "first_succeeded" and t["race"]["depends_on"] == ["sx", "sy"]
    assert t["quorum_size_candidates"]["join"] == {"min_succeeded": 2}
    assert t["both"]["join"] == "all_done" and t["both"]["depends_on"] == ["sp", "sq"]
    assert t["approval_go"]["params"] == {"signal_name": "go", "timeout": 86400}
    assert t["approval_go"]["depends_on"] == ["word_list"] and "timeout" not in t["approval_go"]
    assert t["route_yes"]["params"]["context"] == "${judge}"
    assert "route_yes" in t["yes_branch"]["depends_on"] and t["route"]["join"] == "any_succeeded"


def test_quorum_needs_enough_results():
    @gleitzeit.workflow
    def wf():
        gleitzeit.quorum(3, size("a"), size("b", name="sb"))
    with pytest.raises(DefinitionError, match="only 2 results"):
        wf.to_dict()


def test_gz_agent_builds_a_loop_with_a_routed_body():
    @gleitzeit.task
    def look(name):
        """Look something up."""
        return name

    @gleitzeit.workflow
    def wf():
        return gleitzeit.agent(lambda state: python("result = '{}'", name="ask", s=state), tools=[look],
                               question="q", max_rounds=3)
    task = wf.to_dict()["tasks"][0]
    body = [t["name"] for t in task["loop"]["tasks"]]
    assert task["name"] == "agent" and body == ["ask", "action", "use_look", "look", "observe"]
    assert task["loop"]["start"]["tools"] == [{"name": "look", "description": "Look something up."}]
    assert task["loop"]["until"] == "done == True" and task["loop"]["max_iterations"] == 3


def test_gz_agent_refuses_reserved_tool_names():
    @gleitzeit.task
    def done(x):
        """Not allowed: 'done' is the answer."""
        return x

    @gleitzeit.workflow
    def bad():
        gleitzeit.agent(lambda s: python("result = 1", s=s), tools=[done])
    with pytest.raises(DefinitionError, match="unique and not 'done'"):
        bad.to_dict()


def test_combinators_over_a_lambda_get_valid_names():
    """`first_<lambda>` was the task name - the whole workflow was refused."""
    @gleitzeit.workflow
    def wf():
        gleitzeit.first(lambda x: python("result = 1", v=x), [1, 2])
        gleitzeit.quorum(2, lambda x: python("result = 1", v=x), [1, 2, 3])
    names = [t["name"] for t in wf.to_dict()["tasks"]]
    assert names == ["first_candidates", "first", "quorum_candidates", "quorum"], names


def test_tool_specs_come_from_the_task_functions():
    @gleitzeit.task
    def lookup(name):
        """A fact by name, e.g. "everest"."""
        return name

    @gleitzeit.task
    def double(number: float):
        """Twice a number."""
        return 2 * number

    assert gleitzeit.tool_specs([lookup, double]) == [
        {"type": "function", "function": {"name": "lookup", "description": 'A fact by name, e.g. "everest".',
         "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
        {"type": "function", "function": {"name": "double", "description": "Twice a number.",
         "parameters": {"type": "object", "properties": {"number": {"type": "number"}},
                        "required": ["number"]}}}]


def test_ollama_with_tools_is_a_chat_task():
    import asyncio
    from gleitzeit.api.routes.workflows import _check_workflow

    @gleitzeit.task
    def lookup(name):
        """A fact by name."""
        return name

    @gleitzeit.workflow
    def wf():
        gleitzeit.ollama("Which fact?", "qwen3.5:4b", tools=[lookup], system="Be brief.", think=False)
    task = wf.to_dict()["tasks"][0]
    assert task["method"] == "ollama/chat"
    assert task["params"]["messages"] == [{"role": "system", "content": "Be brief."},
                                          {"role": "user", "content": "Which fact?"}]
    assert task["params"]["tools"][0]["function"]["name"] == "lookup" and task["params"]["think"] is False
    assert asyncio.run(_check_workflow(wf.to_dict()))[1] == []


@pytest.mark.parametrize("reply,action", [
    ({"message": {"content": "", "tool_calls": [{"function": {"name": "calc", "arguments": {"expression": "1+1"}}}]}},
     {"tool": "calc", "input": "1+1"}),
    ({"message": {"tool_calls": [{"function": {"name": "calc", "arguments": '{"expression": "2"}'}}]}},
     {"tool": "calc", "input": "2"}),                                  # arguments as a JSON string
    ({"message": {"content": "It is 4."}}, {"tool": "done", "input": "It is 4."}),   # a chat answer
    ({"message": {"content": '{"tool": "calc", "input": "3"}'}}, {"tool": "calc", "input": "3"}),
    ({"response": 'ok {"tool": "calc", "input": "4"}'}, {"tool": "calc", "input": "4"}),
    ({"stdout": '{"tool": "done", "input": "5"}'}, {"tool": "done", "input": "5"}),
])
def test_the_agent_reads_every_kind_of_model_reply(reply, action):
    from gleitzeit.builder import _PARSE_ACTION
    scope = {"inputs": {"reply": reply}, "TOOLS": ["calc"]}
    exec(_PARSE_ACTION, scope)
    assert scope["result"] == action
