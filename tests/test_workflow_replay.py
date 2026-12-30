"""Replayer V1 în Chromium real, cu site local și pipeline-ul real FFprobe/FFmpeg."""

import asyncio
import contextlib
import functools
import http.server
import shutil
import subprocess
import threading

import pytest

pytest.importorskip("playwright.async_api")
from playwright.async_api import async_playwright

from tvtester.browser import BrowserEngine
from tvtester.catalog.entries import FallbackSource
from tvtester.engine import fallback, workflow_replayer as wr
from tvtester.models import Kind

PAGES = {
    "order": """<button id=a onclick="hit('a');b.hidden=false">A</button>
<button id=b hidden onclick="hit('b')">B</button>""",
    "dup": """<button class=x onclick="hit('1')">Sursa</button>
<button class=x onclick="hit('2')">Sursa</button>""",
    # ordinea iframe-urilor diferă de cea înregistrată (index 0): întâi o reclamă
    "nested": """<iframe src="/blank" width=50 height=50></iframe>
<iframe id=outer src="/mid" width=400 height=300></iframe>""",
    "mid": '<iframe name=inner src="{other}/leaf" width=300 height=200></iframe>',
    "leaf": """<button id=play onclick="hit('leaf')">Play</button>""",
    "blank": "<p>reclamă</p>",
    "reload": """<iframe id=box src="/first" width=300 height=200></iframe>""",
    "first": """<button id=go onclick="hit('first');setTimeout(()=>location.href='/second?t=2',700)">
Go</button>""",
    "second": """<button id=go2 onclick="hit('second')">Go2</button>""",
    "twins": '<iframe src="/leaf"></iframe><iframe src="/leaf"></iframe>',
    "site": """<button id=open onclick="f.src='/player'">Deschide</button>
<iframe id=f width=400 height=300></iframe>""",
    "player": """<button id=play onclick="fetch('/live/index.m3u8')">Play</button>""",
    "dead": "<button id=play>Play</button>",
    "one": '<iframe src="/leaf"></iframe>',
}


class Site:
    def __init__(self, media):
        self.hits, self.requests = [], []
        site = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                name, _, query = self.path[1:].partition("?")
                site.requests.append(name)
                if name == "hit":
                    site.hits.append(query)
                    return self._send(b"", "text/plain")
                if name in PAGES:
                    other = f"http://localhost:{self.server.server_port}"
                    body = ("<meta charset=utf-8><script>function hit(x){fetch('/hit?'+x)}</script>"
                            + PAGES[name].replace("{other}", other))
                    return self._send(body.encode(), "text/html; charset=utf-8")
                if not self.headers.get("Referer", "").startswith(site.base):
                    return self.send_error(403)
                return super().do_GET()

            def _send(self, body, content_type):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Handler, directory=str(media)))
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("media")
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        (folder / "live").mkdir()
        subprocess.run(
            [shutil.which("ffmpeg"), "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "testsrc=s=160x120:r=25", "-f", "lavfi", "-i", "sine", "-t", "6",
             "-c:v", "mpeg2video", "-c:a", "mp2", "-f", "hls", "-hls_list_size", "0",
             str(folder / "live" / "index.m3u8")], check=True)
    return folder


@pytest.fixture
def site(media, monkeypatch):
    monkeypatch.setattr(wr, "ELEMENT_TIMEOUT_S", 6.0)
    monkeypatch.setattr(wr, "NAVIGATION_TIMEOUT_S", 6.0)
    monkeypatch.setattr(fallback, "FALLBACK_DETECT_S", 2.0)
    server = Site(media)
    yield server
    server.close()


def loc(kind, value="", **extra):
    return {"kind": kind, "value": value, "count": 1, "unique": True, **extra}


def click(seq, locators, chain=()):
    return {"seq": seq, "type": "click", "locators": locators,
            "frame": {"url": "http://x/", "chain": list(chain)}}


def step(url, *locators, name=""):
    return {"url": url, "name": name, "index": 0, "locators": list(locators)}


def flow(*actions):
    return {"schema_version": 1, "initial_url": "http://x/", "actions": list(actions)}


