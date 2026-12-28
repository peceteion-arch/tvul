"""Acces la player: deblocare, overlay, intervenția utilizatorului, surse și PLAY (Chromium real)."""

import asyncio
import base64
import functools
import http.server
import shutil
import subprocess
import threading

import pytest
from playwright.async_api import async_playwright

from tvtester.browser import BrowserEngine
from tvtester.engine import fallback, fallback_player, fallback_probe
from tvtester.models import Kind

# Reproduce `player.js`: comenzi `hidden`, `data-url` în base64, `src` setat după 30 ms.
PAGE = """<style>body{{margin:0}} #box{{position:relative;width:420px;height:320px}}
#playerGate{{position:absolute;inset:0;display:flex}} #playerGate.is-hidden{{display:none}}
.cover{{position:fixed;inset:0;z-index:999;background:#0008}}</style>
<div id=box><iframe id=iframePlayer src=about:blank width=400 height=300></iframe>
<video id=videoPlayer style=display:none></video>
<div id=playerGate><button id=playerGateBtn>Deblochează Player</button></div></div>
<div id=playerControls hidden>
<button class="source-button-tv active" data-index=0 data-kind=iframe data-url={one}>Sursa 1</button>
<button class=source-button-tv data-index=1 data-kind=iframe data-url={two}>Sursa 2</button></div>
<script>
const buttons=[...document.querySelectorAll('.source-button-tv')];
let current=-1;
function changeSource(i,force){{
  if(!force && i===current) return; current=i;
  buttons.forEach((b,n)=>b.classList.toggle('active',n===i));
  iframePlayer.src='about:blank';
  setTimeout(()=>iframePlayer.src=atob(buttons[i].dataset.url),30);
}}
playerGateBtn.onclick=()=>{{fetch('/hit?gate');playerGate.className='is-hidden';
  playerControls.hidden=false;changeSource(0,true)}};
buttons.forEach((b,i)=>b.onclick=()=>{{fetch('/hit?s'+(i+1));changeSource(i,false)}});
{script}
</script>"""
FRAME = """<video id=v width=320></video><button class=play-button aria-label=Play
onclick="fetch('/hit?play{n}');{action}">Play</button>"""
PLAYS = "v.src='/{media}?token=abc{n}';v.loop=true;v.play()"

COVER = "document.body.insertAdjacentHTML('beforeend','<div class=cover id={id}></div>');"
UNCOVER = "() => document.querySelectorAll('.cover').forEach(e => e.remove())"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    for module, name, value in (
        (fallback, "FALLBACK_DETECT_S", 2), (fallback_probe, "_FULL_FILE_MIN_S", 1),
        (fallback_player, "PLAYER_SETTLE_S", 0.5), (fallback_player, "CONTROL_WAIT_S", 2),
        (fallback_player, "PLAY_CHECK_S", 2), (fallback_player, "ACCESS_WAIT_S", 30),
    ):
        monkeypatch.setattr(module, name, value)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    folder = tmp_path_factory.mktemp("media")
    subprocess.run([shutil.which("ffmpeg"), "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=s=160x120:r=10", "-f", "lavfi", "-i", "sine", "-t", "6",
                    "-c:v", "libvpx", "-c:a", "libopus", str(folder / "good.webm")], check=True)
    return (folder / "good.webm").read_bytes()


class Site:
    def __init__(self, folder, media, first="good.webm", second="good.webm",
                 script="", action=None):
        self.hits, self.paths = [], []
        (folder / "good.webm").write_bytes(media)
        (folder / "bad.webm").write_bytes(b"\x01\x02" * 5000)
        for n, name in ((1, first), (2, second)):
            act = PLAYS.format(media=name, n=n) if action is None else action
            (folder / f"frame{n}.html").write_text(FRAME.format(n=n, action=act), "utf-8")
        site = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                browser = "Mozilla" in self.headers.get("User-Agent", "")    # nu FFprobe
                if browser:
                    site.paths.append(self.path)
                if self.path.startswith("/hit?"):
                    if browser:
                        site.hits.append(self.path[5:])
                    self.send_response(204)
                    self.end_headers()
                else:
                    super().do_GET()

        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Handler, directory=str(folder)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.server.server_port}"
        self.url = base + "/index.html"
        one, two = (base64.b64encode(f"{base}/frame{n}.html".encode()).decode() for n in (1, 2))
        (folder / "index.html").write_text(PAGE.format(one=one, two=two, script=script), "utf-8")


