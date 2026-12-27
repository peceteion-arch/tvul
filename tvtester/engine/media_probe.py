"""Verificarea unui `StreamCandidate`: este media reală?

Serviciu izolat, fără dependențe de UI, browser sau CDP. Etape:

1. FFprobe identifică pistele (audio/video), codecurile, rezoluția și formatul.
   Exit code 0 nu e suficient: trebuie să existe cel puțin o pistă audio/video.
2. FFmpeg decodează cel mult 10 secunde, doar dacă FFprobe a găsit piste.
   Ieșirea este `framecrc` pe stdout (nimic nu se scrie pe disc): o linie pentru
   fiecare cadru produs, cu indexul pistei. Exit code 0 nu e suficient: fiecare
   pistă mapată trebuie să producă cel puțin un cadru.

Funcția `probe_candidate` e sincronă și blochează cât durează subprocesele
(limitate de timeout-uri); se apelează dintr-un worker, nu din thread-ul UI.
Nu modifică candidatul, catalogul sau `streams.json`.

Securitate: URL-ul și Referer-ul se transmit doar ca argumente separate către
`subprocess.run` (fără shell). Nici comanda, nici URL-ul complet, nici
antetele nu apar în logare sau în motivul eșecului.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import ALLOWED_SCHEMES
from ..models import StreamCandidate
from .candidates import _clean

log = logging.getLogger(__name__)

FFPROBE_ENV = "FFPROBE_PATH"
FFMPEG_ENV = "FFMPEG_PATH"
FFPROBE_FALLBACK = r"C:\ffmpeg\bin\ffprobe.exe"

DEFAULT_PROBE_TIMEOUT_S = 15.0
DEFAULT_DECODE_TIMEOUT_S = 20.0
MAX_SAMPLE_SECONDS = 10.0

# Protocoalele permise pentru intrare și pentru segmentele referite de manifest
# (blochează `file:`, `concat:` etc. dintr-un manifest primit de pe web).
_PROTOCOL_WHITELIST = "http,https,tcp,tls,crypto,data"

# Antetul `framecrc` (`#media_type 0: video`) și liniile de cadre
# (`stream, dts, pts, durată, mărime, crc[, date suplimentare]`).
_MEDIA_TYPE_RE = re.compile(r"#media_type\s+(\d+)\s*:\s*(\w+)")
_FRAME_RE = re.compile(
    r"\s*(\d+),\s*-?\d+,\s*-?\d+,\s*-?\d+,\s*(\d+),\s*0x[0-9a-fA-F]+"
)

_DETAIL_MAX = 200
SNIFF_TIMEOUT_S = 8.0
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_SENSITIVE_HEADER_RE = re.compile(
    r"(referer|authorization|cookie|set-cookie)\s*:\s*[^\r\n]*", re.IGNORECASE
)
_SENSITIVE_VAL_RE = re.compile(
    r"\b(token|sig|signature|authorization|cookie)(\s*[:=]\s*)[^\s&\r\n,]+", re.IGNORECASE
)


class ProbeStatus(str, Enum):
    VALID = "VALID"            # decodare reușită, pistă video ȘI audio
    VIDEO_ONLY = "VIDEO_ONLY"  # video decodabil, fără pistă audio
    AUDIO_ONLY = "AUDIO_ONLY"  # audio decodabil, fără pistă video
    INVALID = "INVALID"        # sursa e identificată, dar nu poate fi decodată
    UNKNOWN = "UNKNOWN"        # rezultat nedeterminabil (executabil lipsă, timeout etc.)


@dataclass(frozen=True)
class MediaProbeResult:
    status: ProbeStatus
    has_video: bool = False
    has_audio: bool = False
    width: int = 0
    height: int = 0
    video_codecs: tuple[str, ...] = ()
    audio_codecs: tuple[str, ...] = ()
    format_name: str = ""
    duration: float | None = None
    decode_ok: bool | None = None  # None = decodarea nu a fost încercată
    reason: str = ""               # cod scurt al eșecului ("" la succes)
    detail: str = ""               # context scurt, curățat de URL/antete


# ---------------------------------------------------------------- executabile

def _exe_beside(ffprobe: Path, name: str) -> Path:
    """`ffmpeg` din același director cu `ffprobe`, păstrând extensia (.exe)."""
    return ffprobe.with_name(name + ffprobe.suffix)


def resolve_ffprobe(explicit: str | os.PathLike[str] | None = None) -> str | None:
    """Cale explicită > FFPROBE_PATH > fallback Windows (dacă există) > PATH."""
    if explicit:
        return str(explicit)
    env = os.environ.get(FFPROBE_ENV, "").strip()
    if env:
        return env
    if Path(FFPROBE_FALLBACK).is_file():
        return FFPROBE_FALLBACK
    return shutil.which("ffprobe")


def resolve_ffmpeg(explicit: str | os.PathLike[str] | None = None,
                   ffprobe: str | None = None) -> str | None:
    """Cale explicită > FFMPEG_PATH > același director cu FFprobe > PATH."""
    if explicit:
        return str(explicit)
    env = os.environ.get(FFMPEG_ENV, "").strip()
    if env:
        return env
    if ffprobe:
        beside = _exe_beside(Path(ffprobe), "ffmpeg")
        if beside.is_file():
            return str(beside)
    return shutil.which("ffmpeg")


# ---------------------------------------------------------------- redactare

def _safe_url(url: str) -> str:
    """scheme://host/path, fără query, fragment sau credențiale."""
    try:
        p = urlparse(url)
        # Port access can raise ValueError for malformed ports like -1
        port = p.port
        host = p.hostname or ""
        if port:
            host = f"{host}:{port}"
        path = p.path or ""
        return f"{p.scheme}://{host}{path}" if p.scheme and host else "<url>"
    except (ValueError, AttributeError):
        return "<url>"