@contextlib.asynccontextmanager
async def chromium():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--site-per-process"])
        try:
            yield await browser.new_context()
        finally:
            await browser.close()


def replay(site, name, workflow):
    async def main():
        async with chromium() as context:
            page = await context.new_page()
            await page.goto(f"{site.base}/{name}")
            result = await wr.WorkflowReplayer(page, workflow).run()
            await page.wait_for_timeout(300)
            return result

    return asyncio.run(main())


def test_actions_run_in_seq_order_with_locator_fallback(site):
    workflow = flow(click(2, [loc("text", "B")]),
                    click(1, [loc("id", "nu-mai-există"), loc("css", "#a")]))
    assert replay(site, "order", workflow).ok
    assert site.hits == ["a", "b"]


def test_first_valid_locator_wins(site):
    assert replay(site, "order", flow(click(1, [loc("id", "a"), loc("css", "#nimic")]))).ok
    assert site.hits == ["a"]


def test_ambiguous_locator_is_refused_even_with_a_structural_path(site):
    workflow = flow(click(1, [loc("role", role="button", name="Sursa"),
                              loc("css", "button:nth-of-type(2)", structural=True)]))
    result = replay(site, "dup", workflow)
    assert result.status == wr.ACTION_FAILED and "ambiguu" in result.detail
    assert site.hits == []


def test_single_iframe(site):
    workflow = flow(click(1, [loc("id", "play")], [step(f"{site.base}/leaf", loc("css", "iframe"))]))
    assert replay(site, "one", workflow).ok
    assert site.hits == ["leaf"]


def test_nested_cross_origin_iframe_despite_changed_order(site):
    other = site.base.replace("127.0.0.1", "localhost")
    chain = [step(f"{site.base}/mid", loc("id", "outer")), step(f"{other}/leaf", name="inner")]
    assert replay(site, "nested", flow(click(1, [loc("id", "play")], chain))).ok
    assert site.hits == ["leaf"]


def test_indistinguishable_or_missing_frame_stops_without_clicking(site):
    for name, reason in (("twins", "frame ambiguu"), ("order", "frame negăsit")):
        result = replay(site, name, flow(
            click(1, [loc("id", "play")], [step(f"{site.base}/leaf", loc("css", "iframe"))])))
        assert not result.ok and reason in result.detail
    assert site.hits == []


def test_reloaded_iframe_and_frame_navigate_is_only_awaited(site):
    box = loc("id", "box")
    workflow = flow(
        click(1, [loc("id", "go")], [step(f"{site.base}/first", box)]),
        {"seq": 2, "type": "frame_navigate", "after_seq": 1,
         "frame": {"url": f"{site.base}/second?t=1",
                   "chain": [step(f"{site.base}/second?t=1", box)]}},
        click(3, [loc("id", "go2")], [step(f"{site.base}/second?t=1", box)]))
    result = replay(site, "reload", workflow)
    assert result.ok and result.detail == ""
    assert site.hits == ["first", "second"] and site.requests.count("second") == 1


def test_expected_page_navigation_that_never_happens_is_a_timeout(site):
    workflow = flow(click(1, [loc("id", "a")]),
                    {"seq": 2, "type": "navigate", "after_seq": 1,
                     "frame": {"url": f"{site.base}/altundeva", "chain": None}})
    assert replay(site, "order", workflow).status == wr.TIMEOUT
    assert "altundeva" not in site.requests


@pytest.mark.parametrize("broken", [
    {"schema_version": 2}, {"actions": []}, {"actions": [{"type": "scroll"}]}])
def test_invalid_or_unsupported_workflow_is_not_executed(site, broken):
    workflow = {**flow(click(1, [loc("id", "a")])), **broken}
    found, events, _ = fallback_run(site, [source(site, "order", workflow)])
    assert found is None and site.requests == []
    assert "workflow incompatibil" in events[-1]


# ---------- integrarea cu testarea surselor ----------

def source(site, name, workflow=None):
    url = f"{site.base}/{name}"
    if isinstance(workflow, dict):
        workflow = {**workflow, "initial_url": url}
    return FallbackSource(url=url, workflow=workflow,
                          workflow_version=None if workflow is None else 1)


