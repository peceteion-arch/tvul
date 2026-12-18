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


def cand(url="https://cdn.example/a.m3u8?token=abc", content_type="", resource_type="xhr"):
    return StreamCandidate(url, "https://site.example/", "GET", 200, content_type, resource_type)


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


def htm_candidate(url="https://cdn.example/playback.htm", resource_type="xhr"):
    return StreamCandidate(url, "https://site.example/", "GET", 200, "text/html", resource_type)


def test_htm_html_manifest_scheduled_ahead_of_newer_html_segments(service, monkeypatch):
    release = threading.Event()
    fake_probe(monkeypatch, lambda c: release.wait(5) and MediaProbeResult(ProbeStatus.VALID))
    # Playlist-ul .htm e mai vechi ca ordinea, dar segmentele .html mai recente
    # nu-l pot depăși: toate manifestele (inclusiv .htm/HTML/XHR) vin înaintea segmentelor.
    urls = ["https://c.example/" + n for n in
            ("playlist.htm", "seg1.html", "seg2.html", "seg3.html", "seg4.html", "seg5.html")]
    futures = service.submit(
        [htm_candidate(urls[0])] + [cand(u, content_type="text/html") for u in urls[1:]]
    )
    skipped = {u.rsplit("/", 1)[1] for u, f in futures.items() if f.done()}
    # playlist.htm (prioritate 0) e programat, plus cele mai recente .html;
    # segmentele .html mai vechi (seg1..seg3) nu mai încap => limită.
    assert "playlist.htm" not in skipped
    assert skipped == {"seg1.html", "seg2.html", "seg3.html"}
    assert {f.result().result.reason for f in futures.values() if f.done()} == {"not_scheduled_limit"}
    release.set()


def test_htm_manifest_priority_and_segment_stays_plain(service, monkeypatch):
    fake_probe(monkeypatch, lambda c: MediaProbeResult(ProbeStatus.VALID))
    # .htm + HTML + XHR/FETCH/DOCUMENT => manifest (prioritate 0, ca .m3u8).
    assert verification.probe_priority(htm_candidate()) == 0
    assert verification.probe_priority(htm_candidate(resource_type="fetch")) == 0
    assert verification.probe_priority(htm_candidate(resource_type="document")) == 0
    # Segmentele .html NU sunt manifeste: rămân la prioritate de pagină (1).
    assert verification.probe_priority(cand("https://c.example/seg.html", "text/html")) == 1
    # .htm fără HTML / cu alt resource type => tot nu e manifest.
    assert verification.probe_priority(cand("https://c.example/x.htm", "application/json")) == 1
    assert verification.probe_priority(htm_candidate(resource_type="script")) == 1
    # Comportamentul .m3u8, .mpd, .ts rămâne neschimbat.
    assert verification.probe_priority(cand("https://c.example/a.m3u8")) == 0
    assert verification.probe_priority(cand("https://c.example/a.mpd")) == 0
    assert verification.probe_priority(cand("https://c.example/a.ts")) == 2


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
    engine._verify_candidates(capture, engine._candidate_dicts(capture), "https://site.example/ch", 7)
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
    engine._verify_candidates(capture, dicts, "https://site.example/ch", 7)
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

    def start(capture_id):
        tab.handle_event(Event(Kind.CANDIDATE_CAPTURE_STARTED, data={
            "channel_url": page, "capture_id": capture_id}))

    start(1)
    send(1, "https://a.example/old.m3u8", ProbeStatus.VALID)
    start(2)
    send(2, "https://a.example/v.m3u8", ProbeStatus.VIDEO_ONLY)
    send(2, "https://a.example/a.m3u8", ProbeStatus.AUDIO_ONLY)
    send(1, "https://a.example/late.m3u8", ProbeStatus.VALID)
    assert [(v.candidate.url[-6:], v.result.status) for v in tab.verified_candidates(page)] == [
        ("v.m3u8", ProbeStatus.VIDEO_ONLY), ("a.m3u8", ProbeStatus.AUDIO_ONLY)]


PAGE = "https://site.example/ch"


def embed_tab():
    pytest.importorskip("tkinter")
    from tvtester.ui.tabs.embed import EmbedTab

    return EmbedTab(app=None)


def started(capture_id, channel_url=PAGE):
    return Event(Kind.CANDIDATE_CAPTURE_STARTED,
                 data={"channel_url": channel_url, "capture_id": capture_id})


def result(capture_id, url, status=ProbeStatus.VALID):
    verified = verification.VerifiedCandidate(cand(url), MediaProbeResult(status))
    return Event(Kind.CANDIDATE_RESULT,
                 data={"channel_url": PAGE, "capture_id": capture_id, "verified": verified})


def urls(tab):
    return [v.candidate.url for v in tab.verified_candidates(PAGE)]


def test_new_capture_without_candidates_clears_old_results(service):
    tab = embed_tab()
    engine = Engine(service)
    # ID-urile vin din contorul global: ambele capturi le cer de la engine.
    first_id = engine._begin_candidate_capture(PAGE)
    tab.handle_event(engine.events.get_nowait())
    tab.handle_event(result(first_id, "https://a.example/old.m3u8"))
    assert urls(tab) == ["https://a.example/old.m3u8"]

    capture_id = engine._begin_candidate_capture(PAGE)
    engine._verify_candidates(Capture(), [], PAGE, capture_id)
    event = engine.events.get_nowait()
    assert engine.events.empty()
    tab.handle_event(event)
    assert urls(tab) == []


def test_late_result_is_rejected_after_new_capture_started():
    tab = embed_tab()
    tab.handle_event(started(1))
    tab.handle_event(started(2))
    tab.handle_event(result(1, "https://a.example/late.m3u8"))
    assert urls(tab) == []
    tab.handle_event(result(2, "https://a.example/new.m3u8"))
    assert urls(tab) == ["https://a.example/new.m3u8"]


def test_current_results_and_other_channels_are_independent():
    tab = embed_tab()
    tab.handle_event(started(1))
    tab.handle_event(started(2, "https://site.example/other"))
    tab.handle_event(result(1, "https://a.example/1.m3u8"))
    tab.handle_event(result(1, "https://a.example/2.m3u8", ProbeStatus.INVALID))
    assert [v.result.status for v in tab.verified_candidates(PAGE)] == [
        ProbeStatus.VALID, ProbeStatus.INVALID]


def test_successive_captures_emit_start_before_results(service, monkeypatch):
    fake_probe(monkeypatch, lambda c: MediaProbeResult(ProbeStatus.VALID))
    engine = Engine(service)
    tab = embed_tab()
    ids = []
    for name in ("first", "second"):
        capture = Capture()
        capture_id = engine._begin_candidate_capture(PAGE)
        capture._candidates.add(cand(f"https://a.example/{name}.m3u8"))
        engine._verify_candidates(capture, engine._candidate_dicts(capture), PAGE, capture_id)
        events = [engine.events.get(timeout=5), engine.events.get(timeout=5)]
        assert [e.kind for e in events] == [Kind.CANDIDATE_CAPTURE_STARTED, Kind.CANDIDATE_RESULT]
        for event in events:
            tab.handle_event(event)
        ids.append(capture_id)
        assert urls(tab) == [f"https://a.example/{name}.m3u8"]
    assert ids[0] < ids[1]
