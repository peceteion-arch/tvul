"""Playlist HLS recunoscut după conținut (.htm / text/html) și Referer capturat."""

import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tvtester.engine import media_probe
from tvtester.engine.capture import Capture
from tvtester.engine.media_probe import ProbeStatus, is_hls_playlist, probe_candidate
from tvtester.models import StreamCandidate

REFERER = "https://page.example/"
STREAMS = '{"streams":[{"codec_type":"video","codec_name":"h264"}],"format":{"format_name":"hls"}}'


# Ieșire `framecrc` cu un cadru video, cum o produce FFmpeg la o decodare reușită.
FRAMECRC = "#media_type 0: video\n0,          0,          0,        1,    28800, 0x00000001\n"


def commands(monkeypatch, tmp_path, referer, head):
    """Rulează probe_candidate cu procese false; întoarce (cmd ffprobe, cmd ffmpeg)."""
    exe = tmp_path / "ff"
    exe.write_text("")
    exe.chmod(0o755)
    monkeypatch.setattr(media_probe, "_read_head", lambda url, ref: head)
    monkeypatch.setattr(media_probe, "resolve_ffprobe", lambda p: "ffprobe")
    monkeypatch.setattr(media_probe, "resolve_ffmpeg", lambda p, q: "ffmpeg")
    seen = []

    def run(cmd, timeout):
        seen.append(cmd)
        out = "extension_picky" if "-h" in cmd else (STREAMS if cmd[0] == "ffprobe" else FRAMECRC)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    capture = Capture()
    capture._on_cdp_meta({"url": "https://cdn.example/x.htm", "referer": referer, "status": 200,
                         "method": "GET", "content_type": "text/html", "resource_type": "xhr"})
    result = probe_candidate(capture.candidates[0], runner=run)
    assert result.status is ProbeStatus.VIDEO_ONLY
    return [c for c in seen if "-h" not in c]


def test_captured_referer_reaches_ffprobe_and_ffmpeg(monkeypatch, tmp_path):
    for cmd in commands(monkeypatch, tmp_path, REFERER, b"#EXTM3U\n"):
        assert cmd[cmd.index("-headers") + 1] == f"Referer: {REFERER}\r\n"
        assert cmd[cmd.index("-f") + 1] == "hls"
        assert cmd.index("-f") < cmd.index("-i")
        assert "Origin" not in " ".join(cmd)


def test_missing_referer_is_not_invented(monkeypatch, tmp_path):
    for cmd in commands(monkeypatch, tmp_path, "", b"#EXTM3U\n"):
        assert "-headers" not in cmd


def test_binary_segment_is_not_a_playlist(monkeypatch, tmp_path):
    segment = b"G@\x11\x1b" + b"\0" * 60
    assert not is_hls_playlist(segment)
    assert not is_hls_playlist(b"<!DOCTYPE html>")
    assert is_hls_playlist(b"\xef\xbb\xbf#EXTM3U\r\n")
    for cmd in commands(monkeypatch, tmp_path, REFERER, segment):
        assert "-allowed_extensions" not in cmd


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                    reason="necesită FFmpeg și FFprobe reale")
def test_real_ffmpeg_decodes_htm_playlist_with_html_segments(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    made = subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25", "-t", "8",
         "-c:v", "mpeg2video", "-f", "mpegts", str(tmp_path / "s0.html")],
        capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("acest FFmpeg nu poate genera streamul de test")
    (tmp_path / "p.htm").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:8\n#EXTINF:8.0,\ns0.html\n#EXT-X-ENDLIST\n")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.rsplit("/", 1)[1]
            requests.append((name, self.headers.get("Referer"), self.headers.get("Origin")))
            if self.headers.get("Referer") != REFERER:
                self.send_error(403)
                return
            body = (tmp_path / name).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=UTF-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/d/p.htm"
        result = probe_candidate(StreamCandidate(url, REFERER, "GET", 200, "text/html", "xhr"))
    finally:
        server.shutdown()
        server.server_close()
    assert result.status is ProbeStatus.VIDEO_ONLY and result.decode_ok
    assert {r[1] for r in requests} == {REFERER} and {r[2] for r in requests} == {None}
    assert "s0.html" in {r[0] for r in requests}
