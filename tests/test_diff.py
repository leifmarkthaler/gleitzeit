"""Comparing two runs (core/diff.py, docs/decisions/diff.md) - the design's
acceptance tests on constructed manifests (no server). The live/archive
parity and real replays: tests/test_diff_e2e.py."""

import json

from gleitzeit.core import diff as D
from gleitzeit.core.archive import ManifestRedis


def task(key, deps=(), protocol="python/v1", params=None, **extra):
    return {"key": key, "deps": list(deps), "protocol": protocol, "params": params or {"code": key}, **extra}


def manifest(wf, tasks, results, status="completed", states=None, checks=None, result=None):
    """tasks: [task(...)]; results: {key: value} (a key not there: no result);
    states: {key: {extra state fields}} (status, error, files, input_files, ...)."""
    ids = {t["key"]: f"{wf}-{t['key']}" for t in tasks}
    definition = {"name": "t", "tasks": [
        {"id": ids[t["key"]], "key": t["key"], "protocol": t["protocol"], "method": t["protocol"].replace("/v1", "/run"),
         "params": t["params"], "dependencies": [ids[d] for d in t["deps"]],
         **{k: v for k, v in t.items() if k not in ("key", "deps", "protocol", "params")}} for t in tasks]}
    if result is not None:
        definition["result"] = result
    entries = []
    for t in tasks:
        st = {"status": "completed"}
        if t["key"] in results:
            st["result"] = results[t["key"]]
        st.update((states or {}).get(t["key"], {}))
        entries.append({"task_id": ids[t["key"]], "key": t["key"], "state": st})
    state = {"status": status}
    if checks is not None:
        state["checks"] = json.dumps(checks)
    return {"workflow_id": wf, "status": status, "state": state, "definition": definition, "tasks": entries,
            "graph": {}}


async def compare(ma, mb, scope="outputs", ignore=None, only_changed=True, consistent=(True, True)):
    ta, tb = await D._tasks(ma), await D._tasks(mb)
    ra = await D._run_level(ma, ManifestRedis(ma), None)
    rb = await D._run_level(mb, ManifestRedis(mb), None)
    return D.diff_manifests(ma, mb, ta, tb, ra, rb, D._identity(ma, "archive", consistent[0]),
                            D._identity(mb, "archive", consistent[1]), scope, ignore, only_changed)


def by_key(result):
    return {e["key"]: e for e in result["tasks"]}


CHAIN = [task("load"), task("extract", ["load"]), task("summarize", ["extract"], "ollama/v1", {"prompt": "p"}),
         task("report", ["summarize"])]
SAME = {"load": {"rows": 3}, "extract": "facts", "summarize": "text", "report": "R"}


async def test_identical_runs_are_the_same():
    r = await compare(manifest("A", CHAIN, SAME), manifest("B", CHAIN, SAME))
    assert (r["outcome"], r["exit_code"], r["comparison_complete"]) == ("same", 0, True)
    assert r["tasks"] == [] and r["roots"] == [] and r["summary"]["counts"] == {"same": 4}
    assert (await compare(manifest("A", CHAIN, SAME), manifest("B", CHAIN, SAME), scope="all"))["outcome"] == "same"


async def test_a_replay_that_reused_everything_is_the_same_and_says_so():
    reused = {k: {"reused_from": f"A/{k}"} for k in SAME}
    r = await compare(manifest("A", CHAIN, SAME), manifest("B", CHAIN, SAME, states=reused), only_changed=False)
    assert r["outcome"] == "same" and r["summary"]["reused"] == 4
    assert by_key(r)["load"]["reused_from"] == {"b": "A/load"}


async def test_a_changed_prompt_with_the_same_output():
    """The refactoring case: the definition changed, the output did not."""
    changed = [*CHAIN[:2], task("summarize", ["extract"], "ollama/v1", {"prompt": "q"}), CHAIN[3]]
    r = await compare(manifest("A", CHAIN, SAME), manifest("B", changed, SAME))
    s = by_key(r)["summarize"]
    assert s["classification"] == "local_modification" and s["definition_changes"] == ["params.prompt"]
    assert s["changes"]["definition"] and not s["changes"]["output"] and s["root"]
    assert r["outcome"] == "same"                                       # outputs scope: no output changed
    assert (await compare(manifest("A", CHAIN, SAME), manifest("B", changed, SAME), scope="all"))["outcome"] == \
        "different"


