"""Teste pentru serviciul `media_probe` (FFprobe + FFmpeg), cu `subprocess.run` simulat.

Niciun executabil real nu e pornit și nicio rețea nu e folosită.
"""

import json
import subprocess

import pytest

from tvtester.engine import media_probe
from tvtester.engine.media_probe import (
    MediaProbeResult,
    ProbeStatus,
    probe_candidate,
    resolve_ffmpeg,
    resolve_ffprobe,
)
from tvtester.models import StreamCandidate

URL = "https://cdn.example.com/live/index.m3u8?token=SECRET123&id=7"
REFERER = "https://player.example.com/embed/5"
FFPROBE = "/opt/ff/ffprobe"
FFMPEG = "/opt/ff/ffmpeg"

VIDEO = {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720}
AUDIO = {"codec_type": "audio", "codec_name": "aac"}


def cand(url=URL, referer=REFERER):
    return StreamCandidate(url=url, referer=referer, method="GET", status=200,
                           content_type="application/vnd.apple.mpegurl",
                           resource_type="xhr")


def probe_json(*streams, fmt="hls", duration="12.5"):
    return json.dumps({"streams": list(streams),
                       "format": {"format_name": fmt, "duration": duration}})


class FakeRun:
    """Înlocuiește `subprocess.run`: răspunde separat pentru ffprobe și ffmpeg."""

    def __init__(self, probe=None, decode=None):
        self.probe = probe if probe is not None else subprocess.CompletedProcess([], 0, probe_json(VIDEO, AUDIO), "")
        self.decode = decode if decode is not None else subprocess.CompletedProcess([], 0, "", "")
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        outcome = self.probe if cmd[0] == FFPROBE else self.decode
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def cmd(self, exe):
        found = [c for c, _ in self.calls if c[0] == exe]
        assert len(found) == 1, f"{len(found)} apeluri pentru {exe}"
        return found[0]


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        f = FakeRun(**kw)
        monkeypatch.setattr(media_probe.subprocess, "run", f)
        return f
    return install


def run(candidate=None, **kw):
    return probe_candidate(candidate or cand(), ffprobe_path=FFPROBE, ffmpeg_path=FFMPEG, **kw)


def proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


# ---------------------------------------------------------------- rezultate

def test_video_and_audio_decoded_is_valid(fake):
    f = fake()
    r = run()
    assert r.status is ProbeStatus.VALID
    assert r.has_video and r.has_audio
    assert (r.width, r.height) == (1280, 720)
    assert r.video_codecs == ("h264",) and r.audio_codecs == ("aac",)
    assert r.format_name == "hls" and r.duration == 12.5
    assert r.decode_ok is True and r.reason == ""
    assert len(f.calls) == 2


def test_video_without_audio_is_video_only(fake):
    f = fake(probe=proc(0, probe_json(VIDEO)))
    r = run()
    assert r.status is ProbeStatus.VIDEO_ONLY
    assert r.has_video and not r.has_audio
    assert r.audio_codecs == ()
    cmd = f.cmd(FFMPEG)
    assert "0:v:0" in cmd and "0:a:0" not in cmd


def test_audio_without_video_is_audio_only(fake):
    f = fake(probe=proc(0, probe_json(AUDIO)))
    r = run()
    assert r.status is ProbeStatus.AUDIO_ONLY
    assert r.has_audio and not r.has_video
    assert (r.width, r.height) == (0, 0)
    cmd = f.cmd(FFMPEG)
    assert "0:a:0" in cmd and "0:v:0" not in cmd


def test_attached_picture_is_not_a_video_track(fake):
    cover = dict(VIDEO, disposition={"attached_pic": 1})
    fake(probe=proc(0, probe_json(cover, AUDIO)))
    r = run()
    assert r.status is ProbeStatus.AUDIO_ONLY
    assert not r.has_video


def test_ffprobe_without_media_tracks_is_invalid_and_skips_ffmpeg(fake):
    f = fake(probe=proc(0, probe_json({"codec_type": "data"}, {"codec_type": "subtitle"})))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "no_media_tracks"
    assert r.decode_ok is None
    assert [c[0] for c, _ in f.calls] == [FFPROBE]


