"""Reîmprospătare / monitorizare: playlist `.htm` fără manifest .m3u8 (Chromium real)."""

import pytest

from test_capture_integration import engine, open_tabs  # noqa: F401 - fixture + utilitar
from test_embed_capture import site as _site  # noqa: F401 - serverul local

from tvtester.engine import verification
from tvtester.engine.media_probe import MediaProbeResult, ProbeStatus
from tvtester.sources import canale_tv

site = _site


def autoplay_channel(monkeypatch, site):
    """Playerul cere playlistul .htm imediat ce e injectat."""
    import test_embed_capture

    monkeypatch.setattr(test_embed_capture, "EMBED", test_embed_capture.EMBED.replace(
        "</script>", "window.startPlayback();\n</script>"))
    return f"{site}/embed/htm"


def run(engine, monkeypatch, site, status, format_name="hls"):
    probed = []

    def fake(candidate, runner=None):
        probed.append(candidate.url)
        return MediaProbeResult(status, format_name=format_name)

    monkeypatch.setattr(verification, "probe_candidate", fake)
    channel = autoplay_channel(monkeypatch, site)
    tabs = open_tabs(engine)
    result = engine.capture_stream(channel, 45).result(timeout=100)
    assert open_tabs(engine) == tabs
    return result, probed


def test_valid_htm_playlist_becomes_the_refresh_result(engine, monkeypatch, site):
    result, probed = run(engine, monkeypatch, site, ProbeStatus.VALID)
    playlist = f"{site}/live/p.htm?token=SECRET"
    assert result["url"] == playlist and result["referer"] and result["reason"] == ""
    assert probed == [playlist]                      # segmentele nu sunt verificate


@pytest.mark.parametrize("status, format_name", [
    (ProbeStatus.INVALID, "hls"), (ProbeStatus.UNKNOWN, "hls"), (ProbeStatus.VALID, "mpegts")])
def test_nothing_else_is_accepted(engine, monkeypatch, site, status, format_name):
    result, _ = run(engine, monkeypatch, site, status, format_name)
    assert result["url"] == "" and result["reason"]


def test_wait_is_bounded(engine, monkeypatch, site):
    import threading

    release = threading.Event()
    monkeypatch.setattr(canale_tv, "REFRESH_VERIFY_WAIT_S", 1.0)
    monkeypatch.setattr(verification, "probe_candidate",
                        lambda c, runner=None: release.wait(60) and MediaProbeResult(ProbeStatus.VALID))
    try:
        result = engine.capture_stream(autoplay_channel(monkeypatch, site), 45).result(timeout=100)
        assert result["url"] == ""
    finally:
        release.set()
