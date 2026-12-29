"""Recorder pe engine-ul real și Chromium real, cu iframe cross-origin izolat pe proces."""

import asyncio
import contextlib
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pw_sync = pytest.importorskip("playwright.sync_api")

try:
    with pw_sync.sync_playwright() as _p:
        CHROMIUM = _p.chromium.executable_path
    import os
    if not os.path.exists(CHROMIUM):
        raise FileNotFoundError(CHROMIUM)
except Exception:  # noqa: BLE001
    pytest.skip("niciun Chromium disponibil", allow_module_level=True)

from tvtester.catalog.workflow import validate_workflow
from tvtester.models import Kind

SECRET = "parola-mea-secreta"
TOKEN = "abcdef0123456789abcdef0123456789"

# {other} = alt host => iframe cross-origin
PAGES = {
    "/": """
<button id="start" data-testid="start-btn" class="big active"><span>Pornește</span></button>
<button class="dup">Sursa</button><button class="dup">Sursa</button>
<div id="overlay" onpointerdown="this.remove()" style="height:30px">Închide reclama</div>
<form><label for="u">Utilizator</label><input id="u" value="ion@exemplu.ro">
<input id="p" type="password" value="{secret}"><button type="button">Intră</button></form>
<button id="tok">{token}</button>
<div id="host"></div>
<script>host.attachShadow({{mode:'open'}}).innerHTML='<button>În umbră</button>';
document.body.addEventListener('pointerdown', e => e.stopPropagation());</script>
<iframe id="outer" src="{other}/outer" width="400" height="200"></iframe>
<a href="/next?token={token}">Mai departe</a>""",
    "/outer": '<p>cadru</p><iframe name="inner" src="/inner" width="300" height="100"></iframe>',
    "/inner": '<button aria-label="Play">▶</button>',
    "/next": "<button>Final</button>",
    "/lazy": """<button onclick="setTimeout(() => add('/inner'), 700)">Sursa</button>
<script>function add(src) {{ const f = document.createElement('iframe'); f.src = '{other}' + src;
document.body.appendChild(f); }}</script>""",
    "/channel": "<p>player</p><script>fetch('/live.m3u8')</script>",
    "/live.m3u8": "#EXTM3U",
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        port = self.server.server_port
        other = f"http://localhost:{port}"
        body = PAGES.get(self.path.split("?")[0], "").format(
            other=other, secret=SECRET, token=TOKEN).encode()
        self.send_response(200)
        kind = "application/vnd.apple.mpegurl" if ".m3u8" in self.path else "text/html; charset=utf-8"
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@contextlib.contextmanager
def running_engine(monkeypatch, tmp_path, start_url, launch_error=None):
    """Engine pornit pe `start_url`; oprit și așteptat și când inițializarea eșuează."""
    from tvtester import browser as browser_mod
    from tvtester.engine import core

    real = core.async_playwright

    class _Wrapped:
        async def start(self):
            pw = await real().start()
            original = pw.chromium.launch_persistent_context

            async def launch(**kw):
                if launch_error:
                    raise RuntimeError(launch_error)
                kw.update(executable_path=CHROMIUM, headless=True)
                kw.pop("channel", None)
                kw["args"] = list(kw.get("args", [])) + ["--no-sandbox", "--site-per-process"]
                return await original(**kw)

            pw.chromium.launch_persistent_context = launch
            return pw

    monkeypatch.setattr(core, "async_playwright", _Wrapped)
    monkeypatch.setattr(core, "PROFILE_DIR", tmp_path / "profile")
    events = queue.Queue()
    eng = browser_mod.BrowserEngine(events)
    eng.events = events
    try:
        eng.start(start_url)
        wait_startup(eng)
        yield eng
    finally:
        stop_and_join(eng)


def stop_and_join(engine):
    engine.stop()
    if engine._thread:
        engine._thread.join(20)
    assert not engine.is_alive(), "thread-ul BrowserEngine nu s-a oprit"


@pytest.fixture
def engine(site, monkeypatch, tmp_path):
    with running_engine(monkeypatch, tmp_path, site + "/next") as eng:
        yield eng


def wait_event(engine, match, seconds=40, fatal=()):
    end = time.time() + seconds
    seen = []
    while time.time() < end:
        try:
            event = engine.events.get(timeout=0.2)
        except queue.Empty:
            continue
        if match(event):
            return event
        seen.append(f"{event.kind}: {event.message}")
        if event.kind in fatal:
            break
    raise AssertionError("evenimentul așteptat nu a venit; primite:\n" + "\n".join(seen[-20:]))


def wait_startup(engine):
    return wait_event(engine, lambda e: e.kind == Kind.STATUS and "Pagina a fost deschisă" in e.message,
                      fatal=(Kind.ERROR, Kind.STOPPED))


def recorder_state(engine, state):
    return wait_event(engine, lambda e: e.kind == Kind.RECORDER and e.data["state"] == state).data


def on_page(engine, action):
    """Rulează `action(page)` în thread-ul engine-ului."""
    async def run():
        result = await action(engine._page)
        await engine._page.wait_for_timeout(250)
        return result
    return engine.submit(run()).result(timeout=30)


def inner(page):
    return page.frame_locator("#outer").frame_locator("iframe[name=inner]")


def start(engine, site, session=1):
    assert engine.start_recording(session, site + "/").result(timeout=40)
    on_page(engine, lambda p: inner(p).locator("button").wait_for())


def clean(engine):
    async def check(page):
        frames = [await f.evaluate(
            "Object.keys(window).filter(k => k.startsWith('__rec_')).length") for f in page.frames]
        return sum(frames), len(page.context.pages)
    return on_page(engine, check)


def test_records_clicks_in_order_with_locators_and_frames(engine, site):
    start(engine, site)

    async def act(page):
        await page.locator("#start span").click()
        await page.locator(".dup").nth(1).click()
        await page.locator("#overlay").click()
        await page.locator("#u").click()
        await page.locator("#p").click()                 # câmpul de parolă: ignorat
        await page.keyboard.type("x")
        await page.locator("#tok").click()
        await page.evaluate("document.getElementById('start').click()")   # click sintetic
        await page.get_by_role("button", name="În umbră").click()
        await inner(page).get_by_role("button", name="Play").click()
        cdp = await page.context.new_cdp_session(page.frame_locator("#outer").owner and
                                                 page.frames[1])   # reușește doar pe OOPIF
        await cdp.detach()
        await page.get_by_role("link", name="Mai departe").click()
        await page.wait_for_url("**/next**")
        await page.get_by_role("button", name="Final").click()

    on_page(engine, act)
    workflow = engine.stop_recording(1).result(timeout=20)
    assert workflow == recorder_state(engine, "finished")["workflow"]
    assert validate_workflow(workflow) == ""
    assert (workflow["schema_version"], workflow["initial_url"]) == (1, site + "/")

    actions = workflow["actions"]
    assert [a["seq"] for a in actions] == list(range(1, len(actions) + 1))
    assert [a["t_ms"] for a in actions] == sorted(a["t_ms"] for a in actions)
    clicks = [a for a in actions if a["type"] == "click"]
    assert [a["element"]["tag"] for a in clicks] == [
        "button", "button", "div", "input", "button", "button", "button", "a", "button"]

    def kinds(click):
        return {loc["kind"]: loc for loc in click["locators"]}

    first = kinds(clicks[0])
    assert [loc["kind"] for loc in clicks[0]["locators"]] == [
        "role", "text", "testid", "id", "css", "css"]
    assert first["role"] == {"kind": "role", "role": "button", "name": "Pornește",
                             "count": 1, "unique": True}
    assert first["css"]["value"]
    duplicate = kinds(clicks[1])
    assert duplicate["role"]["count"] == 2 and not duplicate["role"]["unique"]
    assert any(loc["unique"] for loc in clicks[1]["locators"])
    assert clicks[2]["locators"]                      # overlay eliminat la pointerdown
    assert clicks[3]["diagnostics"]["auth_field"] and "text" not in kinds(clicks[3])
    assert "role" not in kinds(clicks[4]) or kinds(clicks[4])["role"]["name"] != TOKEN
    assert clicks[5]["diagnostics"]["in_shadow_dom"]

    framed = clicks[6]["frame"]
    assert framed["url"].endswith("/inner") and len(framed["chain"]) == 2
    assert framed["chain"][0]["url"].startswith("http://localhost:")
    assert any(loc["kind"] == "id" and loc["value"] == "outer" and loc["unique"]
               for loc in framed["chain"][0]["locators"])
    assert framed["chain"][1]["name"] == "inner"

    navigation = next(a for a in actions if a["type"] == "navigate")
    assert navigation["frame"]["url"].endswith("/next?token=***")
    assert navigation["after_seq"] == clicks[7]["seq"]

    dumped = json.dumps(workflow, ensure_ascii=False)
    for secret in (SECRET, TOKEN, "ion@exemplu.ro", '"x"', '"y"'):
        assert secret not in dumped, secret
    assert clean(engine) == (0, 1)                    # ascultătorii au fost scoși


def test_recorded_locators_match_playwright_counts(engine, site):
    start(engine, site)
    on_page(engine, lambda p: p.locator("#start").click())
    on_page(engine, lambda p: p.locator(".dup").first.click())
    workflow = engine.stop_recording(1).result(timeout=20)

    async def counts(page):
        found = []
        for click in (a for a in workflow["actions"] if a["type"] == "click"):
            for loc in click["locators"]:
                if loc["kind"] == "role":
                    target = page.get_by_role(loc["role"], name=loc["name"], exact=True)
                elif loc["kind"] == "text":
                    target = page.get_by_text(loc["value"], exact=True)
                elif loc["kind"] == "testid":
                    target = page.locator(f'[{loc["attribute"]}="{loc["value"]}"]')
                elif loc["kind"] == "id":
                    target = page.locator(f'#{loc["value"]}')
                else:
                    target = page.locator(loc["value"])
                found.append((loc["kind"], loc["count"], await target.count()))
        return found

    mismatched = [row for row in on_page(engine, counts) if row[1] != row[2]]
    assert not mismatched


def test_cancel_discards_and_a_second_session_works(engine, site):
    start(engine, site)
    assert engine.start_recording(2, site + "/").result(timeout=20) is False   # una singură
    on_page(engine, lambda p: p.locator("#start").click())
    engine.cancel_recording(1).result(timeout=20)
    recorder_state(engine, "cancelled")
    assert engine.stop_recording(1).result(timeout=20) is None
    assert clean(engine) == (0, 1)
    on_page(engine, lambda p: p.reload())             # documentul nou se dezinstalează singur
    assert clean(engine) == (0, 1)

    start(engine, site, 3)
    on_page(engine, lambda p: p.locator("#start").click())
    workflow = engine.stop_recording(3).result(timeout=20)
    assert len(workflow["actions"]) == 1


def test_automation_is_refused_and_empty_recording_is_not_valid(engine, site):
    start(engine, site)
    engine.open_page(site + "/next").result(timeout=20)
    engine.play().result(timeout=20)
    assert on_page(engine, lambda p: p.title()) == "" and engine._page.url == site + "/"
    assert engine.stop_recording(1).result(timeout=20) is None
    assert "niciun click" in recorder_state(engine, "failed")["reason"]


def test_closing_the_tab_aborts(engine, site):
    start(engine, site)
    context, browser = engine._context, engine._context.browser
    on_page(engine, lambda p: p.locator("#start").click())

    async def close():
        await engine._page.close()

    engine.submit(close()).result(timeout=20)
    assert "închis" in recorder_state(engine, "failed")["reason"]
    assert engine.stop_recording(1).result(timeout=20) is None
    assert engine._recording is None
    assert engine.is_alive() and browser.is_connected() and engine._context is context
    start(engine, site, 2)                            # tab nou, recorder refolosibil
    on_page(engine, lambda p: p.locator("#start").click())
    assert engine.stop_recording(2).result(timeout=20)
    assert browser.is_connected() and engine._context is context   # oprirea nu închide Chrome
    stop_and_join(engine)
    assert not browser.is_connected()


@pytest.mark.parametrize("how", ["stop", "double_stop", "window_closed", "context_closed"])
def test_stopping_chrome_cleans_up(engine, site, how):
    start(engine, site)
    loop, browser = engine._loop, engine._context.browser
    if how in ("window_closed", "context_closed"):
        async def close():
            if how == "context_closed":
                await engine._context.close()
            else:                          # Chrome se închide singur, ca la închiderea ferestrei
                session = await engine._context.new_cdp_session(engine._page)
                await session.send("Browser.close")

        asyncio.run_coroutine_threadsafe(close(), loop)
    else:
        engine.stop()
        if how == "double_stop":          # al doilea loop.stop cade în timpul curățării
            loop.call_soon_threadsafe(lambda: loop.call_later(0.01, loop.stop))
    # La închiderea ferestrei, tabul se poate închide înaintea contextului.
    assert "închis" in recorder_state(engine, "failed")["reason"]
    wait_event(engine, lambda e: e.kind == Kind.STOPPED, seconds=20)
    engine._thread.join(20)
    assert not engine.is_alive()
    assert engine._recording is None and engine._context is None and engine._playwright is None
    assert loop.is_closed() and not asyncio.all_tasks(loop)
    assert browser is None or not browser.is_connected()


@pytest.mark.parametrize("launch_error, expected", [
    (None, "Nu am putut deschide"), ("lansare imposibilă", "lansare imposibilă")])
def test_failed_initialisation_stops_the_engine_and_keeps_the_reason(
        monkeypatch, tmp_path, launch_error, expected):
    from tvtester.engine import core

    before = threading.enumerate()
    with pytest.raises(AssertionError, match=expected):
        with running_engine(monkeypatch, tmp_path, "http://127.0.0.1:1/", launch_error):
            pytest.fail("inițializarea trebuia să eșueze")
    assert not [t for t in threading.enumerate()
                if t not in before and t.name == "browser-engine"]
    assert core.PROFILE_DIR == tmp_path / "profile"


def test_delayed_player_is_recorded_and_a_late_unrelated_iframe_is_not(engine, site, monkeypatch):
    from tvtester.engine import recorder

    monkeypatch.setattr(recorder, "_CORRELATE_S", 2.0)
    assert engine.start_recording(1, site + "/lazy").result(timeout=40)
    on_page(engine, lambda p: p.locator("button").click())
    on_page(engine, lambda p: p.wait_for_timeout(2500))
    on_page(engine, lambda p: p.evaluate("add('/next')"))        # fără legătură cu clickul
    on_page(engine, lambda p: p.wait_for_timeout(500))
    workflow = engine.stop_recording(1).result(timeout=20)
    urls = [a["frame"]["url"] for a in workflow["actions"] if a["type"] == "frame_navigate"]
    assert len(urls) == 1 and urls[0].endswith("/inner")


@pytest.mark.parametrize("ending", ["stop", "cancel", "fail", "close"])
def test_normal_capture_works_after_the_recorder_ends(engine, site, ending):
    if ending == "fail":
        assert engine.start_recording(1, "http://127.0.0.1:1/").result(timeout=40) is False
    else:
        start(engine, site)
        on_page(engine, lambda p: p.locator("#start").click())
    if ending == "stop":
        assert engine.stop_recording(1).result(timeout=20)
    elif ending == "cancel":
        engine.cancel_recording(1).result(timeout=20)
    elif ending == "close":
        async def close():
            await engine._page.close()

        engine.submit(close()).result(timeout=20)
        recorder_state(engine, "failed")
    assert engine._recording is None

    engine.open_page(site + "/next").result(timeout=40)
    engine.open_channel(site + "/channel").result(timeout=90)
    event = wait_event(engine, lambda e: e.kind == Kind.STREAM)
    assert event.data["activity"] == "embed" and event.data["url"].endswith("/live.m3u8")
    assert engine._embed_capture is not None and len(engine._context.pages) == 1
