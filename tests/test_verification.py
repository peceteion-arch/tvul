import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tvtester.engine import verification
from tvtester.engine.capture import Capture
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.engine.verification import CandidateVerifier
from tvtester.models import StreamCandidate
from tvtester.sources.canale_tv import CanaleTvMixin


def cand(url="https://cdn.example/a.m3u8?token=abc"):
    return StreamCandidate(url, "https://site.example/", "GET", 200,
                           "application/vnd.apple.mpegurl", "xhr")


@pytest.fixture
def pool():
    with ThreadPoolExecutor(max_workers=2) as executor:
        yield executor


@pytest.mark.parametrize("status", list(ProbeStatus))
def test_every_status_is_kept_with_original_candidate(pool, status):
    original = cand()
    verifier = CandidateVerifier(pool, lambda c: MediaProbeResult(status))
    done = verifier.submit([original])[original.url].result(timeout=5)
    assert done.candidate is original
    assert done.candidate.url == "https://cdn.example/a.m3u8?token=abc"
    assert done.result.status is status


def test_same_url_is_probed_once(pool):
    calls = []

    def probe(c):
        calls.append(c.url)
        return MediaProbeResult(ProbeStatus.VALID)

    verifier = CandidateVerifier(pool, probe)
    first = verifier.submit([cand(), cand()])
    second = verifier.submit([cand()])
    assert first[cand().url] is second[cand().url]
    second[cand().url].result(timeout=5)
    assert calls == [cand().url]


def test_submit_does_not_block_and_probe_runs_in_worker(pool):
    release = threading.Event()
    threads = []

    def probe(c):
        threads.append(threading.current_thread())
        release.wait(5)
        return MediaProbeResult(ProbeStatus.VALID)

    future = CandidateVerifier(pool, probe).submit([cand()])[cand().url]
    assert not future.done()
    release.set()
    future.result(timeout=5)
    assert threads[0] is not threading.current_thread()


def test_unexpected_exception_becomes_unknown(pool):
    def probe(c):
        raise RuntimeError("boom")

    done = CandidateVerifier(pool, probe).submit([cand()])[cand().url].result(timeout=5)
    assert done.result.status is ProbeStatus.UNKNOWN
    assert done.result.reason == "probe_error"


class Engine(CanaleTvMixin):
    def __init__(self, pool):
        self._probe_pool = pool
        self._closing = False


def test_candidate_dicts_get_their_own_result(pool, monkeypatch):
    statuses = {"https://a.example/1.m3u8": ProbeStatus.VALID,
                "https://a.example/2.m3u8": ProbeStatus.INVALID,
                "https://a.example/3.m3u8?token=x": ProbeStatus.UNKNOWN}
    monkeypatch.setattr(verification, "probe_candidate",
                        lambda c: MediaProbeResult(statuses[c.url]))
    capture = Capture()
    for url in statuses:
        capture._candidates.add(cand(url))
    dicts = Engine(pool)._candidate_dicts(capture)
    Engine(pool)._verify_candidates(capture, dicts)
    for item in dicts:
        assert item["probe"].result(timeout=5).result.status is statuses[item["url_full"]]


def test_no_verification_while_closing(pool):
    engine = Engine(pool)
    engine._closing = True
    capture = Capture()
    capture._candidates.add(cand())
    dicts = engine._candidate_dicts(capture)
    engine._verify_candidates(capture, dicts)
    assert "probe" not in dicts[0]
