"""Captura de pe pagina Chrome existentă: engine real, Chromium real, site local."""

import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_capture_integration import engine, open_tabs  # noqa: F401 - fixture + utilitar

from tvtester.engine import embed_capture, verification
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.models import Kind

EMBED = """<html><body><script>
window.startPlayback = async () => {
  await fetch('/live/p.htm?token=SECRET');
  await fetch('/live/s1.html'); await fetch('/live/s2.html');
  await fetch('/api/info');
};
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/embed/"):
            body = EMBED
        elif path == "/live/p.htm":
            body = "#EXTM3U\n#EXTINF:8,\ns1.html\n"
        elif path.endswith(".html"):
            body = "G@ binar"
        else:
            body = "<html><body>pagina obisnuita</body></html>"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=UTF-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def probed(monkeypatch):
    calls = []

    def fake(candidate, runner=None):
        calls.append(candidate)
        return MediaProbeResult(ProbeStatus.VALID)

    monkeypatch.setattr(verification, "probe_candidate", fake)
    monkeypatch.setattr(embed_capture, "CAPTURE_SETTLE_S", 0.5)
    return calls


def drain(events):
    out = []
    while True:
        try:
            out.append(events.get_nowait())
        except queue.Empty:
            return out


def play_in_page(engine):
    """Redare pornită «manual», în iframe-ul din pagina existentă."""
    async def run():
        frame = next(f for f in engine._page.frames if "/embed/" in f.url)
        await frame.wait_for_function("window.startPlayback !== undefined")
        await frame.evaluate("window.startPlayback()")

    engine.submit(run()).result(timeout=20)


def wait_result(engine, seconds=15):
    events, end = [], time.time() + seconds
    while time.time() < end:
        events += drain(engine._events)
        if any(e.kind == Kind.CANDIDATE_RESULT for e in events):
            time.sleep(1)
            return events + drain(engine._events)
        time.sleep(0.2)
    pytest.fail("candidatul nu a ajuns la verificare")


def of_kind(events, kind):
    return [e for e in events if e.kind == kind]


def test_late_playback_and_reload_on_existing_page(engine, site, probed):
    channel = f"{site}/embed/htm"
    tabs = open_tabs(engine)
    drain(engine._events)
    engine.open_channel(channel).result(timeout=60)
    first_id = of_kind(drain(engine._events), Kind.CANDIDATE_CAPTURE_STARTED)[-1].data["capture_id"]

    play_in_page(engine)          # după ce open_channel s-a terminat
    events = wait_result(engine)

    playlist = f"{site}/live/p.htm?token=SECRET"
    assert [c.url for c in probed] == [playlist]      # segmentele nu sunt manifeste
    assert probed[0].referer                           # Referer-ul capturat
    collected = {c.url for c in engine._embed_capture.capture.candidates}
    assert collected == {playlist, f"{site}/live/s1.html", f"{site}/live/s2.html"}
    assert engine._embed_capture.capture.manifests == []
    result = of_kind(events, Kind.CANDIDATE_RESULT)[0].data
    assert (result["channel_url"], result["capture_id"]) == (channel, first_id)
    assert result["verified"].candidate.url == playlist

    previous = engine._embed_capture
    engine.reload_channel().result(timeout=30)
    started = of_kind(drain(engine._events), Kind.CANDIDATE_CAPTURE_STARTED)
    assert len(started) == 1 and started[0].data["capture_id"] > first_id
    assert previous.closed and previous is not engine._embed_capture
    time.sleep(1.5)

    play_in_page(engine)
    events = wait_result(engine)
    results = of_kind(events, Kind.CANDIDATE_RESULT)
    assert [e.data["capture_id"] for e in results] == [started[0].data["capture_id"]]
    assert len(probed) == 2                            # o dată pe captură, fără duplicate
    assert open_tabs(engine) == tabs                   # niciun tab suplimentar

    current = engine._embed_capture
    engine.close_channel().result(timeout=20)
    assert current.closed and engine._embed_capture is None


def test_play_starts_new_capture_only_when_needed(engine, site, probed):
    engine.open_channel(f"{site}/embed/htm").result(timeout=60)
    current = engine._embed_capture
    engine.play().result(timeout=60)
    assert engine._embed_capture is current            # activă: nu se dublează
    engine.submit(current.close()).result(timeout=10)
    engine.play().result(timeout=60)
    assert engine._embed_capture is not current and engine._embed_capture.active
    engine.open_page(f"{site}/").result(timeout=30)
    assert engine._embed_capture is None
