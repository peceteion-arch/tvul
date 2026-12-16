import queue
import subprocess
import sys
import threading
import time

import pytest

from tvtester.engine import verification
from tvtester.engine.capture import Capture
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.engine.verification import VerificationService
from tvtester.models import Event, Kind, StreamCandidate
from tvtester.sources.canale_tv import CanaleTvMixin


def cand(url="https://cdn.example/a.m3u8?token=abc", content_type=""):
    return StreamCandidate(url, "https://site.example/", "GET", 200, content_type, "xhr")


@pytest.fixture
def service():
    s = VerificationService(workers=2, max_per_capture=3, max_pending=4)
    yield s
    s.close()


def fake_probe(monkeypatch, func):
    monkeypatch.setattr(verification, "probe_candidate", lambda c, runner=None: func(c))


@pytest.mark.parametrize("status", list(ProbeStatus))
def test_every_status_is_kept_with_original_candidate(service, monkeypatch, status):
    fake_probe(monkeypatch, lambda c: MediaProbeResult(status))
    original = cand()
    done = service.submit([original])[original.url].result(timeout=5)
    assert done.candidate is original
    assert done.result.status is status


def test_same_url_is_probed_once(service, monkeypatch):
    calls = []
    fake_probe(monkeypatch, lambda c: calls.append(c.url) or MediaProbeResult(ProbeStatus.VALID))
    futures = service.submit([cand(), cand()])
    futures[cand().url].result(timeout=5)
    assert calls == [cand().url]


def test_capture_limit_prefers_manifests_then_newest(service, monkeypatch):
    release = threading.Event()
    fake_probe(monkeypatch, lambda c: release.wait(5) and MediaProbeResult(ProbeStatus.VALID))
    urls = ["https://c.example/" + n for n in
            ("old.m3u8", "s1.ts", "page.htm", "s2.ts", "new.m3u8", "s3.ts")]
    futures = service.submit([cand(u) for u in urls])
    skipped = {u.rsplit("/", 1)[1] for u, f in futures.items() if f.done()}
    assert skipped == {"s1.ts", "s2.ts", "s3.ts"}
    assert {f.result().result.reason for f in futures.values() if f.done()} == {"not_scheduled_limit"}
    release.set()


def test_global_queue_is_bounded_and_frees_up(service, monkeypatch):
    release = threading.Event()
    fake_probe(monkeypatch, lambda c: release.wait(5) and MediaProbeResult(ProbeStatus.VALID))
    first = service.submit([cand(f"https://a.example/{i}.m3u8") for i in range(3)])
    second = service.submit([cand(f"https://b.example/{i}.m3u8") for i in range(3)])
    reasons = [f.result().result.reason for f in second.values() if f.done()]
    assert reasons == ["not_scheduled_queue_full"] * 2
    release.set()
    for future in [*first.values(), *second.values()]:
        future.result(timeout=5)
    deadline = time.time() + 5
    while service._pending and time.time() < deadline:
        time.sleep(0.01)
    assert service._pending == 0


def test_close_kills_running_process_and_cancels_queue(monkeypatch):
    service = VerificationService(workers=1)
    started = []
    real_popen = subprocess.Popen

    def popen(cmd, **kwargs):
        process = real_popen(cmd, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(verification.subprocess, "Popen", popen)

    def probe(c, runner):
        runner([sys.executable, "-c", "import time; time.sleep(60)"], 60)
        return MediaProbeResult(ProbeStatus.VALID)

    monkeypatch.setattr(verification, "probe_candidate", probe)
    futures = service.submit([cand("https://a.example/1.m3u8"), cand("https://a.example/2.m3u8")])
    deadline = time.time() + 5
    while not started and time.time() < deadline:
        time.sleep(0.01)

    began = time.time()
    service.close()
    assert time.time() - began < 1              # close() nu blochează
    assert started[0].wait(timeout=5) != 0      # procesul a fost oprit
    running = [f for f in futures.values() if not f.cancelled()]
    assert len(running) == 1
    assert running[0].result(timeout=5).result.reason == "cancelled"
    assert len(started) == 1
    assert service.submit([cand()])[cand().url].result().result.reason == "cancelled"


def test_runner_timeout_kills_process(service):
    with pytest.raises(subprocess.TimeoutExpired):
        service._run([sys.executable, "-c", "import time; time.sleep(60)"], 0.3)
    assert not service._processes


class Engine(CanaleTvMixin):
    def __init__(self, service):
        self._verification = service
        self._closing = False
        self.events = queue.Queue()

    def _emit(self, kind, message="", data=None):
        self.events.put(Event(kind, message, data))


def test_results_are_emitted_with_their_candidate(service, monkeypatch):
    statuses = {"https://a.example/1.m3u8": ProbeStatus.VALID,
                "https://a.example/2.m3u8": ProbeStatus.INVALID,
                "https://a.example/3.m3u8?token=x": ProbeStatus.UNKNOWN}
    fake_probe(monkeypatch, lambda c: MediaProbeResult(statuses[c.url]))
    capture = Capture()
    for url in statuses:
        capture._candidates.add(cand(url))
    engine = Engine(service)
    engine._verify_candidates(capture, engine._candidate_dicts(capture), "https://site.example/ch")
    events = [engine.events.get(timeout=5) for _ in statuses]
    assert {e.kind for e in events} == {Kind.CANDIDATE_RESULT}
    assert {e.data["channel_url"] for e in events} == {"https://site.example/ch"}
    got = {e.data["verified"].candidate.url: e.data["verified"].result.status for e in events}
    assert got == statuses


def test_no_verification_while_closing(service):
    engine = Engine(service)
    engine._closing = True
    capture = Capture()
    capture._candidates.add(cand())
    dicts = engine._candidate_dicts(capture)
    engine._verify_candidates(capture, dicts, "https://site.example/ch")
    assert "probe" not in dicts[0]


def test_engine_stop_closes_verification_immediately():
    from tvtester.browser import BrowserEngine

    engine = BrowserEngine(queue.Queue())
    engine._verification = VerificationService()
    engine.stop()
    assert engine._verification._closed


def test_embed_tab_keeps_results_of_latest_capture():
    pytest.importorskip("tkinter")
    from tvtester.ui.tabs.embed import EmbedTab

    tab = EmbedTab(app=None)
    page = "https://site.example/ch"

    def send(capture_id, url, status):
        verified = verification.VerifiedCandidate(cand(url), MediaProbeResult(status))
        assert tab.handle_event(Event(Kind.CANDIDATE_RESULT, data={
            "channel_url": page, "capture_id": capture_id, "verified": verified}))

    send(1, "https://a.example/old.m3u8", ProbeStatus.VALID)
    send(2, "https://a.example/v.m3u8", ProbeStatus.VIDEO_ONLY)
    send(2, "https://a.example/a.m3u8", ProbeStatus.AUDIO_ONLY)
    send(1, "https://a.example/late.m3u8", ProbeStatus.VALID)
    assert [(v.candidate.url[-6:], v.result.status) for v in tab.verified_candidates(page)] == [
        ("v.m3u8", ProbeStatus.VIDEO_ONLY), ("a.m3u8", ProbeStatus.AUDIO_ONLY)]