async def test_same_recorded_input_different_output_is_unexplained_and_a_root():
    r = await compare(manifest("A", CHAIN, SAME), manifest("B", CHAIN, {**SAME, "summarize": "other", "report": "S"}))
    t = by_key(r)
    assert t["summarize"]["classification"] == "unexplained" and t["summarize"]["root"]
    assert t["report"]["classification"] == "propagated" and t["report"]["changed_upstream"] == ["summarize"]
    assert not t["report"]["root"] and r["roots"] == ["summarize"] and r["exit_code"] == 1


async def test_independent_changes_at_an_ancestor_and_a_descendant():
    changed = [task("load"), task("extract", ["load"], params={"code": "new"}),
               task("summarize", ["extract"], "ollama/v1", {"prompt": "q"}), task("report", ["summarize"])]
    r = await compare(manifest("A", CHAIN, SAME),
                      manifest("B", changed, {**SAME, "extract": "other", "summarize": "t2", "report": "R2"}))
    t = by_key(r)
    assert t["extract"]["classification"] == t["summarize"]["classification"] == "local_modification"
    assert t["extract"]["root"] and not t["summarize"]["root"]           # a local change below another one
    assert t["summarize"]["changed_upstream"] == ["extract"] and r["roots"] == ["extract"]


async def test_files_read_and_written_and_status_only():
    read_a = {"summarize": {"input_files": json.dumps([{"task": "load", "name": "a.pdf", "sha256": "sha256:1"}])}}
    read_b = {"summarize": {"input_files": json.dumps([{"task": "load", "name": "a.pdf", "sha256": "sha256:2"}])}}
    t = by_key(await compare(manifest("A", CHAIN, SAME, states=read_a), manifest("B", CHAIN, SAME, states=read_b)))
    assert t["summarize"]["classification"] == "external_input_change" and t["summarize"]["root"]

    wrote_a = {"report": {"files": json.dumps([{"name": "r.md", "sha256": "sha256:1"}])}}
    wrote_b = {"report": {"files": json.dumps([{"name": "r.md", "sha256": "sha256:9"}])}}
    r = await compare(manifest("A", CHAIN, SAME, states=wrote_a), manifest("B", CHAIN, SAME, states=wrote_b))
    assert by_key(r)["report"]["classification"] == "files_only" and r["outcome"] == "different"

    no_result = {k: v for k, v in SAME.items() if k != "report"}
    r = await compare(manifest("A", CHAIN, no_result, states={"report": {"status": "skipped"}}),
                      manifest("B", CHAIN, no_result, states={"report": {"status": "blocked"}}))
    assert by_key(r)["report"]["classification"] == "status_only" and r["exit_code"] == 1


async def test_map_items_added_removed_and_nested_keys():
    items = lambda n: [task(f"fetch[{i}]") for i in range(n)] + [task("outer[1].inner[0]"), task("critique#2")]
    res = lambda n, **x: {**{f"fetch[{i}]": i for i in range(n)}, "outer[1].inner[0]": "x", "critique#2": "c", **x}
    r = await compare(manifest("A", items(3), res(3)), manifest("B", items(4), res(4, **{"critique#2": "d"})))
    t = by_key(r)
    assert t["fetch[3]"]["classification"] == "only_in_b" and t["critique#2"]["classification"] == "unexplained"
    assert "outer[1].inner[0]" not in t and r["summary"]["counts"]["same"] == 4


async def test_null_is_not_missing():
    a = manifest("A", CHAIN, {**SAME, "report": None})
    b = manifest("B", CHAIN, {k: v for k, v in SAME.items() if k != "report"}, states={"report": {"status": "failed"}})
    t = by_key(await compare(a, b))
    assert t["report"]["changes"]["output"] and t["report"]["classification"] == "unexplained"


async def test_a_pending_run_is_inconclusive():
    b = manifest("B", CHAIN, {k: v for k, v in SAME.items() if k != "report"}, status="running",
                 states={"report": {"status": "running"}})
    r = await compare(manifest("A", CHAIN, SAME), b)
    assert by_key(r)["report"]["classification"] == "incomplete"
    assert (r["outcome"], r["exit_code"], r["comparison_complete"]) == ("inconclusive", 2, False)
    assert r["summary"]["unknown_in_scope"] == ["report"]
    inconsistent = await compare(manifest("A", CHAIN, SAME), manifest("B", CHAIN, SAME), consistent=(True, False))
    assert inconsistent["outcome"] == "inconclusive" and not inconsistent["comparison_complete"]


