"""Playerul cu deblocare și două surse, în Chromium, cu pipeline-ul real FFprobe/FFmpeg."""

import asyncio
import functools
import http.server
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future

import pytest

from tvtester.browser import BrowserEngine
from tvtester.engine import fallback, fallback_player, fallback_probe
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.engine.verification import VerifiedCandidate
from tvtester.models import Kind, StreamCandidate

MAIN = """<button id=playerGateBtn title="Deblochează Player">Deblochează Player</button>
<div id=playerControls style="display:none">
<button class=source-button-tv data-index=0 onclick="fetch('/hit?s1');load(1)">Sursa 1</button>
<button class=source-button-tv data-index=1 onclick="fetch('/hit?s2');load(2)">Sursa 2</button></div>
<iframe id=iframePlayer width=400 height=300></iframe>
<script>
function load(n){iframePlayer.src='/frame'+n+'.html'}
playerGateBtn.onclick=()=>{fetch('/hit?gate');playerControls.style.display='block';load(1)}
</script>"""
FRAME = """<video id=v width=320></video><button class=play-button aria-label=Play
onclick="fetch('/hit?play{n}');v.src='/{media}?token=abc{n}&x=1';v.loop=true;v.play()">Play</button>"""


def _site(tmp_path, first: str, second: str):
    subprocess.run([shutil.which("ffmpeg"), "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=s=160x120:r=10", "-f", "lavfi", "-i", "sine", "-t", "6",
                    "-c:v", "libvpx", "-c:a", "libopus", str(tmp_path / "good.webm")], check=True)
    (tmp_path / "bad.webm").write_bytes(b"\x01\x02" * 5000)
    (tmp_path / "index.html").write_text(MAIN, encoding="utf-8")
    (tmp_path / "frame1.html").write_text(FRAME.format(n=1, media=first), encoding="utf-8")
    (tmp_path / "frame2.html").write_text(FRAME.format(n=2, media=second), encoding="utf-8")
    hits = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/hit?"):
                if "Mozilla" in self.headers.get("User-Agent", ""):   # nu cererile FFprobe
                    hits.append(self.path[5:])
                self.send_response(204)
                self.end_headers()
            else:
                super().do_GET()

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


async def _launch(p):
    """Chromium-ul Playwright sau, ca în aplicație, Chrome-ul instalat."""
    try:
        return await p.chromium.launch()
    except Exception:  # noqa: BLE001 - fără `playwright install`
        return await p.chromium.launch(channel="chrome")


def _run(tmp_path, monkeypatch, first, second):
    from playwright.async_api import async_playwright

    monkeypatch.setattr(fallback, "FALLBACK_DETECT_S", 3)
    monkeypatch.setattr(fallback_player, "PLAYER_SETTLE_S", 1)
    monkeypatch.setattr(fallback_probe, "_FULL_FILE_MIN_S", 1)   # fișierul de test are 6 s
    server, hits = _site(tmp_path, first, second)
    events = []

    async def main():
        engine = BrowserEngine(None)
        engine._emit = lambda kind, message="", data=None: events.append((kind, str(message)))
        async with async_playwright() as p:
            browser = await _launch(p)
            engine._context = await browser.new_context()
            url = f"http://127.0.0.1:{server.server_port}/index.html"
            found = await engine._test_fallbacks("k", [url], 1)
            left = len(engine._context.pages)
            await browser.close()
        return found, left

    found, left = asyncio.run(main())
    server.shutdown()
    return found, left, hits, "\n".join(m for k, m in events if k in (Kind.INFO, Kind.PLAYER))


def test_source_1_valid_never_touches_source_2(tmp_path, monkeypatch):
    found, left, hits, log = _run(tmp_path, monkeypatch, "good.webm", "bad.webm")
    assert hits == ["gate", "play1"] and left == 0
    assert "good.webm?token=abc1&x=1" in found["url"] and "good.webm?token=abc1&x=1" in log
    assert "RESULT: VALID" in log and "[SOURCE 2]" not in log


def test_source_2_only_after_source_1_results(tmp_path, monkeypatch):
    found, _, hits, log = _run(tmp_path, monkeypatch, "bad.webm", "good.webm")
    assert hits == ["gate", "play1", "s2", "play2"]
    assert "good.webm?token=abc2" in found["url"]
    first_second = log.index("Sursa 2 selectată")
    assert "bad.webm?token=abc1" in log[:first_second] and "RESULT: UNKNOWN" in log[:first_second]
    assert "[SOURCE 2][CANDIDATE" in log[first_second:]
    assert not any("abc1" in line for line in log[first_second:].splitlines())


