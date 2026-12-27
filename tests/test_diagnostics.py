"""Observații diagnostice pentru .asp/.php + application/octet-stream."""

from __future__ import annotations

import queue

import pytest

from tvtester.engine.antidevtools import AntiDevtoolsMixin
from tvtester.engine.candidates import is_candidate_response, mask_url
from tvtester.engine.capture import Capture
from tvtester.engine.core import BrowserCore
from tvtester.engine.diagnostics import MAX_LOG_PER_SESSION, mask_diag_url
from tvtester.engine.sniffer import SnifferMixin
from tvtester.models import Kind

SECRET = "SECRETvalue1234567890abcd"
OCTET = "application/octet-stream"


class Frame:
    def __init__(self, url):
        self.url = url


class Request:
    def __init__(self, resource_type, referer):
        self.resource_type = resource_type
        self.method = "GET"
        self.headers = {"referer": referer} if referer else {}


class Response:
    def __init__(self, url, content_type=OCTET, status=200, resource_type="xhr",
                 referer="", length="1718"):
        self.url = url
        self.status = status
        self.headers = {"content-type": content_type}
        if length is not None:
            self.headers["content-length"] = length
        self.request = Request(resource_type, referer)
        self.frame = Frame(f"https://player.example/embed?token={SECRET}")


class Engine(AntiDevtoolsMixin, SnifferMixin, BrowserCore):
    def __init__(self):
        super().__init__(queue.Queue())

    def drain(self):
        out = []
        while not self._events.empty():
            out.append(self._events.get())
        return out


@pytest.mark.parametrize("ext", ["asp", "php", "ASP"])
@pytest.mark.parametrize("resource_type", ["xhr", "fetch", "media"])
def test_octet_stream_is_recorded(ext, resource_type):
    engine = Engine()
    engine._on_response(Response(f"https://cdn.example/live/a.{ext}",
                                 resource_type=resource_type,
                                 referer="https://player.example/"))

    (item,) = engine._diag.observations
    assert item["status"] == 200
    assert item["content_type"] == OCTET
    assert item["resource_type"] == resource_type
    assert item["referer"] == "https://player.example/"
    assert item["frame"] == "https://player.example/embed?token=***"
    assert item["size"] == 1718
    (event,) = engine.drain()
    assert event.kind == Kind.NETWORK and event.message.startswith("DIAG octet-stream")


@pytest.mark.parametrize("status", [403, 500])
def test_error_status_is_recorded(status):
    engine = Engine()
    engine._on_response(Response("https://cdn.example/a.php", status=status, length=None))

    (item,) = engine._diag.observations
    assert item["status"] == status and item["size"] is None
    assert engine._media_hits == 0


@pytest.mark.parametrize("url,content_type", [
    ("https://cdn.example/a.php", "application/json"),
    ("https://cdn.example/a.bin", OCTET),
    ("https://cdn.example/a.bin?x=b.php", OCTET),
    ("https://cdn.example/a.aspx", OCTET),
])
def test_other_responses_are_not_recorded(url, content_type):
    engine = Engine()
    engine._on_response(Response(url, content_type))

    assert not engine._diag.observations
    assert not any(e.message.startswith("DIAG") for e in engine.drain())


@pytest.mark.parametrize("ext", ["asp", "php"])
def test_never_becomes_candidate_or_stream(ext):
    url = f"https://cdn.example/a.{ext}?tkn={SECRET}"
    engine = Engine()
    engine._on_response(Response(url))
    capture = Capture()
    capture.on_response(Response(url))
    capture._on_cdp_meta({"url": url, "status": 200, "content_type": OCTET,
                          "resource_type": "xhr"})

    assert not is_candidate_response("xhr", OCTET, url.split("?")[0], 200)
    assert capture.candidates == [] and capture.manifests == [] and capture.hits == 0
    assert not any(e.kind in (Kind.STREAM, Kind.CANDIDATES) for e in engine.drain())


def test_existing_media_activity_counter_is_unchanged():
    """Comportament păstrat: octet-stream cu 2xx număra deja ca activitate media."""
    engine = Engine()
    engine._on_response(Response("https://cdn.example/a.php"))
    assert engine._media_hits == 1


@pytest.mark.parametrize("url,content_type", [
    ("https://cdn.example/index.m3u8", "application/vnd.apple.mpegurl"),
    ("https://cdn.example/manifest.mpd", "application/dash+xml"),
    ("https://cdn.example/playlist.php", "application/vnd.apple.mpegurl"),
])
def test_hls_and_dash_still_work(url, content_type):
    engine = Engine()
    engine._on_response(Response(url, content_type))
    capture = Capture()
    capture.on_response(Response(url, content_type))

    assert any(e.kind == Kind.STREAM and e.message == url for e in engine.drain())
    assert [m[0] for m in capture.manifests] == [url]
    assert [c.url for c in capture.candidates] == [url]
    assert not engine._diag.observations


def test_tokens_are_masked_everywhere():
    url = (f"https://user:{SECRET}@cdn.example/x/{SECRET}/{SECRET}.php;sid={SECRET}"
           f"?tkn={SECRET}&e=999&{SECRET}#{SECRET}")
    url = url.replace(f".php;sid={SECRET}", ".php")
    engine = Engine()
    engine._diagnostics().on_request_will_be_sent({
        "request": {"url": url},
        "initiator": {"type": "script", "stack": {"callFrames": [
            {"url": f"https://player.example/p.js?v={SECRET}", "lineNumber": 4}]}},
    })
    engine._on_response(Response(url, referer=f"https://player.example/?auth={SECRET}"))

    (item,) = engine._diag.observations
    text = " ".join(e.message for e in engine.drain()) + repr(item)
    assert SECRET not in text and "999" not in item["url"]
    assert "tkn=***" in item["url"] and item["url"].endswith("&***")
    assert item["initiator"] == "script https://player.example/p.js?v=***:5"


def test_failed_asp_php_request_is_masked():
    class Failed:
        url = f"https://cdn.example/a.php?tkn={SECRET}"
        method = "GET"
        resource_type = "xhr"
        failure = "net::ERR_CONNECTION_RESET"

    engine = Engine()
    engine._on_request_failed(Failed())
    (event,) = engine.drain()
    assert SECRET not in event.message and "tkn=***" in event.message


def test_tkn_is_masked_in_existing_logs():
    assert mask_url(f"https://a.example/x?tkn={SECRET}") == "https://a.example/x?tkn=***"
    assert mask_diag_url("") == ""


def test_log_is_bounded_and_reset_per_channel():
    engine = Engine()
    for _ in range(10):
        engine._on_response(Response("https://cdn.example/a.asp"))
    assert len(engine.drain()) == 4  # 3 linii + «repetări ascunse»
    assert len(engine._diag.observations) == 10

    engine._reset_session("embed")
    engine._on_response(Response("https://cdn.example/a.asp"))
    assert len(engine.drain()) == 1

    for index in range(MAX_LOG_PER_SESSION + 20):
        engine._on_response(Response(f"https://cdn.example/{index}.php"))
    assert len(engine.drain()) == MAX_LOG_PER_SESSION


def test_broken_response_does_not_raise():
    engine = Engine()
    assert engine._observe_diagnostic(object()) is False
