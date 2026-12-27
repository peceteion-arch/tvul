"""Fallback din pagini web: ordine, validare, export, persistență (fără Chrome)."""

import asyncio
from concurrent.futures import Future

from tvtester.catalog.entries import StreamRecord
from tvtester.engine.fallback import FallbackMixin, is_good
from tvtester.engine.fallback_probe import CandidateTracker
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.engine.verification import VerifiedCandidate
from tvtester.export.m3u import ExportItem, build_live_playlist
from tvtester.models import Kind, StreamCandidate


def _verified(url, status=ProbeStatus.VALID, fmt="hls", duration=None):
    candidate = StreamCandidate(url, "", "GET", 200, "", "xhr")
    return VerifiedCandidate(candidate, MediaProbeResult(status, format_name=fmt, duration=duration))


class _Engine(FallbackMixin):
    def __init__(self, good=()):
        self.good, self.tried, self.events = set(good), [], []

    def _emit(self, kind, message="", data=None):
        if kind == Kind.FALLBACK:
            self.events.append((data["index"], data["status"]))

    async def _try_fallback_source(self, source, report):
        self.tried.append(source)
        if source == "http://boom/":
            raise RuntimeError("navigare eșuată")
        if source in self.good:
            return StreamCandidate(source + "v.m3u8", source, "GET", 200, "", "xhr"), ""
        return None, "invalid"


def test_sources_run_in_order_and_stop_at_first_good():
    engine = _Engine(good={"http://c/"})
    found = asyncio.run(engine._test_fallbacks("k", ["http://boom/", "http://b/", "http://c/", "http://d/"], 1))
    assert found["source"] == "http://c/"
    assert engine.tried == ["http://boom/", "http://b/", "http://c/"]
    assert (0, "FAILED") in engine.events and (2, "GOOD") in engine.events
    assert (3, "GOOD") not in engine.events


def test_all_sources_fail():
    engine = _Engine()
    assert asyncio.run(engine._test_fallbacks("k", ["http://a/", "http://b/"], 1)) is None
    assert engine.tried == ["http://a/", "http://b/"]
    assert [s for _, s in engine.events].count("FAILED") == 2


def test_only_valid_non_segment_is_good():
    for status in ProbeStatus:
        assert is_good(_verified("http://x/a.m3u8", status)) is (status is ProbeStatus.VALID)
    assert not is_good(_verified("http://x/seg1.ts", fmt="mpegts"))
    assert not is_good(_verified("http://x/seg.mp4", fmt="mp4", duration=6))
    assert is_good(_verified("http://x/film.mp4", fmt="mp4", duration=3600))
    assert is_good(_verified("http://x/stream", fmt="matroska,webm"))


def test_direct_manifest_uses_existing_probe():
    class Service:
        def __init__(self, status):
            self.status = status

        def submit(self, candidates):
            future = Future()
            future.set_result(_verified(candidates[0].url, self.status))
            return {candidates[0].url: future}

        def close(self):
            pass

    engine = FallbackMixin()
    engine._context, engine._closing, engine._emit = object(), False, lambda *a, **k: None
    for status, ok in ((ProbeStatus.VALID, True), (ProbeStatus.INVALID, False)):
        engine._new_tracker = lambda label, s=status: CandidateTracker(engine._emit, label, Service(s))
        found, _ = asyncio.run(engine._try_fallback_source("http://x/a.m3u8", lambda *a, **k: None))
        assert (found is not None) is ok


def test_order_survives_round_trip_and_pages_are_not_exported():
    urls = ["https://site.tv/pagina", "https://cdn.tv/b.m3u8", "https://alt.tv/live.html"]
    record = StreamRecord(url="https://cdn.tv/a.m3u8", fallback_urls=urls)
    assert StreamRecord.from_dict(record.to_dict()).fallback_urls == urls
    item = ExportItem(**{**{f: "" for f in ExportItem.__dataclass_fields__},
                         "url": record.url, "fallback_urls": urls})
    text = build_live_playlist([item])
    assert "cdn.tv/b.m3u8" in text
    assert "site.tv/pagina" not in text and "live.html" not in text