async def test_a_blob_is_compared_by_its_digest():
    ref = lambda d: {"$blob": d, "size": 10 ** 9, "run": "A"}
    r = await compare(manifest("A", CHAIN, {**SAME, "load": ref("sha256:aa")}),
                      manifest("B", CHAIN, {**SAME, "load": ref("sha256:aa")}))
    assert r["outcome"] == "same"
    r = await compare(manifest("A", CHAIN, {**SAME, "load": ref("sha256:aa")}),
                      manifest("B", CHAIN, {**SAME, "load": ref("sha256:bb")}))
    assert r["roots"] == ["load"]


def test_canonical_hashing():
    assert D.digest({"x": 1, "y": [1.5, "ä"]}) == D.digest({"y": [1.5, "ä"], "x": 1})
    assert D.digest(None) != D.digest("null") and D.digest(0.1 + 0.2) == D.digest(0.30000000000000004)
    blob = "sha256:" + "ab" * 32
    assert D.digest({"$blob": blob, "size": 3, "run": "A"}) == blob   # not read


async def test_the_same_manifests_give_the_same_bytes():
    b = manifest("B", CHAIN, {**SAME, "summarize": "other", "report": "S"})
    first = await compare(manifest("A", CHAIN, SAME), b, only_changed=False)
    second = await compare(manifest("A", CHAIN, SAME), b, only_changed=False)
    assert D.canonical(first) == D.canonical(second)


async def test_symmetry():
    changed = [*CHAIN, task("extra", ["report"])]
    a = manifest("A", CHAIN, SAME)
    b = manifest("B", changed, {**SAME, "summarize": "other", "report": "S", "extra": 1})
    ab, ba = await compare(a, b), await compare(b, a)
    swap = {"only_in_a": "only_in_b", "only_in_b": "only_in_a"}
    assert {swap.get(c, c): n for c, n in ab["summary"]["counts"].items()} == ba["summary"]["counts"]
    assert ab["roots"] == ba["roots"] and ab["outcome"] == ba["outcome"]
    assert {e["key"]: swap.get(e["classification"], e["classification"]) for e in ab["tasks"]} == \
        {e["key"]: e["classification"] for e in ba["tasks"]}


async def test_ignore_takes_brackets_literally_and_keeps_what_it_ignored():
    items = [task("fetch[0]"), task("fetch[1]"), task("fetch1"), task("f")]
    a = manifest("A", items, {"fetch[0]": 0, "fetch[1]": 1, "fetch1": 1, "f": 0})
    b = manifest("B", items, {"fetch[0]": 9, "fetch[1]": 9, "fetch1": 9, "f": 0})
    r = await compare(a, b, ignore=["fetch[*]"])
    assert r["summary"]["ignored"] == ["fetch[0]", "fetch[1]"] and r["summary"]["differing_in_scope"] == ["fetch1"]
    assert r["outcome"] == "different" and len(r["tasks"]) == 3              # ignored ones still listed
    assert (await compare(a, b, ignore=["fetch[*]", "fetch?"]))["outcome"] == "same"
    assert D.ignore_matcher(["fetch[1]"])("fetch[1]") and not D.ignore_matcher(["fetch[1]"])("fetch1")


async def test_scopes_result_and_checks():
    a = manifest("A", CHAIN, SAME, result="${report}", checks={"problem": 0, "warning": 0, "info": 0})
    b = manifest("B", CHAIN, {**SAME, "extract": "other"}, result="${report}",
                 checks={"problem": 1, "warning": 0, "info": 2})
    noted = manifest("N", CHAIN, SAME, result="${report}", checks={"problem": 0, "warning": 0, "info": 2})
    assert (await compare(a, noted, scope="checks"))["outcome"] == "same"    # info notes do not count
    assert (await compare(a, b, scope="result"))["outcome"] == "same"     # extract differs, the result does not
    assert (await compare(a, b, scope="outputs"))["outcome"] == "different"
    r = await compare(a, b, scope="checks")
    assert r["outcome"] == "different" and r["summary"]["run_differs"] == ["checks"]
    c = manifest("C", CHAIN, {**SAME, "report": "other"}, result="${report}")
    assert (await compare(a, c, scope="result"))["summary"]["run_differs"] == ["result"]


