"""Test de integrare: engine-ul REAL cu un Chromium real și un site fals servit local.

Verifică ce nu se poate verifica altfel: tabul se închide mereu, capturile paralele nu se
amestecă, anularea închide tabul, iar manifestele decoy sunt respinse.
Se sare automat dacă nu există niciun Chromium pe mașină.
"""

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

from tvtester.models import Kind

MANIFEST = "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4,\nseg1.ts\n#EXTINF:4,\nseg2.ts\n"

# Cum se comportă fiecare "canal" fals. Embed-ul cere manifestul fie singur, fie după click.
EMBEDS = {
    "auto":   "setTimeout(()=>fetch('/hls/auto/index.m3u8'), 400);",
    "auto2":  "setTimeout(()=>fetch('/hls/auto2/index.m3u8'), 700);",
    "click":  "document.getElementById('tvt-play').onclick=()=>fetch('/hls/click/index.m3u8');",
    "decoy":  "setTimeout(()=>fetch('/hls/decoy/index.m3u8'), 400);",
    "ads":    "setTimeout(()=>fetch('/hls/ad/index.m3u8'),300); setTimeout(()=>fetch('/hls/main/index.m3u8'),900);",
    "none":   "",   # nu cere niciodată un manifest
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/catchup/"):
            prog = path.rsplit("/", 1)[1]
            if prog == "3":                       # programul 3 nu se poate rezolva
                self._send("{}", "application/json", code=500)
            else:
                self._send(json.dumps({"url": f"https://cdn.example/vod/{prog}/index.m3u8",
                                       "title": f"Film {prog}", "time": f"1{prog}:00"}), "application/json")
        else:
            self._send("", code=404)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self._send("<html><body><h1>site principal</h1></body></html>")
        elif path == "/tv/live":
            self._send("""<html><body><h1 class="pagetitle">Digi Test Online Live</h1>
              <div class="epg-row on"><time>20:00</time><span>Jurnalul de seară</span></div>
              <button id="tvt-play" style="width:200px;height:80px">Play</button>
              <script>document.getElementById('tvt-play').onclick=()=>fetch('/hls/tvlive/index.m3u8');</script>
              </body></html>""")
        elif path == "/tv/vod":
            items = "".join(
                f'<div class="rs-item" data-program-id="{i}"><time>1{i}:00</time><span>Film {i}</span></div>'
                for i in (1, 2, 3))
            self._send(f"""<html><body><h1 class="pagetitle">Filme Test Online Live</h1>
              <div class="restart-strip">{items}</div>
              <script>window.tvtCatchup=(id)=>fetch('/api/catchup/'+id,{{method:'POST'}});</script>
              </body></html>""")
        elif path == "/tv/empty":
            self._send("<html><body><h1 class='pagetitle'>Gol Online Live</h1></body></html>")
        elif path == "/tv/blocked":
            self._send("blocked", code=429)
        elif path == "/blocked429":
            self._send("<html><body>Too many requests</body></html>", code=429)
        elif path == "/challenge":
            self._send("<html><head><title>Just a moment...</title></head><body>Verifying you are human</body></html>")
        elif path.startswith("/embed/"):
            name = path.rsplit("/", 1)[1]
            script = EMBEDS.get(name, "")
            self._send(f"<html><body style='margin:0'><button id='tvt-play' "
                       f"style='width:200px;height:80px'>Play</button><script>{script}</script></body></html>")
        elif path.endswith("index.m3u8"):
            body = MANIFEST
            if "/decoy/" in path:
                body = "#EXTM3U\n#EXTINF:4,\nhttps://v16.tiktokcdn.com/a.ts\n"
            self._send(body, "application/vnd.apple.mpegurl")
        else:
            self._send("", code=404)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(scope="module")
def engine(site):
    """Engine real, pornit pe Chromium (headless, --no-sandbox fiindcă rulează ca root)."""
    from tvtester.engine import core
    from tvtester import browser as browser_mod

    real_async_playwright = core.async_playwright

    class _Wrapped:
        def __init__(self, manager):
            self._manager = manager

        async def start(self):
            pw = await self._manager.start()
            chromium = pw.chromium
            original = chromium.launch_persistent_context

            async def launch(**kw):
                kw.update(executable_path=CHROMIUM, headless=True)
                kw.pop("channel", None)
                kw["args"] = list(kw.get("args", [])) + ["--no-sandbox"]
                return await original(**kw)

            chromium.launch_persistent_context = launch
            return pw

    core.async_playwright = lambda: _Wrapped(real_async_playwright())
    events: "queue.Queue" = queue.Queue()
    eng = browser_mod.BrowserEngine(events)
    eng.start(site + "/")

    deadline = time.time() + 40
    ready = False
    while time.time() < deadline and not ready:
        try:
            ready = events.get(timeout=0.5).kind == Kind.READY
        except queue.Empty:
            pass
    assert ready, "engine-ul nu a pornit"
    # așteptăm să se termine navigarea inițială, apoi golim coada
    time.sleep(1.5)
    yield eng
    eng.stop()
    core.async_playwright = real_async_playwright


def open_tabs(engine) -> int:
    async def count():
        return len([p for p in engine._context.pages if not p.is_closed()])
    return engine.submit(count()).result(timeout=10)


def wait_tabs(engine, expected: int, seconds: float = 6.0) -> int:
    end = time.time() + seconds
    while time.time() < end:
        n = open_tabs(engine)
        if n == expected:
            return n
        time.sleep(0.25)
    return open_tabs(engine)


def capture(engine, site, name, timeout=45.0):
    return engine.capture_stream(f"{site}/embed/{name}", timeout)


def test_autoplay_channel_is_captured_and_tab_closed(engine, site):
    baseline = open_tabs(engine)
    res = capture(engine, site, "auto").result(timeout=60)
    assert res["url"].endswith("/hls/auto/index.m3u8"), res
    assert res["referer"], "referer-ul trebuie păstrat (embed-urile îl cer)"
    assert wait_tabs(engine, baseline) == baseline, "tabul de captură trebuie închis"


def test_channel_needing_click_is_captured(engine, site):
    baseline = open_tabs(engine)
    res = capture(engine, site, "click").result(timeout=60)
    assert res["url"].endswith("/hls/click/index.m3u8"), res
    assert wait_tabs(engine, baseline) == baseline


def test_last_manifest_wins_like_embed_tab(engine, site):
    res = capture(engine, site, "ads").result(timeout=60)
    assert res["url"].endswith("/hls/main/index.m3u8"), res   # nu reclama de la început


def test_decoy_manifest_is_rejected(engine, site):
    baseline = open_tabs(engine)
    res = capture(engine, site, "decoy").result(timeout=60)
    assert res["url"] == "" and "decoy" in res["reason"], res
    assert wait_tabs(engine, baseline) == baseline


def test_no_manifest_reports_reason_and_closes_tab(engine, site):
    baseline = open_tabs(engine)
    res = capture(engine, site, "none", timeout=45).result(timeout=70)
    assert res["url"] == "" and "manifest" in res["reason"], res
    assert wait_tabs(engine, baseline) == baseline


def test_timeout_closes_tab(engine, site):
    baseline = open_tabs(engine)
    res = capture(engine, site, "none", timeout=3).result(timeout=30)
    assert res["url"] == "" and "timp" in res["reason"], res
    assert wait_tabs(engine, baseline) == baseline


def test_parallel_captures_do_not_mix_and_all_tabs_close(engine, site):
    baseline = open_tabs(engine)
    futures = {n: capture(engine, site, n) for n in ("auto", "auto2", "click")}
    time.sleep(1.2)
    assert open_tabs(engine) > baseline, "capturile rulează în tab-uri separate, simultan"

    results = {n: f.result(timeout=90) for n, f in futures.items()}
    for name, res in results.items():
        assert res["url"].endswith(f"/hls/{name}/index.m3u8"), (name, res)   # fiecare cu manifestul LUI
    assert wait_tabs(engine, baseline) == baseline


def test_cancel_closes_the_tab_quickly(engine, site):
    baseline = open_tabs(engine)
    future = capture(engine, site, "none", timeout=60)
    time.sleep(2.0)
    assert open_tabs(engine) == baseline + 1
    future.cancel()
    assert wait_tabs(engine, baseline, seconds=8) == baseline, "anularea trebuie să închidă tabul"


def test_main_tab_untouched_by_captures(engine, site):
    async def main_url():
        return engine._page.url
    assert engine.submit(main_url()).result(timeout=10).startswith(site)


def _capture_with_main(engine, site, main_path, name="auto"):
    original = engine._main_url
    engine._main_url = site + main_path
    try:
        return capture(engine, site, name, timeout=30).result(timeout=60)
    finally:
        engine._main_url = original


def test_http_429_on_main_page_is_reported_as_antibot_and_tab_closed(engine, site):
    baseline = open_tabs(engine)
    res = _capture_with_main(engine, site, "/blocked429")
    assert res["url"] == "" and res["reason"].startswith("anti-bot"), res
    assert "429" in res["reason"]
    assert wait_tabs(engine, baseline) == baseline


def test_challenge_page_is_reported_as_antibot(engine, site):
    baseline = open_tabs(engine)
    res = _capture_with_main(engine, site, "/challenge")
    assert res["url"] == "" and res["reason"].startswith("anti-bot"), res
    assert "verificare" in res["reason"]
    assert wait_tabs(engine, baseline) == baseline


def test_normal_failure_is_not_mislabelled_as_antibot(engine, site):
    res = capture(engine, site, "none", timeout=3).result(timeout=30)
    assert not res["reason"].startswith("anti-bot"), res


# ---------- TvTun: scanare în tab propriu ----------

def scan(engine, site, path, timeout=60.0, **kw):
    return engine.scan_tvtun_tab(f"{site}{path}", timeout, **kw)


def test_tvtun_live_channel_is_scanned_and_tab_closed(engine, site):
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/live").result(timeout=90)
    assert res["mode"] == "LIVE" and res["reason"] == "", res
    assert res["channel_name"] == "Digi Test"                   # «Online Live» din titlu dispare
    assert res["now_title"] == "Jurnalul de seară" and res["now_time"] == "20:00"
    assert res["live_url"].endswith("/hls/tvlive/index.m3u8") and res["live_referer"]
    assert wait_tabs(engine, baseline) == baseline


def test_tvtun_vod_channel_lists_programmes_without_resolving_by_default(engine, site):
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/vod").result(timeout=60)
    assert res["mode"] == "VOD" and res["reason"] == "", res
    assert [v["prog_id"] for v in res["vod"]] == ["1", "2", "3"]
    assert [v["title"] for v in res["vod"]] == ["Film 1", "Film 2", "Film 3"]
    assert [v["time_str"] for v in res["vod"]] == ["11:00", "12:00", "13:00"]
    assert all(v["stream_url"] == "" for v in res["vod"]), "scanarea simplă nu cere streamuri (anti-bot)"
    assert wait_tabs(engine, baseline) == baseline


def test_tvtun_resolve_specific_ids(engine, site):
    res = scan(engine, site, "/tv/vod", resolve_ids=("2",)).result(timeout=60)
    urls = {v["prog_id"]: v["stream_url"] for v in res["vod"]}
    assert urls["2"] == "https://cdn.example/vod/2/index.m3u8"
    assert urls["1"] == "" and urls["3"] == ""
    assert next(v for v in res["vod"] if v["prog_id"] == "2")["referer"]


def test_tvtun_resolve_first_n(engine, site):
    res = scan(engine, site, "/tv/vod", resolve_first=2).result(timeout=60)
    urls = {v["prog_id"]: v["stream_url"] for v in res["vod"]}
    assert urls["1"].endswith("/vod/1/index.m3u8") and urls["2"].endswith("/vod/2/index.m3u8")
    assert urls["3"] == ""


def test_tvtun_unresolvable_programme_does_not_break_the_scan(engine, site, monkeypatch):
    from tvtester.sources import tvtun
    monkeypatch.setattr(tvtun, "CATCHUP_WAIT_S", 1.5)            # nu așteptăm 8 s în test
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/vod", resolve_ids=("3", "1")).result(timeout=60)
    urls = {v["prog_id"]: v["stream_url"] for v in res["vod"]}
    assert urls["3"] == "" and urls["1"].endswith("/vod/1/index.m3u8")
    assert res["reason"] == "" and wait_tabs(engine, baseline) == baseline


def test_tvtun_antibot_is_reported_and_tab_closed(engine, site):
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/blocked").result(timeout=60)
    assert res["reason"].startswith("anti-bot") and "429" in res["reason"], res
    assert res["vod"] == [] and wait_tabs(engine, baseline) == baseline


def test_tvtun_live_without_manifest_reports_reason(engine, site):
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/empty", timeout=60).result(timeout=90)
    assert res["mode"] == "LIVE" and res["live_url"] == ""
    assert "manifest" in res["reason"], res
    assert res["channel_name"] == "Gol"                           # ce s-a aflat până atunci se păstrează
    assert wait_tabs(engine, baseline) == baseline


def test_tvtun_timeout_keeps_partial_result_and_closes_tab(engine, site):
    baseline = open_tabs(engine)
    res = scan(engine, site, "/tv/empty", timeout=4).result(timeout=30)
    assert "timp" in res["reason"] and res["channel_name"] == "Gol", res
    assert wait_tabs(engine, baseline) == baseline


def test_tvtun_scan_cancel_closes_tab(engine, site):
    baseline = open_tabs(engine)
    future = scan(engine, site, "/tv/empty", timeout=60)
    time.sleep(2.5)
    assert open_tabs(engine) == baseline + 1
    future.cancel()
    assert wait_tabs(engine, baseline, seconds=8) == baseline


def test_tvtun_scan_leaves_main_tab_alone(engine, site):
    async def main_url():
        return engine._page.url
    before = engine.submit(main_url()).result(timeout=10)
    scan(engine, site, "/tv/live").result(timeout=90)
    assert engine.submit(main_url()).result(timeout=10) == before