class _Never:
    """Verificare care nu se termină niciodată."""

    def submit(self, candidates):
        return {c.url: Future() for c in candidates}

    def close(self):
        pass


def test_stuck_candidate_becomes_unknown_and_nothing_stays_pending(monkeypatch):
    monkeypatch.setattr(fallback_probe, "CANDIDATE_TIMEOUT_S", -9.5)   # expiră după 0,5 s
    log = []
    tracker = fallback_probe.CandidateTracker(lambda k, m="", data=None: log.append(m), "x", _Never())
    tracker.add(StreamCandidate("http://u:parola@h/s.php?t=1", "", "GET", 200, "", "xhr"), "SOURCE 1")
    started = time.monotonic()
    assert asyncio.run(tracker.drain(0, 30)) is None
    assert time.monotonic() - started < 5 and tracker.idle
    assert "timeout candidat" in log[-1] and "RESULT: UNKNOWN" in log[-1]
    assert "parola" not in "\n".join(log) and "http://h/s.php?t=1" in log[-1]


def test_cancel_gives_every_candidate_a_result():
    log = []
    tracker = fallback_probe.CandidateTracker(lambda k, m="", data=None: log.append(m), "x", _Never())
    for n in range(5):
        tracker.add(StreamCandidate(f"http://h/{n}", "", "GET", 200, "", "xhr"), "SOURCE 1")
    tracker.step()
    tracker.abandon("anulat")
    assert all(i.result.status is ProbeStatus.UNKNOWN for i in tracker.items.values())


def test_opaque_resources_are_candidates_but_scripts_are_not():
    for url, kind, ctype in (("http://h/a.php", "xhr", "text/plain"), ("http://h/live", "fetch", ""),
                             ("http://h/x.bin", "xhr", "application/octet-stream")):
        assert fallback_probe.worth_probing(kind, ctype, url)
    assert not fallback_probe.worth_probing("xhr", "application/json", "http://h/api")
    assert not fallback_probe.worth_probing("script", "text/javascript", "http://h/p")


def test_popup_on_first_play_click_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(fallback_player, "PLAY_CHECK_S", 2)
    popup_first = FRAME.replace('onclick="fetch', 'onclick="if(!window.n){{window.n=1;window.open(\'about:blank\');return}};fetch')
    monkeypatch.setattr(sys.modules[__name__], "FRAME", popup_first)
    found, left, hits, log = _run(tmp_path, monkeypatch, "good.webm", "bad.webm")
    assert found and hits == ["gate", "play1"] and "încercarea 2" in log


def _verified(url, referer="", status=ProbeStatus.VALID, duration=None, detail=""):
    candidate = StreamCandidate(url, referer, "GET", 206, "video/mp4", "media")
    return VerifiedCandidate(candidate, MediaProbeResult(
        status, format_name="mov,mp4", duration=duration, detail=detail))


def test_advert_and_short_clip_are_never_good():
    ad = "https://rr2---sn-x.googlevideo.com/videoplayback?dur=10.069"
    assert not fallback_probe.is_good(_verified(ad, "https://googleads.g.doubleclick.net/", duration=600))
    assert not fallback_probe.is_good(_verified("https://cdn.tv/intro.mp4", duration=10.069))
    assert fallback_probe.is_good(_verified("https://cdn.tv/film.mp4", duration=3600))


def test_computer_errors_are_unknown_not_invalid():
    for detail in ("exit 4294967284: Terminating thread with error: Cannot allocate memory",
                   "exit 4294967274: Output file is empty, nothing was encoded"):
        result = _verified("http://h/a", status=ProbeStatus.INVALID, detail=detail).result
        assert fallback_probe.normalize(result).status is ProbeStatus.UNKNOWN
    real = _verified("http://h/a", status=ProbeStatus.INVALID, detail="Invalid data found").result
    assert fallback_probe.normalize(real).status is ProbeStatus.INVALID


# ---------- un singur click în centrul iframe-ului ----------