def player_flow(site):
    return flow(click(1, [loc("id", "open")]),
                {"seq": 2, "type": "frame_navigate", "after_seq": 1,
                 "frame": {"url": f"{site.base}/player",
                           "chain": [step(f"{site.base}/player", loc("id", "f"))]}},
                click(3, [loc("id", "play")], [step(f"{site.base}/player", loc("id", "f"))]))


def make_engine(events, trackers):
    engine = BrowserEngine(None)
    engine._emit = lambda kind, message="", data=None: (
        events.append(str(message)) if kind == Kind.FALLBACK else None)
    original = engine._new_tracker
    engine._new_tracker = lambda label: trackers.append(original(label)) or trackers[-1]
    return engine


def fallback_run(site, sources):
    events, trackers = [], []

    async def main():
        engine = make_engine(events, trackers)
        async with chromium() as context:
            engine._context = context
            found = await engine._test_fallbacks("k", sources, 1)
            return found, len(context.pages)

    found, left = asyncio.run(main())
    assert left == 0 and all(t.service._closed and t._cdp is None for t in trackers)
    return found, events, trackers


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="necesită FFmpeg și FFprobe reale")


@needs_ffmpeg
def test_failed_source_does_not_affect_the_next_and_referer_is_real(site):
    broken = source(site, "dead", flow(click(1, [loc("id", "nu-există")])))
    good = source(site, "site", player_flow(site))
    found, events, _ = fallback_run(site, [broken, good])
    assert found == {"url": f"{site.base}/live/index.m3u8", "referer": f"{site.base}/player",
                     "source": good.url, "source_id": good.id}
    assert any("Fallback 1: FAILED" in e and "timeout" in e for e in events)


def test_successful_replay_without_media_is_not_good(site):
    found, events, _ = fallback_run(site, [source(site, "dead", flow(click(1, [loc("id", "play")])))])
    assert found is None and "workflow executat, fără stream valid" in events[-1]


def test_source_without_workflow_uses_the_old_path(site, monkeypatch):
    monkeypatch.setattr(wr.WorkflowReplayer, "run", lambda self: pytest.fail("replay fără workflow"))
    found, events, _ = fallback_run(site, [source(site, "dead")])
    assert found is None and any("WAITING FOR PLAYER" in e for e in events)


def test_cancel_closes_page_listeners_and_verification(site, monkeypatch):
    monkeypatch.setattr(wr, "ELEMENT_TIMEOUT_S", 60.0)
    trackers = []

    async def main():
        engine = make_engine([], trackers)
        async with chromium() as context:
            engine._context = context
            workflow = flow(click(1, [loc("id", "nu-există")]))
            task = asyncio.ensure_future(
                engine._test_fallbacks("k", [source(site, "dead", workflow)], 1))
            while not context.pages:
                await asyncio.sleep(0.1)
            await asyncio.sleep(1)
            page = context.pages[0]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled() and page.is_closed() and not context.pages
            assert trackers[0].service._closed and trackers[0]._cdp is None
            assert not [t for t in asyncio.all_tasks() if "WorkflowReplayer" in repr(t)]

    asyncio.run(main())


@needs_ffmpeg
def test_workflow_recorded_by_recorder_v1_replays_to_the_stream(site, monkeypatch, tmp_path):
    from test_recorder_integration import on_page, running_engine

    with running_engine(monkeypatch, tmp_path, f"{site.base}/blank") as engine:
        assert engine.start_recording(1, f"{site.base}/site").result(timeout=40)
        on_page(engine, lambda p: p.locator("#open").click())
        on_page(engine, lambda p: p.frame_locator("#f").locator("#play").click())
        workflow = engine.stop_recording(1).result(timeout=20)
        assert workflow
        recorded = source(site, "site", workflow)
        found = engine.test_fallbacks("k", [recorded], 7).result(timeout=90)
    assert found and found["url"] == f"{site.base}/live/index.m3u8"
    assert found["referer"] == f"{site.base}/player" and found["source_id"] == recorded.id