class Run:
    """Un test de fallback în curs, cu acces la tab („utilizatorul”) și la jurnal."""

    def __init__(self, engine, task, events):
        self.engine, self.task, self.events = engine, task, events

    @property
    def log(self):
        return "\n".join(message for _, message, _ in self.events)

    @property
    def page(self):
        return self.engine._context.pages[0]

    @property
    def statuses(self):
        return [data["status"] for kind, _, data in self.events if kind == Kind.FALLBACK]

    async def until(self, text, timeout=25):
        async def seen():
            while text not in self.log:
                assert not self.task.done(), self.log
                await asyncio.sleep(0.1)
        await asyncio.wait_for(seen(), timeout)


def drive(site, user=None):
    """Rulează fallback-ul; `user(run)` simulează intervenția. Întoarce (rezultat, run, taburi)."""
    events = []

    async def main():
        engine = BrowserEngine(None)
        engine._emit = lambda kind, message="", data=None: events.append((kind, str(message), data))
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception:  # noqa: BLE001 - fără `playwright install`
                browser = await p.chromium.launch(channel="chrome")
            engine._context = await browser.new_context(viewport={"width": 800, "height": 600})
            run = Run(engine, asyncio.ensure_future(
                engine._test_fallbacks("k", [site.url], 1)), events)
            if user:
                await user(run)
            try:
                found = await run.task
            except asyncio.CancelledError:
                found = "anulat"
            left = len(engine._context.pages)
            await browser.close()
        return found, run, left

    try:
        return asyncio.run(main())
    finally:
        site.server.shutdown()


WAITING = "Aștept intervenția"


def test_normal_flow_confirms_source_1_without_clicking_it(tmp_path, media):
    site = Site(tmp_path, media)
    found, run, left = drive(site)
    assert found and "good.webm?token=abc1" in found["url"] and left == 0
    assert site.hits == ["gate", "play1"]
    assert "Sursa 1 selectată; player confirmat: http://127.0.0.1" in run.log
    assert "frame1.html" in run.log and WAITING not in run.log


def test_overlay_waits_keeps_tab_and_capture_then_resumes_without_reload(tmp_path, media):
    site = Site(tmp_path, media, script=COVER.format(id="wall"))
    (tmp_path / "during-wait.php").write_bytes(b"x" * 100)

    async def user(run):
        await run.until(WAITING)
        page = run.page
        await asyncio.sleep(1.5)
        assert site.hits == [] and not page.is_closed()          # niciun click prin overlay
        await page.evaluate("() => fetch('/during-wait.php')")   # trafic apărut în așteptare
        await run.until("during-wait.php")                       # capturat: listener activ
        await page.evaluate(UNCOVER)

    found, run, left = drive(site, user)
    assert found and site.hits == ["gate", "play1"] and left == 0
    assert site.paths.count("/index.html") == 1                  # fără reload
    assert "overlay extern: div#wall.cover" in run.log
    assert "[FALLBACK][ACCES][CANDIDATE" in run.log
    assert "WAITING FOR USER" in run.statuses and run.statuses[-1] == "GOOD"


def test_user_unlocks_himself_and_nothing_is_clicked_again(tmp_path, media):
    site = Site(tmp_path, media, script=COVER.format(id="wall"))

    async def user(run):
        await run.until(WAITING)
        await run.page.evaluate(UNCOVER.replace(
            "e.remove())", "e.remove()) || playerGateBtn.click()"))

    found, run, _ = drive(site, user)
    assert found and site.hits == ["gate", "play1"]


def test_source_1_is_restored_if_user_left_source_2_selected(tmp_path, media):
    site = Site(tmp_path, media, script=COVER.format(id="wall"))

    async def user(run):
        await run.until(WAITING)
        await run.page.evaluate("""() => { document.querySelector('.cover').remove();
            playerGate.className = 'is-hidden'; playerControls.hidden = false;
            changeSource(1, true); }""")

    found, run, _ = drive(site, user)
    assert found and "abc1" in found["url"] and site.hits == ["s1", "play1"]


def test_access_timeout_is_not_a_media_verdict_and_source_2_is_not_tried(
        tmp_path, media, monkeypatch):
    monkeypatch.setattr(fallback_player, "ACCESS_WAIT_S", 3)
    site = Site(tmp_path, media, script=COVER.format(id="wall"))
    found, run, left = drive(site)
    assert found is None and left == 0 and site.hits == []
    assert "acces indisponibil" in run.log
    assert "SOURCE 2" not in run.log and "RESULT: INVALID" not in run.log