def _redact(text: str, url: str, referer: str) -> str:
    """Scoate URL-uri, Referer, query-uri sensibile și valori critice"""
    out = text or ""
    for secret in (url, referer):
        if secret:
            out = out.replace(secret, "<redacted>")
    out = _URL_RE.sub(lambda m: _safe_url(m.group(0)), out)
    out = _SENSITIVE_HEADER_RE.sub(lambda m: f"{m.group(1)}: <redacted>", out)
    out = _SENSITIVE_VAL_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", out)
    return out


def _last_line(text: str, url: str, referer: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    return _redact(lines[-1], url, referer)[:_DETAIL_MAX]


# ---------------------------------------------------------------- comenzi

def is_hls_playlist(head: bytes) -> bool:
    """Decide după conținut; extensia și Content-Type pot minți (`.htm`, `text/html`)."""
    return head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"#EXTM3U")


def _read_head(url: str, referer: str, timeout: float = SNIFF_TIMEOUT_S) -> bytes:
    """Primii octeți ai resursei; `b""` dacă nu pot fi citiți (FFprobe decide atunci)."""
    if not url.lower().startswith(("http://", "https://")):
        return b""
    headers = {"User-Agent": "Lavf"}  # ca FFmpeg
    if referer:
        headers["Referer"] = referer
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=timeout
        ) as response:
            return response.read(64)
    except Exception:  # noqa: BLE001 - detecția nu are voie să strice verificarea
        return b""


def _hls_args(ffprobe: str, run) -> list[str]:
    """Forțează demuxerul HLS și acceptă segmente cu orice extensie (ex. `.html`).

    `extension_picky` există doar în FFmpeg nou; o opțiune necunoscută e eroare.
    Protocoalele rămân limitate de `-protocol_whitelist`.
    """
    args = ["-f", "hls", "-allowed_extensions", "ALL"]
    try:
        help_text = run([ffprobe, "-hide_banner", "-h", "demuxer=hls"], 5).stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return args
    if "extension_picky" in help_text:
        args += ["-extension_picky", "0"]
    return args


def _http_args(referer: str) -> list[str]:
    args = ["-protocol_whitelist", _PROTOCOL_WHITELIST]
    if referer:
        args += ["-headers", f"Referer: {referer}\r\n"]
    return args


def _ffprobe_cmd(exe: str, url: str, referer: str, input_args=()) -> list[str]:
    return [exe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams",
            *_http_args(referer), *input_args, "-i", url]