def test_ffprobe_empty_streams_is_invalid(fake):
    f = fake(probe=proc(0, json.dumps({"streams": [], "format": {"format_name": "x"}})))
    r = run()
    assert r.status is ProbeStatus.INVALID and r.reason == "no_media_tracks"
    assert len(f.calls) == 1


def test_ffprobe_invalid_json_is_unknown(fake):
    for bad in ("not json", "", "[]", json.dumps({"streams": "x"})):
        f = fake(probe=proc(0, bad))
        r = run()
        assert r.status is ProbeStatus.UNKNOWN, bad
        assert r.reason == "ffprobe_invalid_json"
        assert len(f.calls) == 1


def test_ffprobe_nonzero_exit_is_unknown_even_with_json(fake):
    f = fake(probe=proc(1, probe_json(VIDEO, AUDIO), "Server returned 403 Forbidden"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "ffprobe_failed"
    assert "403" in r.detail
    assert len(f.calls) == 1


def test_ffprobe_timeout_is_unknown(fake):
    f = fake(probe=subprocess.TimeoutExpired(FFPROBE, 15))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffprobe_timeout"
    assert len(f.calls) == 1


def test_ffmpeg_timeout_is_unknown_and_keeps_probe_info(fake):
    fake(decode=subprocess.TimeoutExpired(FFMPEG, 20))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffmpeg_timeout"
    assert r.has_video and r.has_audio and r.video_codecs == ("h264",)
    assert r.decode_ok is None


def test_ffmpeg_nonzero_exit_is_invalid(fake):
    fake(decode=proc(1, "", "Invalid data found when processing input"))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "decode_failed" and r.decode_ok is False
    assert r.has_video and r.has_audio


def test_ffmpeg_decode_errors_with_exit_zero_are_invalid(fake):
    fake(decode=proc(0, "", "[h264 @ 0x1] error while decoding MB 3 4"))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "decode_errors" and r.decode_ok is False


def test_missing_executable_is_unknown(monkeypatch):
    def boom(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(media_probe.subprocess, "run", boom)
    r = run()
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffprobe_not_found"


def test_missing_ffmpeg_executable_is_unknown(fake):
    f = fake(decode=FileNotFoundError(FFMPEG))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffmpeg_not_found"
    assert r.has_video and r.has_audio
    assert len(f.calls) == 2


def test_no_executables_resolved_is_unknown_without_running(monkeypatch):
    called = []
    monkeypatch.setattr(media_probe.subprocess, "run", lambda *a, **k: called.append(a))
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setattr(media_probe, "FFPROBE_FALLBACK", "/nonexistent/ffprobe.exe")
    monkeypatch.setattr(media_probe.shutil, "which", lambda name: None)
    r = probe_candidate(cand())
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffprobe_not_found"
    assert called == []


def test_os_error_is_unknown(monkeypatch):
    def boom(cmd, **kw):
        raise PermissionError("denied")
    monkeypatch.setattr(media_probe.subprocess, "run", boom)
    r = run()
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "ffprobe_error"


def test_non_http_url_is_rejected_without_running(fake):
    f = fake()
    for url in ("file:///etc/passwd", "concat:a|b", "-i", "rtmp://x/y", ""):
        r = run(cand(url=url))
        assert r.status is ProbeStatus.UNKNOWN and r.reason == "unsupported_url"
    assert f.calls == []


# ---------------------------------------------------------------- argumente

def test_url_passed_unchanged_to_both_tools(fake):
    f = fake()
    run()
    for exe in (FFPROBE, FFMPEG):
        cmd = f.cmd(exe)
        assert cmd[cmd.index("-i") + 1] == URL


def test_referer_passed_to_both_tools(fake):
    f = fake()
    run()
    for exe in (FFPROBE, FFMPEG):
        cmd = f.cmd(exe)
        headers = cmd[cmd.index("-headers") + 1]
        assert headers == f"Referer: {REFERER}\r\n"
        assert cmd.index("-headers") < cmd.index("-i")


def test_no_headers_option_without_referer(fake):
    f = fake()
    run(cand(referer=""))
    for exe in (FFPROBE, FFMPEG):
        assert "-headers" not in f.cmd(exe)


def test_referer_control_characters_cannot_inject_headers(fake):
    f = fake()
    run(cand(referer="https://a.example/\r\nCookie: x=1"))
    headers = f.cmd(FFPROBE)[f.cmd(FFPROBE).index("-headers") + 1]
    assert headers.count("\r\n") == 1 and headers.endswith("\r\n")


def test_subprocess_never_uses_shell_and_gets_argument_list(fake):
    f = fake()
    run()
    assert len(f.calls) == 2
    for cmd, kwargs in f.calls:
        assert isinstance(cmd, list) and all(isinstance(a, str) for a in cmd)
        assert not kwargs.get("shell", False)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["capture_output"] is True


def test_probe_requests_json_with_format_and_streams(fake):
    f = fake()
    run()
    cmd = f.cmd(FFPROBE)
    assert cmd[cmd.index("-print_format") + 1] == "json"
    assert "-show_format" in cmd and "-show_streams" in cmd


def test_decode_is_limited_to_five_seconds_and_writes_nothing(fake):
    f = fake()
    run(sample_seconds=60)
    cmd = f.cmd(FFMPEG)
    assert cmd[cmd.index("-t") + 1] == "5"
    assert cmd[-3:] == ["-f", "null", "-"]
    assert "-xerror" in cmd


def test_shorter_sample_is_respected(fake):
    f = fake()
    run(sample_seconds=2)
    cmd = f.cmd(FFMPEG)
    assert cmd[cmd.index("-t") + 1] == "2"


def test_timeouts_are_separate_and_configurable(fake):
    f = fake()
    run(probe_timeout=3, decode_timeout=7)
    assert f.calls[0][0][0] == FFPROBE and f.calls[0][1]["timeout"] == 3
    assert f.calls[1][0][0] == FFMPEG and f.calls[1][1]["timeout"] == 7


def test_protocol_whitelist_blocks_local_files(fake):
    f = fake()
    run()
    for exe in (FFPROBE, FFMPEG):
        cmd = f.cmd(exe)
        allowed = cmd[cmd.index("-protocol_whitelist") + 1].split(",")
        assert "file" not in allowed and "http" in allowed and "https" in allowed


# ---------------------------------------------------------------- securitate

def test_candidate_is_not_modified(fake):
    c = cand()
    snapshot = tuple(c)
    fake()
    probe_candidate(c, ffprobe_path=FFPROBE, ffmpeg_path=FFMPEG)
    assert tuple(c) == snapshot
    assert c.url == URL and c.referer == REFERER


def test_result_and_log_do_not_expose_url_query_or_referer(fake, caplog):
    leak = f"Error opening {URL}: Server returned 403 (Referer: {REFERER}, token=SECRET123)"
    f = fake(probe=proc(1, "", leak))
    with caplog.at_level("DEBUG", logger=media_probe.log.name):
        r = run()
    flat = repr(r) + caplog.text
    assert "SECRET123" not in flat
    assert REFERER not in flat
    assert "token=" not in flat
    assert FFPROBE not in caplog.text
    assert "-headers" not in caplog.text
    assert f.calls


def test_decode_error_detail_is_redacted(fake):
    fake(decode=proc(1, "", f"[http @ 0x1] HTTP error 403 for {URL}"))
    r = run()
    assert "SECRET123" not in r.detail and "cdn.example.com" not in r.detail
    assert "HTTP error 403" in r.detail


def test_other_urls_in_error_text_lose_their_query(fake):
    other = "https://seg.example.net/a/seg1.ts?sig=ABCDEF&x=1"
    fake(decode=proc(1, "", f"Failed to open segment {other}"))
    r = run()
    assert "ABCDEF" not in r.detail and "?" not in r.detail
    assert "seg.example.net/a/seg1.ts" in r.detail


def test_token_separate_in_error_is_redacted(fake):
    fake(decode=proc(1, "", f"Authentication failed: token=xyz token=expired, connect to server"))
    r = run()
    assert "xyz" not in r.detail and "expired" not in r.detail
    # Detail includes exit code prefix and both redacted tokens
    assert "token=<redacted>" in r.detail


def test_ffmpeg_exit_zero_but_empty_output_returns_unknown(fake):
    """Exit code 0 with empty_output_stream → UNKNOWN, not VALID.

    When both tracks are mapped but FFmpeg cannot identify which one produced
    no data, the status must be UNKNOWN — not VIDEO_ONLY or AUDIO_ONLY.
    """
    fake(decode=proc(0, "", "empty_output_stream for all mapped streams"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.decode_ok is False
    assert r.reason == "no_decode_output"
    # FFprobe info is preserved
    assert r.has_video and r.has_audio


def test_http_403_in_ffmpeg_stage_returns_unknown(fake):
    """HTTP 403 during FFmpeg - UNKNOWN, not INVALID."""
    fake(decode=proc(1, "", "[http @ 0x1] HTTP error 403 Forbidden"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_http_404_in_ffmpeg_stage_returns_unknown(fake):
    """HTTP 404 during FFmpeg - UNKNOWN, not INVALID."""
    fake(decode=proc(1, "", "[http @ 0x1] HTTP error 404 Not Found"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_connection_refused_returns_unknown(fake):
    """Connection refused during FFmpeg - UNKNOWN."""
    fake(decode=proc(1, "", "[tcp @ 0x1] Connection refused"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_tls_error_returns_unknown(fake):
    """TLS/SSL error during FFmpeg → UNKNOWN."""
    # TLS handshake failure in stderr explicitly mentions "tls"
    fake(decode=proc(1, "", "tls handshake failed: certificate verify failed"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_invalid_url_without_hostname_returns_unknown(fake):
    """URL without hostname - UNKNOWN, ValueError not raised."""
    for url in ("http://", "https://", "htp://invalid", "", "://example.com"):
        r = run(cand(url=url))
        assert r.status is ProbeStatus.UNKNOWN
        assert r.reason == "unsupported_url"
        # Should not raise ValueError


def test_invalid_port_returns_unknown(fake):
    """URL with invalid port - UNKNOWN.

    urlparse.port property raises ValueError for non-numeric ports like '-1',
    and returns 0 for port '0' which fails the 1-65535 range check.
    Empty port suffix (":") is parsed as no port by Python's urlparse.
    """
    # Negative port causes ValueError from urlparse.port property
    r = run(cand(url="https://example.com:-1"))
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "invalid_port", "-1"

    # Port 0 fails the 1-65535 range check
    r = run(cand(url="https://example.com:0"))
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "invalid_port", "0"

    # Port 65536 exceeds max
    r = run(cand(url="https://example.com:65536"))
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "invalid_port", "65536"

    # Non-numeric port 'abc' - urlparse raises ValueError on .port access
    r = run(cand(url="https://example.com:abc"))
    assert r.status is ProbeStatus.UNKNOWN and r.reason == "invalid_port", "abc"

    # Empty port suffix "https://example.com:" -> urlparse gives port=None,
    # so it passes URL validation and proceeds to ffprobe.
    # In test context, ffprobe not found -> ffprobe_not_found (UNKNOWN)
    r = run(cand(url="https://example.com:"))
    assert r.status is ProbeStatus.UNKNOWN


def test_ipv6_malformed_url_returns_unknown(fake):
    """Malformed IPv6 URL - handled gracefully."""
    r = run(cand(url="https://[2001:db8::1?query=123#fr"))
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "unsupported_url"


def test_valueerror_from_urlparse_does_not_escape_probe_candidate(monkeypatch):
    """ValueError from urlparse in _probe() should return UNKNOWN, not escape."""
    def fake_urlparse(url):
        raise ValueError("fake parsing error")

    monkeypatch.setattr(media_probe, "urlparse", fake_urlparse)
    try:
        r = probe_candidate(cand())
    except ValueError:
        pytest.fail("ValueError escaped probe_candidate()")

    # Should return UNKNOWN, not raise
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "unsupported_url"


def test_video_decoded_audio_empty_not_valid(fake):
    """FFprobe sees both tracks; FFmpeg empty_output_stream → UNKNOWN, not VALID.

    We cannot identify which specific stream was empty without per-stream
    counters, so the result is UNKNOWN, not VIDEO_ONLY.
    """
    fake(decode=proc(0, "", "empty_output_stream for stream #1 (audio)"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.decode_ok is False
    assert r.reason == "no_decode_output"
    # FFprobe info preserved
    assert r.has_video and r.has_audio


def test_audio_decoded_video_empty_not_valid(fake):
    """FFprobe sees both tracks; FFmpeg empty_output_stream → UNKNOWN, not VALID.

    Which stream was empty cannot be determined → UNKNOWN.
    """
    fake(decode=proc(0, "", "empty_output_stream for stream #0 (video)"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.decode_ok is False
    assert r.reason == "no_decode_output"
    assert r.has_video and r.has_audio


def test_both_tracks_decoded_is_valid(fake):
    """Both video and audio decoded cleanly → VALID."""
    fake(decode=proc(0, "", ""))
    r = run()
    assert r.status is ProbeStatus.VALID
    assert r.decode_ok is True


def test_pista_lipsa_identificata_fara_ambiguitate(fake):
    """Single mapped stream (video-only) with empty_output_stream → UNKNOWN,
    not VIDEO_ONLY (there is no audio track to report)."""
    # Only video track; FFmpeg reports empty output for that single stream
    f = fake(probe=proc(0, probe_json(VIDEO)))
    f.decode = proc(0, "", "empty_output_stream detected")
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "no_decode_output"
    assert r.decode_ok is False


def test_pista_lipsa_neidentificabila_unknown(fake):
    """Both tracks mapped, empty_output_stream without which one → UNKNOWN."""
    fake(decode=proc(0, "", "empty_output_stream"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "no_decode_output"


def test_http_403_explicit_is_unknown(fake):
    """Explicit HTTP error 403 in stderr → UNKNOWN."""
    fake(decode=proc(1, "", "[http @ 0x1] HTTP error 403 Forbidden"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_http_403_followed_by_generic_line_is_unknown(fake):
    """HTTP error 403 followed by generic error line → UNKNOWN (network context found)."""
    fake(decode=proc(1, "", "[http @ 0x1] HTTP error 403\nServer not available"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_http_word_and_403_in_unrelated_contexts_not_network_error(fake):
    """'HTTP' appears once and '403' appears in an unrelated decode error → INVALID.

    The regex must NOT match across distant lines; the 403 here is a frame number
    not an HTTP status.
    """
    fake(decode=proc(1, "",
        "Failed to open stream for HTTP request\n"
        "error while decoding MB 403 of 2000, 15 errors"))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "decode_failed"


def test_ssl_routines_error_is_unknown(fake):
    """SSL routines error → UNKNOWN."""
    fake(decode=proc(1, "", "SSL routines: ssl handshake failed"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_ssl_certificate_error_is_unknown(fake):
    """SSL certificate verify failed → UNKNOWN."""
    fake(decode=proc(1, "", "SSL certificate verify failed: self-signed cert"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_ffmpeg_nonzero_exit_with_empty_output_stream_is_unknown(fake):
    """FFmpeg exits non-zero and stderr contains empty_output_stream.

    This must produce UNKNOWN / no_decode_output / decode_ok=False,
    with FFprobe info preserved — not INVALID and not network_error.
    """
    fake(decode=proc(1, "", "empty_output_stream: no data produced for stream 1"))
    r = run()
    # All three values explicitly checked
    assert r.status is ProbeStatus.UNKNOWN, f"expected UNKNOWN, got {r.status}"
    assert r.reason == "no_decode_output", f"expected no_decode_output, got {r.reason}"
    assert r.decode_ok is False, f"expected decode_ok=False, got {r.decode_ok}"
    # FFprobe info preserved
    assert r.has_video and r.has_audio



def test_http_403_with_generic_trailing_line_is_unknown(fake):
    """HTTP 403 in stderr followed by a generic error line → UNKNOWN."""
    fake(decode=proc(1, "", "HTTP 403 Forbidden\nError opening input stream"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_http_404_with_generic_trailing_line_is_unknown(fake):
    """HTTP 404 in stderr followed by a generic error line → UNKNOWN."""
    fake(decode=proc(1, "", "Server returned 404\nFailed to read header"))
    r = run()
    assert r.status is ProbeStatus.UNKNOWN
    assert r.reason == "network_error"


def test_number_403_in_unrelated_message_is_not_network_error(fake):
    """The digits '403' in a non-HTTP context should not trigger network_error."""
    # 403 appears as a size/frame number, not an HTTP status
    fake(decode=proc(1, "", "error while decoding MB 403 of 2000, 15 errors"))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "decode_failed"


def test_real_decode_error_remains_invalid(fake):
    """A genuine decode error (corrupt frame) remains INVALID."""
    fake(decode=proc(1, "", "[h264 @ 0x1] Invalid data found when processing input"))
    r = run()
    assert r.status is ProbeStatus.INVALID
    assert r.reason == "decode_failed"


def test_result_is_immutable_dataclass(fake):
    fake()
    r = run()
    assert isinstance(r, MediaProbeResult)
    with pytest.raises(Exception):
        r.status = ProbeStatus.INVALID


# ---------------------------------------------------------------- executabile

def test_resolve_ffprobe_priority(monkeypatch, tmp_path):
    fallback = tmp_path / "ffprobe.exe"
    fallback.write_text("")
    monkeypatch.setattr(media_probe, "FFPROBE_FALLBACK", str(fallback))
    monkeypatch.setattr(media_probe.shutil, "which", lambda n: "/usr/bin/" + n)

    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    assert resolve_ffprobe() == str(fallback)
    monkeypatch.setenv("FFPROBE_PATH", "/env/ffprobe")
    assert resolve_ffprobe() == "/env/ffprobe"
    assert resolve_ffprobe("/explicit/ffprobe") == "/explicit/ffprobe"


def test_resolve_ffprobe_falls_back_to_path_then_none(monkeypatch):
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setattr(media_probe, "FFPROBE_FALLBACK", "/nonexistent/ffprobe.exe")
    monkeypatch.setattr(media_probe.shutil, "which", lambda n: "/usr/bin/" + n)
    assert resolve_ffprobe() == "/usr/bin/ffprobe"
    monkeypatch.setattr(media_probe.shutil, "which", lambda n: None)
    assert resolve_ffprobe() is None


def test_resolve_ffmpeg_priority(monkeypatch, tmp_path):
    probe = tmp_path / "ffprobe.exe"
    beside = tmp_path / "ffmpeg.exe"
    probe.write_text("")
    beside.write_text("")
    monkeypatch.setattr(media_probe.shutil, "which", lambda n: "/usr/bin/" + n)

    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    assert resolve_ffmpeg(ffprobe=str(probe)) == str(beside)
    beside.unlink()
    assert resolve_ffmpeg(ffprobe=str(probe)) == "/usr/bin/ffmpeg"
    monkeypatch.setenv("FFMPEG_PATH", "/env/ffmpeg")
    assert resolve_ffmpeg(ffprobe=str(probe)) == "/env/ffmpeg"
    assert resolve_ffmpeg("/explicit/ffmpeg", ffprobe=str(probe)) == "/explicit/ffmpeg"


def test_resolve_ffmpeg_none_when_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setattr(media_probe.shutil, "which", lambda n: None)
    assert resolve_ffmpeg(ffprobe=str(tmp_path / "ffprobe.exe")) is None
