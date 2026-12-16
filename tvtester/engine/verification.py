"""Verificarea în fundal a candidaților deja colectați de o captură.

`probe_candidate` blochează (FFprobe/FFmpeg), deci rulează într-un pool de
thread-uri, niciodată pe thread-ul UI, în event loop sau în callback-urile CDP.
Nu modifică URL-ul, catalogul sau rezultatul capturii.
"""

from __future__ import annotations

from concurrent.futures import Executor, Future
from dataclasses import dataclass
from typing import Callable, Iterable

from ..models import StreamCandidate
from .media_probe import MediaProbeResult, ProbeStatus, probe_candidate


@dataclass(frozen=True)
class VerifiedCandidate:
    """Candidatul original (neschimbat) împreună cu rezultatul verificării."""

    candidate: StreamCandidate
    result: MediaProbeResult


class CandidateVerifier:
    """Verificările unei singure capturi: cel mult una pentru fiecare URL."""

    def __init__(
        self,
        executor: Executor,
        probe: Callable[[StreamCandidate], MediaProbeResult] | None = None,
    ) -> None:
        self._executor = executor
        self._probe = probe or probe_candidate
        self._futures: dict[str, "Future[VerifiedCandidate]"] = {}

    def submit(
        self, candidates: Iterable[StreamCandidate]
    ) -> dict[str, "Future[VerifiedCandidate]"]:
        """Pornește verificările lipsă și returnează imediat {url: Future}."""
        for candidate in candidates:
            if candidate.url not in self._futures:
                self._futures[candidate.url] = self._executor.submit(self._verify, candidate)
        return dict(self._futures)

    def _verify(self, candidate: StreamCandidate) -> VerifiedCandidate:
        try:
            result = self._probe(candidate)
        except Exception:  # noqa: BLE001 - o eroare neprevăzută nu înseamnă stream invalid
            result = MediaProbeResult(ProbeStatus.UNKNOWN, reason="probe_error")
        return VerifiedCandidate(candidate, result)