def _ffmpeg_cmd(exe: str, url: str, referer: str, has_video: bool, has_audio: bool,
                sample_s: float, input_args=()) -> list[str]:
    # `-v error`: stderr conține numai erori; statisticile vin separat, pe stdout.
    cmd = [exe, "-hide_banner", "-nostdin", "-v", "error", "-xerror",
           *_http_args(referer), *input_args, "-i", url]
    if has_video:
        cmd += ["-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    cmd += ["-t", f"{sample_s:g}"]
    # Encoderele implicite ale muxerului `null`: cadrele video nu se convertesc.
    if has_video:
        cmd += ["-c:v", "wrapped_avframe"]
    if has_audio:
        cmd += ["-c:a", "pcm_s16le"]
    cmd += ["-f", "framecrc", "-"]
    return cmd


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Rulează fără shell, fără stdin, fără fereastră de consolă. La timeout,
    `subprocess.run` termină procesul înainte să ridice `TimeoutExpired`."""
    kwargs: dict[str, Any] = {
        "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
        "stdin": subprocess.DEVNULL, "timeout": timeout, "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)


_HTTP_STATUS_RE = re.compile(
    # Explicit local patterns: "HTTP error 403", "HTTP 403", "Server returned 403",
    # "status code 404", etc.
    r"(?:http\s*(?:error\s*)?|server\s+(?:returned|sent|response)\s*|status\s*(?:code\s*)?)"
    r"\s*[:\s]?\s*"
    r"(401|403|404|410|418|429|500|501|502|503|504|505)\b",
    re.IGNORECASE,
)

def _is_network_error(full_stderr: str, url: str) -> bool:
    """Detect network-level errors (HTTP status, TLS/SSL, timeout) in full stderr.

    Uses local explicit patterns only — a bare number 403 in an unrelated
    decode message will not trigger this.
    """
    text = full_stderr or ""

    # --- Explicit HTTP status in a local context (same phrase) ---
    if _HTTP_STATUS_RE.search(text):
        return True

    # --- Connection / TLS / SSL / timeout patterns ---
    for q in ("connection refused", "con refused", "connect failed",
              "timed out", "timeout", "read error", "temporary failure",
              "certificate verify failed", "tls handshake", "tlsv1",
              "could not connect",
              # SSL/TCrypt explicit patterns
              "ssl routines", "ssl handshake", "ssl error",
              "tls error", "tls error code", "ssl certificate",
              "openssl"):
        if q in text.lower():
            return True
    return False


# ---------------------------------------------------------------- parsare

def _parse_probe(raw: str) -> dict[str, Any] | None:
    """Extrage pistele și formatul din JSON-ul FFprobe; None dacă JSON-ul e invalid."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    streams = data.get("streams")
    if streams is None:
        streams = []
    if not isinstance(streams, list):
        return None

    video: list[dict[str, Any]] = []
    audio: list[dict[str, Any]] = []
    for s in streams:
        if not isinstance(s, dict):
            continue
        kind = s.get("codec_type")
        if kind == "video":
            disposition = s.get("disposition")
            if isinstance(disposition, dict) and disposition.get("attached_pic"):
                continue  # coperta albumului nu e pistă video
            video.append(s)
        elif kind == "audio":
            audio.append(s)

    width = height = 0
    if video:
        width = _as_int(video[0].get("width"))
        height = _as_int(video[0].get("height"))

    fmt = data.get("format")
    fmt = fmt if isinstance(fmt, dict) else {}
    duration: float | None
    try:
        duration = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None

    return {
        "has_video": bool(video), "has_audio": bool(audio),
        "width": width, "height": height,
        "video_codecs": tuple(str(s.get("codec_name") or "") for s in video if s.get("codec_name")),
        "audio_codecs": tuple(str(s.get("codec_name") or "") for s in audio if s.get("codec_name")),
        "format_name": str(fmt.get("format_name") or ""),
        "duration": duration,
    }


def _as_int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _count_output_frames(raw: str) -> dict[str, int]:
    """Cadrele nevide produse de FFmpeg, pe tip de pistă (`video`, `audio`).

    Pentru audio, o linie este un cadru PCM (un bloc de samples). Liniile fără
    antet `#media_type` sau neconforme nu se numără.
    """
    kinds: dict[str, str] = {}
    counts = {"video": 0, "audio": 0}
    for line in (raw or "").splitlines():
        header = _MEDIA_TYPE_RE.match(line)
        if header:
            kinds[header.group(1)] = header.group(2)
            continue
        frame = _FRAME_RE.match(line)
        if frame and int(frame.group(2)) > 0:
            kind = kinds.get(frame.group(1))
            if kind in counts:
                counts[kind] += 1
    return counts


# ---------------------------------------------------------------- serviciu

def probe_candidate(
    candidate: StreamCandidate,
    *,
    ffprobe_path: str | os.PathLike[str] | None = None,
    ffmpeg_path: str | os.PathLike[str] | None = None,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_S,
    decode_timeout: float = DEFAULT_DECODE_TIMEOUT_S,
    sample_seconds: float = MAX_SAMPLE_SECONDS,
    runner=None,
) -> MediaProbeResult:
    """Verifică dacă `candidate` este media reală (FFprobe, apoi FFmpeg).

    Nu ridică excepții pentru erori de execuție: le raportează ca `UNKNOWN`.
    """
    result = _probe(candidate, ffprobe_path, ffmpeg_path, probe_timeout,
                    decode_timeout, sample_seconds, runner or _run)
    log.debug("media_probe %s -> %s%s", _safe_url(candidate.url), result.status.value,
              f" ({result.reason})" if result.reason else "")
    return result


def _probe(candidate: StreamCandidate, ffprobe_path, ffmpeg_path, probe_timeout: float,
           decode_timeout: float, sample_seconds: float, run) -> MediaProbeResult:
    url = candidate.url or ""
    referer = _clean(candidate.referer or "")

    try:
        parsed = urlparse(url)
    except ValueError:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="unsupported_url")

    # Validate URL before running executables
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="unsupported_url")
    if not parsed.hostname:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="unsupported_url")
    # Validate port if present - parsed.port property can raise ValueError
    # for malformed port values (e.g., negative numbers)
    try:
        port = parsed.port
        if port is not None:
            if not (1 <= port <= 65535):
                return MediaProbeResult(ProbeStatus.UNKNOWN, reason="invalid_port")
    except (ValueError, TypeError):
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="invalid_port")

    # ---- etapa 1: FFprobe
    ffprobe = resolve_ffprobe(ffprobe_path)
    if not ffprobe:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffprobe_not_found")
    input_args = _hls_args(ffprobe, run) if is_hls_playlist(_read_head(url, referer)) else []
    try:
        proc = run(_ffprobe_cmd(ffprobe, url, referer, input_args), probe_timeout)
    except subprocess.TimeoutExpired:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffprobe_timeout")
    except FileNotFoundError:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffprobe_not_found")
    except OSError:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffprobe_error")

    if proc.returncode != 0:
        return MediaProbeResult(
            ProbeStatus.UNKNOWN, reason="ffprobe_failed",
            detail=f"exit {proc.returncode}: {_last_line(proc.stderr, url, referer)}".rstrip(": "),
        )

    info = _parse_probe(proc.stdout)
    if info is None:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffprobe_invalid_json")

    has_video, has_audio = info["has_video"], info["has_audio"]
    if not (has_video or has_audio):
        return MediaProbeResult(ProbeStatus.INVALID, reason="no_media_tracks", **info)

    # ---- etapa 2: FFmpeg
    ffmpeg = resolve_ffmpeg(ffmpeg_path, ffprobe)
    if not ffmpeg:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffmpeg_not_found", **info)
    sample_s = min(max(float(sample_seconds), 0.1), MAX_SAMPLE_SECONDS)
    try:
        dec = run(_ffmpeg_cmd(ffmpeg, url, referer, has_video, has_audio, sample_s, input_args),
                   decode_timeout)
    except subprocess.TimeoutExpired:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffmpeg_timeout", **info)
    except FileNotFoundError:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffmpeg_not_found", **info)
    except OSError:
        return MediaProbeResult(ProbeStatus.UNKNOWN, reason="ffmpeg_error", **info)

    full_stderr = dec.stderr or ""
    err = _last_line(full_stderr, url, referer)
    if dec.returncode != 0:
        detail = f"exit {dec.returncode}: {err}".rstrip(": ")
        # HTTP/network errors produce UNKNOWN, actual decode errors produce INVALID
        # Analyze the full stderr text, not just the last line
        if _is_network_error(full_stderr, url):
            return MediaProbeResult(ProbeStatus.UNKNOWN, reason="network_error",
                                    detail=detail, **info)
        return MediaProbeResult(ProbeStatus.INVALID, decode_ok=False,
                                reason="decode_failed", detail=detail, **info)
    # --- Exit code 0: nu dovedește nici absența erorilor, nici producția ---
    if err:
        if _is_network_error(full_stderr, url):
            return MediaProbeResult(ProbeStatus.UNKNOWN, reason="network_error",
                                    detail=err, **info)
        # Real decoding errors in stderr (exit 0 but errors logged)
        return MediaProbeResult(ProbeStatus.INVALID, decode_ok=False,
                                reason="decode_errors", detail=err, **info)

    frames = _count_output_frames(dec.stdout)
    mapped = [kind for kind, present in (("video", has_video), ("audio", has_audio)) if present]
    if not all(frames[kind] > 0 for kind in mapped):
        produced = ", ".join(f"{kind}={frames[kind]}" for kind in mapped)
        return MediaProbeResult(ProbeStatus.UNKNOWN, decode_ok=False, reason="no_decode_output",
                                detail=f"cadre produse: {produced}", **info)

    if has_video and has_audio:
        status = ProbeStatus.VALID
    elif has_video:
        status = ProbeStatus.VIDEO_ONLY
    else:
        status = ProbeStatus.AUDIO_ONLY
    return MediaProbeResult(status, decode_ok=True, **info)
