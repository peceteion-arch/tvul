"""Verificarea în fundal a candidaților deja colectați de o captură.

`probe_candidate` blochează (FFprobe/FFmpeg), deci rulează într-un pool de
thread-uri, niciodată pe thread-ul UI, în event loop sau în callback-urile CDP.
Numărul verificărilor e limitat, iar `close()` oprește și subprocesele pornite.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Iterable

from ..config import (
    MANIFEST_RE,
    MAX_PENDING_PROBES,
    MAX_PROBES_PER_CAPTURE,
    PROBE_WORKERS,
    SEGMENT_RE,
)
from ..models import StreamCandidate
from .media_probe import MediaProbeResult, ProbeStatus, probe_candidate

# Extensia de pagini care, servită ca HTML printr-o cerere XHR/FETCH/DOCUMENT, poate fi
# de fapt un playlist HLS (cas DIGI SPORT 1). Nu toate URL-urile .html sunt manifeste.
_HTML_PAGE_RE = re.compile(r"\.htm$", re.IGNORECASE)
_MANIFEST_RESOURCE_TYPES = frozenset({"xhr", "fetch", "document"})


@dataclass(frozen=True)
class VerifiedCandidate:
    """Candidatul original (neschimbat) împreună cu rezultatul verificării."""

    candidate: StreamCandidate
    result: MediaProbeResult


def probe_priority(candidate: StreamCandidate) -> int:
    """0 = manifest HLS/DASH (inclusiv pagini .htm servite ca HTML prin XHR/FETCH/DOCUMENT),
    1 = altceva (pagină/XHR/media), 2 = segment."""
    path = candidate.url.split("?", 1)[0]
    content_type = candidate.content_type.lower()
    if MANIFEST_RE.search(path) or "mpegurl" in content_type or "dash+xml" in content_type:
        return 0
    if _HTML_PAGE_RE.search(path) and "html" in content_type and \
            candidate.resource_type.lower() in _MANIFEST_RESOURCE_TYPES:
        return 0
    return 2 if SEGMENT_RE.search(path) else 1


def _not_verified(candidate: StreamCandidate, reason: str) -> "Future[VerifiedCandidate]":
    future: "Future[VerifiedCandidate]" = Future()
    future.set_result(
        VerifiedCandidate(candidate, MediaProbeResult(ProbeStatus.UNKNOWN, reason=reason))
    )
    return future


class VerificationService:
    """Verificările unei sesiuni de browser: pool, limite și subprocesele active."""

    def __init__(
        self,
        workers: int = PROBE_WORKERS,
        max_per_capture: int = MAX_PROBES_PER_CAPTURE,
        max_pending: int = MAX_PENDING_PROBES,
    ) -> None:
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="media-probe")
        self._max_per_capture = max_per_capture
        self._max_pending = max_pending
        self._lock = threading.RLock()
        self._pending = 0
        self._processes: set[subprocess.Popen] = set()
        self._closed = False

    def submit(
        self, candidates: Iterable[StreamCandidate]
    ) -> dict[str, "Future[VerifiedCandidate]"]:
        """Returnează imediat {url: Future} pentru candidații unei capturi.

        Regula limitei: manifeste, apoi restul, apoi segmente; la prioritate egală
        cel mai recent întâi. Cei peste limită nu se pierd: primesc `UNKNOWN` cu
        motivul `not_scheduled_limit` / `not_scheduled_queue_full` / `cancelled`.
        """
        unique: dict[str, StreamCandidate] = {}
        for candidate in candidates:
            unique.setdefault(candidate.url, candidate)
        ranked = sorted(reversed(list(unique.values())), key=probe_priority)  # sortare stabilă

        futures: dict[str, "Future[VerifiedCandidate]"] = {}
        scheduled = 0
        with self._lock:
            for candidate in ranked:
                if self._closed:
                    future = _not_verified(candidate, "cancelled")
                elif scheduled >= self._max_per_capture:
                    future = _not_verified(candidate, "not_scheduled_limit")
                elif self._pending >= self._max_pending:
                    future = _not_verified(candidate, "not_scheduled_queue_full")
                else:
                    scheduled += 1
                    self._pending += 1
                    future = self._executor.submit(self._verify, candidate)
                    future.add_done_callback(self._release)
                futures[candidate.url] = future
        return futures

    def close(self) -> None:
        """Anulează coada și oprește FFprobe/FFmpeg în curs. Nu așteaptă; idempotent."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for process in self._processes:
                try:
                    process.kill()
                except OSError:
                    pass  # s-a terminat între timp
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _release(self, _future: Future) -> None:
        with self._lock:
            self._pending -= 1

    def _verify(self, candidate: StreamCandidate) -> VerifiedCandidate:
        try:
            result = probe_candidate(candidate, runner=self._run)
        except Exception:  # noqa: BLE001 - o eroare neprevăzută nu înseamnă stream invalid
            result = MediaProbeResult(ProbeStatus.UNKNOWN, reason="probe_error")
        if self._closed:  # proces oprit de noi: rezultatul nu spune nimic despre stream
            result = MediaProbeResult(ProbeStatus.UNKNOWN, reason="cancelled")
        return VerifiedCandidate(candidate, result)

    def _run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        """Ca `media_probe._run`, dar procesul e ținut în evidență ca să poată fi oprit."""
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with self._lock:
            if self._closed:
                raise OSError("verificare anulată")
            process = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", **kwargs,
            )
            self._processes.add(process)
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:
            process.kill()
            process.communicate()
            raise
        finally:
            with self._lock:
                self._processes.discard(process)
        return subprocess.CompletedProcess(cmd, process.returncode, out, err)
