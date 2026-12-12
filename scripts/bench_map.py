"""Map scaling benchmark: the orchestration cost of a map with N near-empty items.

Needs `gleitzeit serve` on this machine (it reads the DependencyWorker's CPU time
with ps and Redis' command statistics):

    python scripts/bench_map.py 100 500 1000

Prints per N: total time, expansion, items, collection lag (last item done ->
map done), DependencyWorker CPU and Redis commands (total and per item).
Reference (a laptop, 1 DependencyWorker, 2 execution workers): 1000 items in
9 s, 7.6 ms DependencyWorker CPU and ~80 Redis commands per item. In 0.1.1 it
was 68 s, 63 ms and 1108 - quadratic (every completion read every task's
status, and parsed the run's graph several times).
"""
import asyncio, subprocess, sys, time
from datetime import datetime
import redis.asyncio as aioredis
from gleitzeit.client import GleitzeitClient
from gleitzeit.core import commits, run_graph
from gleitzeit.core.sharding import default_sharding as sh

def cpu_seconds(pattern):
    out = subprocess.run(["ps", "-eo", "time,command"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if pattern in line and "grep" not in line:
            t = line.split()[0]                      # [dd-]hh:mm:ss or mm:ss.xx
            parts = [float(p) for p in t.replace("-", ":").split(":")]
            s = 0.0
            for p in parts:
                s = s * 60 + p
            return s
    return None

async def redis_calls(r):
    info = await r.info("commandstats")
    return sum(v["calls"] for v in info.values())

def ts(v):
    return datetime.fromisoformat(v.decode() if isinstance(v, bytes) else v).timestamp() if v else None

async def bench(n):
    import os
    r = aioredis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379"))   # the server's Redis
    calls0, dw0 = await redis_calls(r), cpu_seconds("dependency-0")
    async with GleitzeitClient() as c:
        t0 = time.time()
        wf = (await c.submit_workflow({"name": f"bench-map-{n}", "tasks": [
            {"name": "src", "type": "python", "params": {"code": f"result = list(range({n}))"}},
            {"name": "m", "type": "shell", "depends_on": ["src"], "map": "${src}", "max_items": 1000,
             "params": {"command": "true", "args": ["${item}"]}},
            {"name": "after", "type": "python", "depends_on": ["m"], "params": {"code": "result = len(inputs['m'])"}},
        ]})).workflow_id
        st = await c.wait_for_workflow(wf, timeout=1800, poll_interval=0.5)
        t_end = time.time()
    g = await run_graph.load(r, wf)
    hist = await commits.history(r, wf)
    async def done_at(tid):
        return ts(await r.hget(sh.get_task_key(tid, wf), "completed_at"))
    src_done = await done_at(g.id_of("src"))
    inst = g.instances(g.id_of("m"))
    inst_done = [await done_at(t) for t in inst]
    m_done = await done_at(g.id_of("m"))
    expanded = ts(hist[1]["time"]) if len(hist) > 1 else None
    calls1, dw1 = await redis_calls(r), cpu_seconds("dependency-0")
    await r.aclose()
    return {"n": n, "status": st.status, "total_s": round(t_end - t0, 1),
            "expand_s": round(expanded - src_done, 2) if expanded and src_done else None,
            "items_s": round(max(inst_done) - expanded, 1) if inst_done and expanded else None,
            "collect_lag_s": round(m_done - max(inst_done), 2) if m_done and inst_done else None,
            "dw_cpu_s": round(dw1 - dw0, 1) if dw0 is not None and dw1 is not None else None,
            "redis_calls": calls1 - calls0}

async def main():
    for n in [int(x) for x in sys.argv[1:]]:
        res = await bench(n)
        res["dw_cpu_ms_per_item"] = round(res["dw_cpu_s"] * 1000 / n, 1) if res["dw_cpu_s"] is not None else None
        res["redis_calls_per_item"] = round(res["redis_calls"] / n)
        print(res, flush=True)

asyncio.run(main())
