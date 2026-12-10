"""The web UI in a real (headless) browser - the pages changed in 0.5.3: the
logs (log streams) and System -> Storage -> Redis health. Opt-in: it needs
Playwright and its Chromium, which are not test dependencies:

    GLEITZEIT_UI_TESTS=1 uv run --no-sync --with playwright==1.65.3 \\
        python -m pytest tests/test_ui_browser.py -n0

(`playwright install chromium` once, if the browser is not there yet.)
Against the running server's UI (GLEITZEIT_UI_URL, default
http://localhost:8004); logs in with the API token.
"""

import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("GLEITZEIT_UI_TESTS") != "1",
                                reason="a browser test - set GLEITZEIT_UI_TESTS=1 (needs Playwright)")

UI_URL = os.environ.get("GLEITZEIT_UI_URL", "http://localhost:8004")


@pytest.fixture(scope="module")
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    from gleitzeit.core.api_token import find_token
    token, _ = find_token()
    assert token, "no API token - is `gleitzeit serve` running here?"
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 1000})
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.on("console", lambda m: m.type == "error" and pg.errors.append(m.text))
        pg.goto(f"{UI_URL}/login")
        pg.fill("input[name=token]", token)
        pg.click("button[type=submit]")
        pg.wait_for_load_state("load")
        yield pg
        browser.close()


def open_tab(pg, tab):
    pg.goto(f"{UI_URL}/system#{tab}")
    pg.wait_for_load_state("load")
    pg.locator(f'button[data-tab="{tab}"]').click()
    pg.wait_for_timeout(3000)              # its data arrives; list pages poll (no networkidle)


def test_the_logs_tab_lists_lines_from_the_log_streams(page):
    open_tab(page, "logs")
    logs = page.frame_locator("#sy-logs iframe")                     # the logs page, embedded
    logs.locator("table tbody tr").first.wait_for(timeout=20000)     # the lines arrive after the tab
    text = logs.locator("body").inner_text()
    assert "Component" in text and "Message" in text
    assert logs.locator("table tbody tr").count() > 0, "no log lines shown"
    logs.locator("button:has-text('Debug')").first.click()           # a level filter works
    page.wait_for_timeout(1500)
    assert "Failed" not in logs.locator("body").inner_text()
    assert page.errors == [], page.errors


def test_storage_shows_redis_health(page):
    page.errors.clear()
    open_tab(page, "storage")
    panel = page.locator("#sy-storage")
    text = panel.inner_text()
    assert "Redis health" in text and "Conditions" in text and "Queues" in text
    assert "not available" not in text
    page.locator("details.sy-queues summary").click()
    assert panel.locator("table.sy-table tbody tr").count() > 0     # the work streams' groups
    assert "task:ready" in panel.inner_text()
    assert page.errors == [], page.errors


def test_compare_shows_a_replay_against_its_original(page):
    """Compare tab: a replay is compared with its original at once - the
    root divergence, its reason, and one task's values when its row opens."""
    import asyncio
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from test_diff_e2e import runs
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:                  # Playwright's sync API has a loop running here
        r = pool.submit(asyncio.run, runs()).result()
    page.errors.clear()
    page.goto(f"{UI_URL}/workflows/{r['other_output']}#compare")
    page.wait_for_load_state("load")
    panel = page.locator("#rd-compare")
    panel.locator("text=Root divergences").wait_for(timeout=20000)
    text = panel.inner_text()
    assert "different" in text and "definition changed" in text and "params.code" in text
    assert "upstream changed: total" in text and "map reused whole" in text
    panel.locator('tr.cmp-row[data-key="total"]').click()
    panel.locator("tr.cmp-detail table").wait_for(timeout=10000)
    assert "14" in panel.locator("tr.cmp-detail").inner_text() and "28" in panel.locator("tr.cmp-detail").inner_text()
    page.locator("#cmp-a").fill(r["a"])
    page.locator("#cmp-b").fill(r["plain"])
    page.locator("#cmp-form button").click()
    panel.locator("text=No task differs").wait_for(timeout=20000)
    assert "same" in panel.inner_text()
    assert page.errors == [], page.errors


