"""Captura de candidați pe pagina Chrome existentă (tabul Embed).

Rămâne activă după deschidere / reîncărcare, ca să prindă și redarea pornită mai
târziu (inclusiv manual, în Chrome). Nu deschide taburi și nu pornește alt browser.
"""

from __future__ import annotations

import asyncio
from typing import Callable

from ..config import (
    EMBED_CAPTURE_MAX_S,
    EMBED_FALLBACK_S,
    MAX_PROBES_PER_CAPTURE,
    USE_CDP_OBSERVER,
)
from ..models import StreamCandidate
from .capture import CAPTURE_SETTLE_S, Capture
from .verification import probe_priority

_POLL_S = 0.5


class EmbedCapture:
    """O singură captură activă: ascultători, ID propriu și verificare pe loturi.

    Se verifică manifestele pe măsură ce apar. Restul candidaților doar dacă în
    `EMBED_FALLBACK_S` de la primul candidat n-a apărut niciun manifest (și atunci
    rămân locuri libere pentru unul întârziat). Cel mult `MAX_PROBES_PER_CAPTURE`.
    """

    def __init__(self, page, channel_url: str, capture_id: int,
                 verify: Callable[[list[StreamCandidate]], None]) -> None:
        self.channel_url = channel_url
        self.capture_id = capture_id
        self.capture = Capture()
        self._page = page
        self._verify = verify
        self._requests: set = set()   # cererile pornite în timpul acestei capturi
        self._sent: set[str] = set()
        self._task: asyncio.Task | None = None
        self.closed = False

    @property
    def active(self) -> bool:
        """Mai poate verifica ceva nou."""
        return not self.closed and len(self._sent) < MAX_PROBES_PER_CAPTURE

    def _on_request(self, request) -> None:
        self._requests.add(request)

    def _on_response(self, response) -> None:
        # Un răspuns la o cerere a playerului anterior nu aparține acestei capturi.
        if not self.closed and response.request in self._requests:
            self.capture.on_response(response)

    async def start(self, context) -> None:
        self._page.on("request", self._on_request)
        self._page.on("response", self._on_response)
        self._task = asyncio.ensure_future(self._run())
        if USE_CDP_OBSERVER and context is not None:
            try:
                await self.capture.attach_cdp(context, self._page)
            except Exception:  # noqa: BLE001 - CDP indisponibil: Playwright singur
                pass
            if self.closed:  # închisă cât se atașa CDP
                await self.capture.detach_cdp()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
        for event, handler in (("request", self._on_request), ("response", self._on_response)):
            try:
                self._page.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 - pagină deja închisă
                pass
        self._requests.clear()
        try:
            await self.capture.detach_cdp()
        except Exception:  # noqa: BLE001
            pass

    def _pending(self, include_others: bool) -> list[StreamCandidate]:
        new = [c for c in self.capture.candidates if c.url not in self._sent]
        return [c for c in new if include_others or probe_priority(c) == 0]

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        began = loop.time()
        first_seen = None
        fallback_done = False
        while self.active and loop.time() - began < EMBED_CAPTURE_MAX_S:
            await asyncio.sleep(_POLL_S)
            if first_seen is None and self.capture.candidates:
                first_seen = loop.time()
            fallback = (not fallback_done and not self._sent and first_seen is not None
                        and loop.time() - first_seen >= EMBED_FALLBACK_S)
            if not fallback and not self._pending(include_others=False):
                continue
            await asyncio.sleep(CAPTURE_SETTLE_S)  # lasă CDP și restul cererilor să ajungă
            room = MAX_PROBES_PER_CAPTURE - len(self._sent)
            if fallback:
                fallback_done = True
                room = min(room, MAX_PROBES_PER_CAPTURE - 2)
            batch = sorted(reversed(self._pending(include_others=fallback)), key=probe_priority)[:room]
            if batch and not self.closed:
                self._sent.update(c.url for c in batch)
                self._verify(batch)
        await self.close()