@pytest.mark.parametrize("stop", ["cancel", "tab"])
def test_waiting_can_be_cancelled(tmp_path, media, stop):
    site = Site(tmp_path, media, script=COVER.format(id="wall"))

    async def user(run):
        await run.until(WAITING)
        if stop == "cancel":
            run.task.cancel()       # exact ce face oprirea engine-ului
        else:
            await run.page.close()
        await asyncio.wait({run.task}, timeout=8)
        assert run.task.done()

    found, run, left = drive(site, user)
    assert left == 0 and site.hits == []
    if stop == "cancel":
        assert found == "anulat"
    else:
        assert found is None and "tabul a fost închis" in run.log


def test_source_2_is_selected_and_iframe_change_confirmed(tmp_path, media):
    site = Site(tmp_path, media, first="bad.webm")
    found, run, _ = drive(site)
    assert found and "abc2" in found["url"]
    assert site.hits == ["gate", "play1", "s2", "play2"]
    confirmed = run.log.split("Sursa 2 selectată; player confirmat: ")[1].splitlines()[0]
    assert confirmed.endswith("/frame2.html")


def test_covered_source_2_button_waits_for_user(tmp_path, media):
    script = ("playerGateBtn.addEventListener('click',()=>document.body.insertAdjacentHTML("
              "'beforeend','<div class=cover id=ad style=\"top:320px\"></div>'));")
    site = Site(tmp_path, media, first="bad.webm", script=script)

    async def user(run):
        await run.until(WAITING)
        assert "s2" not in site.hits
        await run.page.evaluate(UNCOVER)

    found, run, _ = drive(site, user)
    assert found and site.hits == ["gate", "play1", "s2", "play2"]


def test_source_2_click_without_iframe_change_is_not_reported_as_selected(
        tmp_path, media, monkeypatch):
    monkeypatch.setattr(fallback_player, "ACCESS_WAIT_S", 2)
    site = Site(tmp_path, media, first="bad.webm",
                script="buttons[1].onclick=()=>fetch('/hit?s2');")
    found, run, _ = drive(site)
    assert found is None and "Sursa 2 selectată" not in run.log
    assert "SOURCE 2 neverificată, acces indisponibil" in run.log
    assert site.hits == ["gate", "play1", "s2"]              # un singur click, fără repetări


def test_play_in_iframe_covered_by_page_overlay_resumes_after_user(tmp_path, media):
    # Overlay-ul apare peste iframe imediat după deblocare.
    script = ("playerGateBtn.addEventListener('click',()=>document.getElementById('box')"
              ".insertAdjacentHTML('beforeend','<div class=cover id=ad style=\"position:"
              "absolute\"></div>'));")
    site = Site(tmp_path, media, script=script)

    async def user(run):
        await run.until("PLAY inaccesibil")
        assert site.hits == ["gate"]
        await run.page.evaluate(UNCOVER)

    found, run, _ = drive(site, user)
    assert found and site.hits == ["gate", "play1"]
    assert "PLAY apăsat (încercarea 1)" in run.log


def test_play_without_media_traffic_is_checked_and_both_sources_tried(tmp_path, media):
    site = Site(tmp_path, media, action="")
    found, run, _ = drive(site)
    assert found is None
    assert site.hits == ["gate", "play1", "play1", "s2", "play2", "play2"]
    assert run.log.count("nu a apărut trafic media") == 2
    assert "SOURCE 1 fără stream valid" in run.log and "SOURCE 2 fără stream valid" in run.log
    assert "RESULT: VALID" not in run.log


def test_user_waiting_time_does_not_consume_the_source_limit(monkeypatch):
    monkeypatch.setattr(fallback, "FALLBACK_SOURCE_S", 0.6)

    class Engine(fallback.FallbackMixin):
        def __init__(self, waits):
            self.waits, self.log = waits, []

        def _emit(self, kind, message="", data=None):
            self.log.append(message)

        async def _try_fallback_source(self, source, report):
            if self.waits:
                report.clock.start()
            await asyncio.sleep(1.5)
            report.clock.stop()
            return None, "probă încheiată"

    waiting, stuck = Engine(True), Engine(False)
    asyncio.run(waiting._test_fallbacks("k", ["http://a/"], 1))
    asyncio.run(stuck._test_fallbacks("k", ["http://a/"], 1))
    assert "probă încheiată" in "\n".join(waiting.log)
    assert "timp depășit" in "\n".join(stuck.log)
