"""Candidații unei pagini fallback: descoperire pe etape, verificare individuală, diagnostic."""

from __future__ import annotations

import asyncio
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from ..config import XHR_FETCH_SKIP_RE
from ..models import Kind, StreamCandidate
from .capture import Capture
from .media_probe import MediaProbeResult, ProbeStatus, probe_candidate
from .verification import VerificationService, VerifiedCandidate, probe_priority

PAGE = "PAGINĂ"
PROBE_PARALLEL = 1             # în paralel, FFmpeg rămânea fără memorie
CANDIDATE_TIMEOUT_S = 45.0     # FFprobe + FFmpeg pentru un candidat
MAX_PER_PHASE = 40

_NOT_MEDIA_TYPES = re.compile(r"json|javascript|ecmascript|css|^image/|^font/|font-|wasm")
_EXTENSION_RE = re.compile(r"\.([a-z0-9]{1,5})$", re.IGNORECASE)
_OPAQUE_EXTENSIONS = frozenset({"php", "bin", "asp", "aspx", "htm", "html"})
_FULL_FILE_MIN_S = 60.0


_AD_HOST_RE = re.compile(
    r"(^|\.)(googlevideo|googlesyndication|doubleclick|googleadservices|googletagmanager|"
    r"google-analytics|adtrafficquality|imasdk\.googleapis|adnxs|adsystem|rubiconproject|"
    r"pubmatic|criteo|openx)\.", re.IGNORECASE)
# Erori ale calculatorului (memorie / proces care nu pornește), nu ale streamului.
_RESOURCE_RE = re.compile(r"cannot allocate memory|out of memory|exit 3221225794|exit 3221225495|"
                          r"exit 4294967284", re.IGNORECASE)


def is_ad(url: str) -> bool:
    return bool(_AD_HOST_RE.search(urlsplit(url or "").hostname or ""))


def is_ad_candidate(candidate) -> bool:
    return any(is_ad(u) for u in (candidate.url, candidate.referer, candidate.frame_url))


def normalize(result: MediaProbeResult) -> MediaProbeResult:
    """O decodare întreruptă de calculator sau fără ieșire nu dovedește că streamul e invalid."""
    if result.status is ProbeStatus.INVALID:
        if _RESOURCE_RE.search(result.detail):
            return replace(result, status=ProbeStatus.UNKNOWN, reason="resurse_insuficiente")
        if "output file is empty" in result.detail.lower():
            return replace(result, status=ProbeStatus.UNKNOWN, reason="no_decode_output")
    return result


def is_good(verified) -> bool:
    """`VALID` și nu un simplu segment dintr-un stream."""
    result = verified.result
    if result.status is not ProbeStatus.VALID or is_ad_candidate(verified.candidate):
        return False
    if any(name in result.format_name for name in ("hls", "dash")):
        return True
    if probe_priority(verified.candidate) != 2:
        # Un fișier scurt (reclamă, intro) nu este un canal TV.
        return result.duration is None or result.duration >= _FULL_FILE_MIN_S
    path = verified.candidate.url.split("?", 1)[0].lower()
    return path.endswith(".mp4") and (result.duration or 0) >= _FULL_FILE_MIN_S


def clean_url(url: str) -> str:
    """URL complet (cu query), fără eventualul user:parolă@."""
    parts = urlsplit(url or "")
    if "@" not in parts.netloc:
        return url or ""
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def worth_probing(resource_type: str, content_type: str, url: str) -> bool:
    """Resurse opace (fără extensie, .php, .bin) pe care doar verificarea le poate lămuri."""
    if resource_type == "media":
        return True
    if resource_type not in ("xhr", "fetch", "document", "other"):
        return False
    if _NOT_MEDIA_TYPES.search(content_type) or XHR_FETCH_SKIP_RE.search(url):
        return False
    if "octet-stream" in content_type:
        return True
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    extension = _EXTENSION_RE.search(name)
    return extension is None or extension.group(1).lower() in _OPAQUE_EXTENSIONS


@dataclass
class Found:
    number: int
    phase: str
    candidate: StreamCandidate
    captured: str
    started: str = ""
    ended: str = ""
    duration: float = 0.0
    future: object = None
    deadline: float = 0.0
    result: MediaProbeResult | None = None
    also: set = field(default_factory=set)


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


