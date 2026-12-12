"""Teste pentru descoperirea și păstrarea candidaților alternativi de stream (Pas 1).

Doar logică pură (clificare, păstrare, mascare, construcție din răspuns) — niciun
browser, niciun FFprobe. Verifică că:
  * HTTP 200 NU e tratat automat ca stream;
  * media (mpegurl/mp2t/dash) e păstrat indiferent de resource type;
  * HTML/XHR/FETCH cu extensie de pagina/stream e păstrat (cazul DIGI SPORT 1);
  * credențialele din URL se maschează la logare, dar URL-ul păstrat rămâne intact;
  * `Capture` păstrează candidații fără să-și afecteze `manifests` (compatibilitate).
"""

import pytest

from tvtester.engine.candidates import (
    CandidateCollector,
    _clean,
    is_candidate_response,
    mask_url,
)
from tvtester.models import StreamCandidate


class _Resp:
    """Înlocuitor minimal pentru `Response` din Playwright (metadate, fără corp)."""

    def __init__(self, url, status=200, content_type="text/html; charset=utf-8",
                 resource_type="xhr", referer="", method="GET", frame_url=""):
        self.url = url
        self.status = status
        self.headers = {"content-type": content_type}

        request = type("Request", (), {})()
        request.resource_type = resource_type
        request.method = method
        request.headers = {"referer": referer} if referer else {}
        self.request = request

        self._frame = type("Frame", (), {"url": frame_url})()

    @property
    def frame(self):
        return self._frame


def _collector(url, path, content_type="text/html; charset=utf-8",
               resource_type="xhr", referer="", method="GET", status=200,
               frame_url=""):
    """Construiește un răspuns sintetic, îl trece prin `CandidateCollector.from_response`."""
    resp = _Resp(url, status=status, content_type=content_type, resource_type=resource_type,
                 referer=referer, method=method, frame_url=frame_url)
    col = CandidateCollector()
    cand = col.from_response(
        resp,
        content_type=content_type,
        path=path,
        resource_type=resource_type,
        referer=referer,
        method=method,
        status=status,
    )
    return col, cand


# ---------- clasificare: 200 NU e automat stream ----------

@pytest.mark.parametrize("rt,ct,path,status,ok", [
    ("xhr", "text/html; charset=utf-8", "/canale/hbo", 200, False),
    ("document", "text/html; charset=utf-8", "/canale/hbo", 200, False),
    ("xhr", "text/html; charset=utf-8", "/ads/sponsor", 200, False),
    ("xhr", "application/json", "/api/catchup/1", 200, False),
    ("image", "image/png", "/x/logo.png", 200, False),
    ("xhr", "text/html; charset=utf-8", "/stream/1.ts", 404, False),
    ("xhr", "application/vnd.apple.mpegurl", "/s/index.m3u8", 500, False),
])
def test_not_a_candidate(rt, ct, path, status, ok):
    assert is_candidate_response(rt, ct, path, status) is ok


@pytest.mark.parametrize("rt,ct,path,status", [
    ("xhr", "text/html; charset=utf-8", "/live/digi-sport-1.htm", 200),
    ("fetch", "text/html", "/cdn/stream.m3u8", 200),
    ("xhr", "text/html; charset=utf-8", "/s/index.mpd", 200),
    ("xhr", "application/vnd.apple.mpegurl", "/x/y", 200),
    ("document", "video/mp2t", "/p/tok", 200),
    ("fetch", "audio/aac", "/s", 200),
    ("xhr", "application/dash+xml", "/x/mpd.xml", 200),
    ("xhr", "video/mp4", "/x.mp4", 200),
])
def test_is_candidate(rt, ct, path, status):
    assert is_candidate_response(rt, ct, path, status) is True


# ---------- mascarea credențialelor ----------

def test_mask_url_redacts_tokens_but_keeps_shape():
    url = "https://cdn.akamaisqli.site/stream.htm?token=abc&sig=xyz&channel=digi"
    masked = mask_url(url)
    assert "abc" not in masked and "xyz" not in masked
    assert "token=***" in masked and "sig=***" in masked
    assert "channel=digi" in masked            # parametrii nesensibili rămân
    assert masked != url and "token=abc" in url  # păstrat intact la log, mascat doar în URL-ul public


