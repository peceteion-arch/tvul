"""Un playlist VALID din tabul Embed ajunge în log și în catalog."""

from unittest.mock import MagicMock

import pytest

pytest.importorskip("tkinter")

from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus  # noqa: E402
from tvtester.engine.verification import VerifiedCandidate  # noqa: E402
from tvtester.models import Channel, Event, Kind, StreamCandidate  # noqa: E402
from tvtester.ui.tabs.embed import EmbedTab  # noqa: E402

PAGE = "https://site.example/ch"
REFERER = "https://site.example/"


@pytest.fixture
def tab():
    tab = EmbedTab(app=MagicMock())
    tab.active_channel = Channel(name="A1", url=PAGE, key="a1")
    tab.handle_event(Event(Kind.CANDIDATE_CAPTURE_STARTED,
                           data={"channel_url": PAGE, "capture_id": 2}))
    return tab


def send(tab, url="https://cdn.example/p.htm?token=SECRET", status=ProbeStatus.VALID,
         format_name="hls", capture_id=2, embed=True):
    candidate = StreamCandidate(url, REFERER, "GET", 200, "text/html", "xhr")
    result = MediaProbeResult(status, format_name=format_name, video_codecs=("h264",))
    tab.handle_event(Event(Kind.CANDIDATE_RESULT, data={
        "channel_url": PAGE, "capture_id": capture_id, "embed": embed,
        "verified": VerifiedCandidate(candidate, result)}))


def test_valid_playlist_is_saved_with_referer_and_logged_masked(tab):
    send(tab)
    url = "https://cdn.example/p.htm?token=SECRET"
    tab.app.streams.set_found.assert_called_once_with("a1", url, REFERER)
    tab.app.save_streams.assert_called_once()
    assert tab.streams[-1]["url"] == url and tab.active_channel.stream_url == url
    logged = " ".join(c.args[1] for c in tab.app.log_line.call_args_list)
    assert "VERIFICARE VALID" in logged and "SECRET" not in logged


@pytest.mark.parametrize("status", [s for s in ProbeStatus if s is not ProbeStatus.VALID])
def test_other_statuses_are_logged_not_saved(tab, status):
    send(tab, status=status)
    tab.app.streams.set_found.assert_not_called()
    tab.app.log_line.assert_called_once()


@pytest.mark.parametrize("extra", [{"format_name": "mpegts"}, {"capture_id": 1}, {"embed": False}])
def test_segment_stale_or_bulk_results_are_not_saved(tab, extra):
    send(tab, **extra)
    tab.app.streams.set_found.assert_not_called()


def test_only_first_valid_playlist_of_a_capture_is_saved(tab):
    send(tab)
    send(tab, url="https://cdn.example/other.htm")
    assert tab.app.streams.set_found.call_count == 1