class _BoundedService(VerificationService):
    """Același pipeline, cu pool separat și limită de timp pe fiecare candidat."""

    def __init__(self) -> None:
        super().__init__(workers=PROBE_PARALLEL, max_per_capture=1, max_pending=1000)
        self.times: dict[str, tuple[str, str, float]] = {}

    def _verify(self, candidate):
        started, clock = _now(), time.monotonic()
        deadline = clock + CANDIDATE_TIMEOUT_S

        def run(cmd, timeout):
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(cmd, 0)
            if "-f" in cmd and cmd[-1] == "-":          # decodarea FFmpeg: un singur fir
                at = cmd.index("-i")
                cmd = cmd[:at] + ["-threads", "1"] + cmd[at:]
            return self._run(cmd, min(timeout, left))

        try:
            result = normalize(probe_candidate(candidate, runner=run))
            if result.reason == "resurse_insuficiente" or "exit 3221225794" in result.detail:
                time.sleep(2)                           # o singură reîncercare, cu timp nou
                deadline = time.monotonic() + CANDIDATE_TIMEOUT_S
                result = normalize(probe_candidate(candidate, runner=run))
        except Exception as exc:  # noqa: BLE001
            result = MediaProbeResult(ProbeStatus.UNKNOWN, reason=f"probe_error {type(exc).__name__}")
        self.times[candidate.url] = (started, _now(), time.monotonic() - clock)
        return VerifiedCandidate(candidate, result)


