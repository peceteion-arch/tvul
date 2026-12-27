"""Verificarea streamurilor HLS fără Chrome: manifest -> variantă -> segment.

Rulează în thread-uri; nu folosește Tkinter și nici Playwright. Rezultatele
ajung în UI prin coada de evenimente (Kind.RECHECK_PROGRESS / RECHECK_DONE).
"""

from __future__ import annotations

import ipaddress
import queue
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import certifi

from .catalog.entries import ST_BLOCKED, ST_DEAD, ST_DECOY, ST_ERROR, ST_OK
from .config import DECOY_MARKERS
from .models import Event, Kind
from .util import is_http_url

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
SEGMENT_PROBE_BYTES = 4096
MAX_PLAYLIST_DEPTH = 3


@dataclass(frozen=True)
class CheckResult:
    status: str
    detail: str = ""
    ms: int = 0


class _HttpOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Nu urmează redirecturi către scheme care nu sunt http(s) (ftp:, file:)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not is_http_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect către schemă nepermisă", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener() -> urllib.request.OpenerDirector:
    """Opener cu bundle-ul CA din `certifi`.

    `create_default_context` păstrează active verificarea certificatului
    (CERT_REQUIRED) și a hostname-ului.
    """
    context = ssl.create_default_context(cafile=certifi.where())
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _HttpOnlyRedirect
    )


_OPENER = _build_opener()


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


def _is_private_target(host: str) -> bool:
    """True pentru localhost / IP-uri private, loopback, link-local (protecție SSRF)."""
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        return False  # nume de domeniu: nu rezolvăm DNS aici
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def _fetch(url: str, referer: str, timeout: float, limit: int, byte_range: bool = False) -> bytes:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
        origin = _origin(referer)
        if origin:
            headers["Origin"] = origin
    if byte_range:
        headers["Range"] = f"bytes=0-{limit - 1}"

    request = urllib.request.Request(url, headers=headers)
    with _OPENER.open(request, timeout=timeout) as response:
        return response.read(limit)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").lstrip("\ufeff")


def _first_uri(text: str, after_tag: str | None = None) -> str:
    """Prima linie URI; dacă `after_tag` e dat, prima linie URI de după tagul respectiv."""
    lines = [line.strip() for line in text.splitlines()]
    start = 0
    if after_tag:
        for index, line in enumerate(lines):
            if line.startswith(after_tag):
                start = index + 1
                break
    for line in lines[start:]:
        if line and not line.startswith("#"):
            return line
    return ""


def _uris(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]


def check_stream(url: str, referer: str = "", timeout: float = 10.0) -> CheckResult:
    """Verifică un stream HLS. Nu ridică excepții: orice problemă devine un rezultat."""
    started = time.monotonic()

    def done(status: str, detail: str = "") -> CheckResult:
        return CheckResult(status, detail, int((time.monotonic() - started) * 1000))

    if not is_http_url(url):
        return done(ST_DEAD, "URL invalid")

    base_host = urlparse(url).hostname or ""
    current = url
    label = ""

    try:
        for _depth in range(MAX_PLAYLIST_DEPTH):
            body = _decode(_fetch(current, referer, timeout, MAX_MANIFEST_BYTES))
            lowered = body.lower()

            if body.lstrip().startswith("<MPD") or "<mpd" in lowered[:500]:
                return done(ST_OK, "manifest DASH (segmentele nu se verifică)")

            if not body.lstrip().startswith("#EXTM3U"):
                return done(ST_DEAD, "răspunsul nu este playlist HLS")

            if any(marker in lowered for marker in DECOY_MARKERS):
                return done(ST_DECOY, "manifest momeală (segmente tiktokcdn)")

            if "#EXT-X-STREAM-INF" in body:
                variant = _first_uri(body, "#EXT-X-STREAM-INF")
                if not variant:
                    return done(ST_DEAD, "master playlist fără variante")
                current = urljoin(current, variant)
                label = "variantă"
                if not _safe_subrequest(current, base_host):
                    return done(ST_DEAD, "variantă către adresă internă (ignorată)")
                continue

            segments = _uris(body)
            if not segments:
                return done(ST_DEAD, "playlist fără segmente")

            segment_url = urljoin(current, segments[-1])  # cel mai recent segment
            if any(marker in segment_url.lower() for marker in DECOY_MARKERS):
                return done(ST_DECOY, "segmente pe tiktokcdn")
            if not _safe_subrequest(segment_url, base_host):
                return done(ST_DEAD, "segment către adresă internă (ignorat)")

            payload = _fetch(segment_url, referer, timeout, SEGMENT_PROBE_BYTES, byte_range=True)
            if not payload:
                return done(ST_DEAD, "segment gol")

            extra = f", {label}" if label else ""
            return done(ST_OK, f"{len(segments)} segmente{extra}, segment {len(payload)} B")

        return done(ST_DEAD, "prea multe niveluri de playlist")

    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return done(ST_BLOCKED, f"HTTP {exc.code} (token/referer/IP)")
        return done(ST_DEAD, f"HTTP {exc.code}")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return done(ST_ERROR, f"rețea: {reason}")
    except Exception as exc:  # noqa: BLE001 - un stream defect nu trebuie să oprească restul
        return done(ST_ERROR, f"eroare: {exc}")


def _safe_subrequest(url: str, manifest_host: str) -> bool:
    host = urlparse(url).hostname or ""
    return bool(host) and (host == manifest_host or not _is_private_target(host))


# ------------------------------------------------------------
# Rulare în paralel
# ------------------------------------------------------------

@dataclass(frozen=True)
class CheckItem:
    key: str
    url: str
    referer: str = ""


class RecheckJob:
    """Verifică mai multe streamuri în paralel, într-un thread propriu."""

    def __init__(
        self,
        items: list[CheckItem],
        events: "queue.Queue[Event]",
        workers: int = 12,
        timeout: float = 10.0,
    ) -> None:
        self.items = items
        self._events = events
        self._workers = max(1, workers)
        self._timeout = timeout
        self._cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, name="recheck", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def is_running(self) -> bool:
        return self._thread.is_alive()

    def _check_one(self, item: CheckItem) -> tuple[CheckItem, CheckResult]:
        if self._cancel.is_set():
            return item, CheckResult(ST_ERROR, "anulat")
        return item, check_stream(item.url, item.referer, self._timeout)

    def _run(self) -> None:
        total = len(self.items)
        counts: dict[str, int] = {}
        finished = 0
        cancelled = False

        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            futures = [pool.submit(self._check_one, item) for item in self.items]
            for future in as_completed(futures):
                item, result = future.result()
                if self._cancel.is_set() and result.detail == "anulat":
                    cancelled = True
                    continue  # nu scriem rezultate false pentru ce n-a rulat
                finished += 1
                counts[result.status] = counts.get(result.status, 0) + 1
                self._events.put(
                    Event(Kind.RECHECK_PROGRESS, data=(item.key, result, finished, total))
                )

        self._events.put(
            Event(Kind.RECHECK_DONE, data={"total": total, "done": finished,
                                           "counts": counts, "cancelled": cancelled})
        )