_CENTER_MAIN = """<style>body{{margin:0}} #iframePlayer{{border:0;width:400px;height:300px}}</style>
<iframe id=iframePlayer src=/player.html style="{style}"></iframe>{extra}"""
_CENTER_PLAYER = """<style>body{{margin:0}} video{{width:400px;height:300px}}</style>
<video id=v></video>{extra}
<script>addEventListener('click',()=>{{fetch('/hit?click');{action}}})</script>"""
_START = "v.src='/good.webm';v.loop=true;v.play()"
_OVERLAY = "<div id=offerwall style='position:fixed;inset:0;z-index:9;background:#0008'></div>"


def _press_play(tmp_path, monkeypatch, *, action=_START, style="", extra="", inner="",
                media_hits=None):
    """Rulează `press_play` pe un iframe real; întoarce (clickuri mouse, cereri /hit, jurnal)."""
    from playwright.async_api import Mouse, async_playwright

    monkeypatch.setattr(fallback_player, "CONTROL_WAIT_S", 1)
    monkeypatch.setattr(fallback_player, "PLAY_CHECK_S", 3)
    server, hits = _site(tmp_path, "good.webm", "good.webm")
    (tmp_path / "center.html").write_text(
        _CENTER_MAIN.format(style=style, extra=extra), encoding="utf-8")
    (tmp_path / "player.html").write_text(
        _CENTER_PLAYER.format(action=action, extra=inner), encoding="utf-8")
    clicks, log = [], []
    real_click = Mouse.click

    async def counted(mouse, x, y, **kwargs):
        clicks.append((x, y))
        await real_click(mouse, x, y, **kwargs)

    monkeypatch.setattr(Mouse, "click", counted)

    async def main():
        async with async_playwright() as p:
            browser = await _launch(p)
            page = await browser.new_page()
            await page.goto(f"http://127.0.0.1:{server.server_port}/center.html")
            await page.wait_for_load_state("load")
            player = fallback_player.GatedPlayer(
                page, lambda kind, message="", data=None: log.append(message),
                media_hits or (lambda: 0))
            await player.press_play(0)
            await asyncio.sleep(0.5)        # eventualele cereri /hit întârziate
            await browser.close()

    asyncio.run(main())
    server.shutdown()
    return clicks, hits, "\n".join(log)


def test_single_center_click_starts_the_player(tmp_path, monkeypatch):
    clicks, hits, log = _press_play(tmp_path, monkeypatch)
    assert clicks == [(200, 150)] and hits == ["click"]
    assert "PLAY negăsit" in log and "Click unic în centrul iframe-ului executat" in log
    assert "Redare confirmată" in log


def test_center_click_is_not_repeated_when_nothing_starts(tmp_path, monkeypatch):
    clicks, hits, log = _press_play(tmp_path, monkeypatch, action="")
    assert len(clicks) == 1 and hits == ["click"]
    assert "un singur click" in log and "nu a fost confirmată" in log
    assert "Redare confirmată" not in log


@pytest.mark.parametrize("case, reason", [
    ({"style": "display:none"}, "iframe-ul este ascuns"),
    ({"style": "visibility:hidden"}, "iframe-ul este ascuns"),
    ({"style": "width:0;height:0"}, "Click în centru neexecutat"),
    ({"extra": _OVERLAY}, "overlay extern: div#offerwall"),
    ({"inner": "<a href=/ad style='position:fixed;inset:0'>ad</a>"}, "este un link"),
], ids=["display_none", "invisible", "zero_size", "external_overlay", "ad_link_inside"])
def test_no_center_click_on_hidden_or_covered_iframe(tmp_path, monkeypatch, case, reason):
    clicks, hits, log = _press_play(tmp_path, monkeypatch, **case)
    assert clicks == [] and hits == []
    assert reason in log


def test_no_center_click_when_media_is_already_requested(tmp_path, monkeypatch):
    clicks, hits, log = _press_play(tmp_path, monkeypatch, media_hits=lambda: 1)
    assert clicks == [] and hits == [] and "există deja trafic media" in log


@pytest.mark.parametrize("onclick", [_START, "this.remove()"], ids=["porneste", "dispare"])
def test_found_play_button_keeps_existing_behaviour(tmp_path, monkeypatch, onclick):
    button = (f"<button class=play-button style='position:fixed;top:0;left:0' "
              f"onclick=\"event.stopPropagation();fetch('/hit?button');{onclick}\">Play</button>")
    clicks, hits, log = _press_play(tmp_path, monkeypatch, inner=button)
    assert clicks == [] and hits == ["button"]      # nici după dispariția butonului
    assert "PLAY apăsat (încercarea 1)" in log and "Click unic" not in log