class CandidateTracker(Capture):
    """Captura unei pagini fallback; fiecare cerere aparține etapei în care a PORNIT."""

    def __init__(self, emit, label: str, service=None) -> None:
        super().__init__()
        self._emit = emit
        self._label = label
        self.service = service or _BoundedService()
        self.phase = PAGE
        self.accepting = True
        self.items: dict[tuple[str, str], Found] = {}
        self.old_frames: dict[str, str] = {}    # URL de iframe al sursei anterioare -> etapa lui
        self._request_phase: dict = {}
        self._queue: list[Found] = []
        self._running: list[Found] = []
        self._current = PAGE

    # ---------- descoperire ----------

    def on_request(self, request) -> None:
        phase = self.phase
        try:
            phase = self.old_frames.get(request.frame.url, phase)
        except Exception:  # noqa: BLE001 - service worker / frame detașat
            pass
        self._request_phase[request] = phase

    def _collect_candidate(self, response, path: str, content_type: str) -> None:
        request = response.request
        kind = request.resource_type
        if request.method in ("HEAD", "OPTIONS"):
            return
        # Și media fără extensie de segment înseamnă că playerul a pornit (nu mai apăs PLAY).
        ad = is_ad(response.url) or is_ad(request.headers.get("referer", ""))
        if not ad and (kind == "media" or content_type.startswith(("video/", "audio/"))):
            self.hits += 1
        before = len(self._candidates)
        super()._collect_candidate(response, path, content_type)
        known = len(self._candidates) > before or response.url in self._candidates._seen
        if not known and not worth_probing(kind, content_type, response.url):
            return
        try:
            frame = response.frame.url
        except Exception:  # noqa: BLE001
            frame = ""
        self.add(StreamCandidate(
            url=response.url, referer=request.headers.get("referer", ""), method=request.method,
            status=response.status, content_type=content_type, resource_type=kind,
            frame_url=frame,
        ), self._request_phase.get(request, self.phase))

    def add(self, candidate: StreamCandidate, phase: str) -> None:
        key = (phase, candidate.url)
        if key in self.items or not self.accepting:
            return
        item = Found(len(self.items) + 1, phase, candidate, _now())
        for other in self.items.values():
            if other.candidate.url == candidate.url:
                other.also.add(phase)
                item.also.add(other.phase)
        self.items[key] = item
        self._log(item, "DESCOPERIT")
        if is_ad_candidate(candidate):
            self._finish(item, MediaProbeResult(ProbeStatus.UNKNOWN,
                                                reason="publicitate: nu este verificat"))
        elif sum(1 for p, _ in self.items if p == phase) > MAX_PER_PHASE:
            self._finish(item, MediaProbeResult(
                ProbeStatus.UNKNOWN, reason=f"neprogramat: peste {MAX_PER_PHASE} candidați pe etapă"))
        else:
            self._queue.append(item)

    # ---------- diagnostic ----------

    def _initiator(self, item: Found) -> str:
        for known in self.candidates:
            if known.url == item.candidate.url and known.initiator_url:
                return known.initiator_url
        return item.candidate.initiator_url

    def _log(self, item: Found, stage: str) -> None:
        c = item.candidate
        lines = [
            f"[FALLBACK][{item.phase}][CANDIDATE {item.number}] {stage} (pagina: {self._label})",
            f"URL: {clean_url(c.url)}",
        ]
        if stage != "VERIFICARE PORNITĂ":
            lines += [
                f"STATUS: {c.status}", f"CONTENT-TYPE: {c.content_type or '-'}",
                f"RESOURCE TYPE: {c.resource_type}", f"METHOD: {c.method}",
                f"REFERER: {clean_url(c.referer) or '-'}", f"FRAME: {clean_url(c.frame_url) or '-'}",
                f"INITIATOR: {clean_url(self._initiator(item)) or 'indisponibil'}",
                f"CAPTURED: {item.captured}",
            ]
        if item.also:
            lines.append(f"OBSERVAT ȘI ÎN: {', '.join(sorted(item.also))}")
        if item.started:
            lines.append(f"VALIDATION STARTED: {item.started}")
        if item.result is not None:
            r = item.result
            reason = f"{r.reason} {r.detail}".strip() or f"decodat ({r.format_name})"
            if r.status is ProbeStatus.VALID and not is_good(VerifiedCandidate(c, r)):
                reason += "; segment sau clip scurt, nu este returnat ca stream"
            lines += [f"VALIDATION ENDED: {item.ended or '-'}", f"DURATION: {item.duration:.1f} s",
                      f"RESULT: {r.status.value}", f"REASON: {reason}"]
        self._emit(Kind.INFO, "\n".join(lines))

    # ---------- verificare ----------

    def _finish(self, item: Found, result: MediaProbeResult) -> None:
        item.result = result
        item.started, item.ended, item.duration = self.service.times.get(
            item.candidate.url, (item.started, _now(), 0.0)) \
            if hasattr(self.service, "times") else (item.started, _now(), 0.0)
        self._log(item, "REZULTAT")

    def step(self):
        """Consumă rezultatele, expiră și pornește verificări. Întoarce candidatul bun sau None."""
        now = time.monotonic()
        winner = None
        for item in list(self._running):
            if item.future.done():
                self._running.remove(item)
                verified = item.future.result()
                self._finish(item, verified.result)
                if winner is None and is_good(verified):
                    winner = verified.candidate
            elif now > item.deadline:
                self._running.remove(item)
                item.future.cancel()
                self._finish(item, MediaProbeResult(
                    ProbeStatus.UNKNOWN, reason=f"timeout candidat ({CANDIDATE_TIMEOUT_S:g} s)"))
        if winner is None:
            self._queue.sort(key=lambda i: probe_priority(i.candidate))
            while self._queue and len(self._running) < PROBE_PARALLEL:
                item = self._queue.pop(0)
                item.started = _now()
                item.deadline = now + 2 * CANDIDATE_TIMEOUT_S + 10   # include reîncercarea
                item.future = self.service.submit([item.candidate])[item.candidate.url]
                self._running.append(item)
                self._log(item, "VERIFICARE PORNITĂ")
        return winner

    @property
    def idle(self) -> bool:
        return not self._queue and not self._running

    def abandon(self, reason: str) -> None:
        """Niciun candidat nu rămâne fără rezultat."""
        for item in self._running + self._queue:
            if item.future is not None:
                item.future.cancel()
            self._finish(item, MediaProbeResult(ProbeStatus.UNKNOWN, reason=reason))
        self._running.clear()
        self._queue.clear()

    def summary(self, phase: str) -> str:
        results = [i.result for i in self.items.values() if i.phase in (phase, PAGE) and i.result]
        if not results:
            return "niciun candidat"
        counts = {}
        for r in results:
            counts[r.status.value] = counts.get(r.status.value, 0) + 1
        return ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))

    async def drain(self, window_s: float, limit_s: float):
        """Ascultă `window_s`, apoi termină coada. Întoarce candidatul bun sau None."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            winner = self.step()
            if winner is not None:
                return winner
            elapsed = loop.time() - start
            self.accepting = elapsed < window_s
            if not self.accepting and self.idle:
                return None
            if elapsed > limit_s:
                self.abandon(f"timeout etapă ({limit_s:g} s)")
                return None
            await asyncio.sleep(0.25)