def test_replay_from_a_version_in_the_history_tab(page):
    import asyncio
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from test_replay_version_e2e import grown
    with ThreadPoolExecutor(1) as pool:
        wf = pool.submit(asyncio.run, grown()).result()
    page.errors.clear()
    page.goto(f"{UI_URL}/workflows/{wf}#history")
    page.wait_for_load_state("load")
    buttons = page.locator("#rd-history .rd-replay-from")
    buttons.first.wait_for(timeout=20000)
    assert buttons.count() == 3                                  # v0 and the two additions
    buttons.nth(1).click()                                       # v1
    page.wait_for_url("**/workflows/workflow-*", timeout=20000)
    page.locator("#rd-meta >> text=from version 1").wait_for(timeout=20000)
    assert wf not in page.url
    assert page.errors == [], page.errors


def test_the_report_tab_offers_the_exports(page):
    import asyncio
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from test_export_e2e import _run
    from gleitzeit.client import GleitzeitClient
    from conftest import API_URL

    async def make():
        async with GleitzeitClient(API_URL) as c:
            return await _run(c)
    with ThreadPoolExecutor(1) as pool:
        wf = pool.submit(asyncio.run, make()).result()
    page.errors.clear()
    page.goto(f"{UI_URL}/workflows/{wf}#report")
    page.wait_for_load_state("load")
    links = page.locator("#rd-report .rd-export a[download]")
    links.first.wait_for(timeout=20000)
    hrefs = [links.nth(i).get_attribute("href") for i in range(links.count())]
    assert len(hrefs) == 3 and any("ro-crate" in h for h in hrefs)
    crate = page.request.get(UI_URL + next(h for h in hrefs if h.endswith("format=ro-crate")))
    assert crate.ok and crate.body()[:2] == b"PK"                     # a zip
    assert "attachment" in crate.headers.get("content-disposition", "")
    assert page.errors == [], page.errors


HOSTILE_FILES = r'''
import os
out = os.environ["GLEITZEIT_OUTPUT_DIR"]
open(os.path.join(out, "<img src=x onerror=window.__gz_xss=1>.txt"), "w").write("a file name made of HTML")
open(os.path.join(out, "page.html"), "w").write(
    "<h1>page</h1><script>document.title = 'script ran'; fetch('/api/workflows/list')</script>")
result = 1
'''


def test_run_files_never_run_as_the_ui(page):
    """Audit 0.5.6 S1/S2: a file of a run - its name or its content - is
    content from outside. Its name is shown as text, not HTML; an HTML file
    opened in its own tab is sandboxed: its script does not run."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from gleitzeit.client import GleitzeitClient
    from conftest import API_URL

    async def make():
        async with GleitzeitClient(API_URL) as c:
            wf = (await c.submit_workflow({"name": "hostile-files", "tasks": [
                {"name": "write", "type": "python", "params": {"code": HOSTILE_FILES}}]})).workflow_id
            await c.wait_for_workflow(wf, timeout=60)
            return wf, (await c._request("GET", f"/workflows/{wf}/files"))["files"]
    with ThreadPoolExecutor(1) as pool:
        wf, files = pool.submit(asyncio.run, make()).result()
    by_name = {f["name"]: f for f in files}
    assert set(by_name) == {"<img src=x onerror=window.__gz_xss=1>.txt", "page.html"}

    page.errors.clear()
    page.goto(f"{UI_URL}/files")
    page.wait_for_load_state("load")
    page.locator("#rl-show-test").check()                          # the suite's runs are hidden by default
    row = page.locator("tr.rl-row", has_text="onerror=window.__gz_xss").first
    row.wait_for(timeout=20000)
    row.locator("button.rl-toggle").click()                         # the text preview, with the name in its header
    page.locator(".rd-file-text").first.wait_for(timeout=20000)
    page.wait_for_timeout(1000)
    assert page.evaluate("window.__gz_xss") is None, "a file name ran as HTML"
    assert "onerror=window.__gz_xss" in page.locator(".gz-tools-label").first.inner_text()   # shown as text

    html = by_name["page.html"]
    page.goto(f"{UI_URL}/files/{html['sha256']}?name=page.html")    # as "Open in a new tab" does
    page.wait_for_load_state("load")
    page.wait_for_timeout(500)
    assert page.locator("h1").inner_text() == "page"                # still readable
    assert page.title() != "script ran", "a run's HTML file ran its script on the UI's origin"