def test_value_diffs():
    paths = D.json_paths({"a": 1, "items": [{"t": "x"}], "gone": 1}, {"a": 1, "items": [{"t": "y"}, 2], "new": 1})
    assert [(p["path"], p["change"]) for p in paths] == [
        ("$.gone", "removed"), ("$.items[0].t", "changed"), ("$.items[1]", "added"), ("$.new", "added")]
    d = D.text_diff("one\ntwo\n", "one\nthree\n")
    assert "-two" in d["diff"] and "+three" in d["diff"] and not d["truncated"]
    long = D.text_diff("x\n" * 50_000, "y\n" * 50_000)
    assert long["truncated"] and len(long["diff"]) == D.VALUE_LIMIT


async def test_snapshot_reads_a_changing_run_again(monkeypatch):
    """Consistency: the marker before and after reading must be equal."""
    import itertools
    from gleitzeit.core import archive as A

    class R:
        async def exists(self, key):
            return True
    m = manifest("A", CHAIN, SAME)
    async def build(redis, wf, events=True):
        return m
    monkeypatch.setattr(A, "build_manifest", build)
    ticks = itertools.count()
    async def changing(redis, wf):
        return next(ticks)                                  # different every time
    monkeypatch.setattr(D, "_marker", changing)
    _, identity = await D.snapshot(R(), "A")
    assert identity["consistent"] is False
    values = iter([1, 2, 2, 2])                              # changes once, then stable
    async def settles(redis, wf):
        return next(values)
    monkeypatch.setattr(D, "_marker", settles)
    _, identity = await D.snapshot(R(), "A")
    assert identity["consistent"] is True


async def test_items_of_a_map_reused_whole_are_not_differences():
    """A replay that reuses a map whole does not create its items: they are
    not_expanded there, not removed - found with a real replay."""
    tasks = [task("find"), task("square", ["find"]), task("square[0]", template="square"),
             task("square[1]", template="square"), task("total", ["square"])]
    res = {"find": [1, 2], "square": [1, 4], "square[0]": 1, "square[1]": 4, "total": 5}
    a = manifest("A", tasks, res)
    b = manifest("B", [t for t in tasks if "[" not in t["key"]], {**res, "total": 6},
                 states={"square": {"reused_from": "A/square"}})
    for m, wf in ((a, "A"), (b, "B")):                     # template: the collector's id
        for t in m["definition"]["tasks"]:
            if t.get("template"):
                t["template"] = f"{wf}-{t['template']}"
    for r in (await compare(a, b), await compare(b, a)):
        assert r["summary"]["counts"]["not_expanded"] == 2 and r["roots"] == ["total"]
        assert "square[0]" not in by_key(r)
    c = manifest("C", [t for t in tasks if "[" not in t["key"]], {**res, "square": [1, 5]},
                 states={"square": {"reused_from": "A/square"}})       # a different output: no excuse
    assert (await compare(a, c))["summary"]["counts"].get("only_in_a") == 2


async def test_a_changed_field_the_task_does_not_read_leaves_its_input_the_same():
    """The shared fingerprint (core/fingerprint.py): the parameters as the
    handler receives them - an HTTP task reading ${load.url} does not see
    load.rows change; a Python task gets the whole result in inputs."""
    tasks = [task("load"), task("get", ["load"], "http/v1", {"url": "${load.url}"}),
             task("count", ["load"])]
    a = manifest("A", tasks, {"load": {"url": "u", "rows": 1}, "get": "page", "count": 1})
    b = manifest("B", tasks, {"load": {"url": "u", "rows": 2}, "get": "page", "count": 2})
    t = by_key(await compare(a, b, only_changed=False))
    assert t["get"]["changes"]["input"] is False and t["get"]["classification"] == "same"
    assert t["get"]["changed_upstream"] == ["load"]                       # observed, not its input
    assert t["count"]["changes"]["input"] and t["count"]["classification"] == "propagated"
    c = manifest("C", tasks, {"load": {"url": "u", "rows": 2}, "get": "other page", "count": 2})
    assert by_key(await compare(a, c))["get"]["classification"] == "unexplained"


async def test_checks_not_kept_yet_are_computed_not_different():
    """A finished run's checks summary is written just after it finishes - a
    diff in between computed "checks differ" from the missing summary (seen in
    the end-to-end test under load)."""
    a = manifest("A", CHAIN, SAME, checks={"problem": 0, "warning": 0, "info": 0})
    b = manifest("B", CHAIN, SAME)                                  # no summary kept
    r = await compare(a, b, scope="checks")
    assert r["run"]["checks"]["b"] == {"problem": 0, "warning": 0} and r["outcome"] == "same"