def test_mask_url_no_query_unchanged():
    assert mask_url("https://h/x/y.htm") == "https://h/x/y.htm"


def test_mask_url_blank_sensitive_value_unchanged():
    assert mask_url("https://h/x?token=&sig=") == "https://h/x?token=&sig="


def test_clean_strips_control_chars():
    assert _clean("a\tb\nc\x00d") == "a b c d"


# ---------- construire din răspuns + păstrare ----------

def test_from_response_records_html_candidate_with_frame():
    col, cand = _collector(
        "https://cdn.akamaisqli.site/live/digi-sport-1.htm",
        path="/live/digi-sport-1.htm",
        resource_type="xhr", referer="https://canale-tv.net/",
        frame_url="https://embed.canale-tv.net/p.html",
    )
    assert cand is not None and isinstance(cand, StreamCandidate)
    assert cand.url == "https://cdn.akamaisqli.site/live/digi-sport-1.htm"
    assert cand.referer == "https://canale-tv.net/"
    assert cand.resource_type == "xhr"
    assert cand.frame_url == "https://embed.canale-tv.net/p.html"
    assert cand in col and len(col) == 1


def test_from_response_not_candidate_returns_none():
    col, cand = _collector(
        "https://canale-tv.net/canale/hbo", path="/canale/hbo",
        resource_type="document", content_type="text/html; charset=utf-8",
    )
    assert cand is None and len(col) == 0


def test_collector_dedupes_by_url():
    col = CandidateCollector()
    col.add(StreamCandidate(url="https://h/a.htm", referer="", method="GET", status=200,
                            content_type="text/html", resource_type="xhr"))
    col.add(StreamCandidate(url="https://h/a.htm", referer="", method="GET", status=200,
                            content_type="text/html", resource_type="xhr"))
    col.add(StreamCandidate(url="https://h/b.ts", referer="", method="GET", status=200,
                            content_type="video/mp2t", resource_type="xhr"))
    assert len(col) == 2
    assert [c.url for c in col.candidates] == ["https://h/a.htm", "https://h/b.ts"]


def test_collector_ignores_4xx_and_empty():
    col = CandidateCollector()
    col.add(StreamCandidate(url="https://h/x.ts", referer="", method="GET", status=404,
                            content_type="video/mp2t", resource_type="xhr"))
    col.add(StreamCandidate(url="", referer="", method="GET", status=200,
                            content_type="video/mp2t", resource_type="xhr"))
    assert len(col) == 0


# ---------- Capture: păstrează candidații fără să atingă manifestele ----------

def _make_capture():
    from tvtester.engine.capture import Capture
    return Capture()


def test_capture_collects_candidates_independently_of_manifests():
    cap = _make_capture()
    cap.on_response(_Resp("https://h/s/index.m3u8", status=200,
                          content_type="application/vnd.apple.mpegurl",
                          resource_type="xhr"))
    cap.on_response(_Resp("https://cdn.akamaisqli.site/live/digi-sport-1.htm",
                          status=200, content_type="text/html; charset=utf-8",
                          resource_type="xhr", referer="https://canale-tv.net/"))
    cap.on_response(_Resp("https://canale-tv.net/canale/hbo",
                          status=200, content_type="text/html; charset=utf-8",
                          resource_type="document"))

    # manifestul e păstrat ca înainte (compatibilitate)
    assert cap.manifests[0][0].endswith("/s/index.m3u8")
    # candidații includ manifestul (media) și URL-ul HTML; nu pagina obișnuită
    urls = [c.url for c in cap.candidates]
    assert "https://cdn.akamaisqli.site/live/digi-sport-1.htm" in urls
    assert "https://h/s/index.m3u8" in urls
    assert "https://canale-tv.net/canale/hbo" not in urls
    # metadatele candidatului HTML
    htm = next(c for c in cap.candidates if c.url.endswith(".htm"))
    assert htm.referer == "https://canale-tv.net/"
    assert htm.resource_type == "xhr"
    assert htm.method == "GET"
    assert htm.status == 200
