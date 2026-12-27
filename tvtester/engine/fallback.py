"""Fallback din pagini web: fiecare sursă e deschisă în Chrome, pe rând, și validată.

Se refolosesc piesele existente: `Capture`/CDP, `_drive_playback` (pagini obișnuite) și
`VerificationService` (FFprobe/FFmpeg).
O sursă e GOOD numai dacă verificarea existentă întoarce `VALID`.
"""

from __future__ import annotations

import asyncio

from playwright.async_api import Error as PlaywrightError

from ..config import MANIFEST_RE, PAGE_TIMEOUT_MS, USE_CDP_OBSERVER
from ..models import Kind, StreamCandidate
from ..util import first_line, is_http_url, shorten
from .candidates import mask_url
from .capture import AntiBotDetected, check_antibot, close_page
from .fallback_player import GatedPlayer
from .fallback_probe import PAGE, CandidateTracker, is_good  # noqa: F401 - is_good reexportat

FALLBACK_DETECT_S = 20.0    # cât mai ascultăm traficul după pornirea redării
FALLBACK_PHASE_S = 120.0    # limita de verificare pentru o sursă din player
FALLBACK_SOURCE_S = 360.0   # limita pentru o pagină (două surse în player)


class FallbackStatus:
    PENDING = "PENDING"
    OPENING = "OPENING PAGE"
    WAITING_PLAYER = "WAITING FOR PLAYER"
    WAITING_PLAYBACK = "WAITING FOR PLAYBACK"
    DETECTING = "DETECTING MEDIA"
    VALIDATING = "VALIDATING"
    GOOD = "GOOD"
    FAILED = "FAILED"


def is_direct_media_url(url: str) -> bool:
    """Intrare veche: adresă directă de manifest (.m3u8/.mpd), nu pagină web."""
    return bool(MANIFEST_RE.search(url.split("?", 1)[0]))


class FallbackMixin:
    """Testarea secvențială a surselor fallback ale unui canal."""

    def test_fallbacks(self, key: str, sources: list[str], run_id: int):
        """Future cu {"url", "referer", "source"} sau None; `.cancel()` oprește testul."""
        return self.submit(self._test_fallbacks(key, list(sources), run_id))

    def _fallback_event(self, key: str, run_id: int, index: int, status: str,
                        detail: str = "", url: str = "", referer: str = "") -> None:
        text = f"Fallback {index + 1}: {status}"
        if detail:
            text += f" — {detail}"
        self._emit(Kind.FALLBACK, text, data={
            "key": key, "run_id": run_id, "index": index, "status": status,
            "detail": detail, "url": url, "referer": referer,
        })

    async def _test_fallbacks(self, key: str, sources: list[str], run_id: int) -> dict | None:
        for index in range(len(sources)):
            self._fallback_event(key, run_id, index, FallbackStatus.PENDING)

        for index, source in enumerate(sources):
            def report(status: str, detail: str = "", _index: int = index, **extra) -> None:
                self._fallback_event(key, run_id, _index, status, detail, **extra)

            self._emit(Kind.STATUS, f"Fallback {index + 1}/{len(sources)}: "
                                    f"{shorten(mask_url(source), 80)}")
            try:
                found, reason = await asyncio.wait_for(
                    self._try_fallback_source(source, report), FALLBACK_SOURCE_S)
            except asyncio.TimeoutError:
                found, reason = None, f"timp depășit ({FALLBACK_SOURCE_S:g} s)"
            except AntiBotDetected as exc:
                found, reason = None, f"anti-bot: {exc}"
            except Exception as exc:  # noqa: BLE001 - o sursă defectă nu oprește restul
                found, reason = None, first_line(exc)

            if found is not None:
                report(FallbackStatus.GOOD, url=found.url, referer=found.referer)
                self._emit(Kind.VERDICT, f"Sursa fallback {index + 1} este validă.", data=True)
                return {"url": found.url, "referer": found.referer, "source": source}
            report(FallbackStatus.FAILED, reason)

        self._emit(Kind.VERDICT, f"Toate cele {len(sources)} surse fallback au fost testate; "
                                 "niciuna nu a dat un stream valid.", data=False)
        return None

    def _new_tracker(self, label: str) -> CandidateTracker:
        return CandidateTracker(self._emit, label)

    async def _try_fallback_source(self, source: str, report):
        """(candidat valid, "") sau (None, motiv). Tabul și ascultătorii se închid mereu."""
        if not is_http_url(source):
            return None, "URL invalid"
        if self._context is None or self._closing:
            return None, "Chrome nu rulează"

        tracker = self._new_tracker(shorten(source, 200))
        page = None
        reason = "oprit sau anulat"
        try:
            if is_direct_media_url(source):
                report(FallbackStatus.VALIDATING, "adresă directă de manifest")
                tracker.add(StreamCandidate(source, "", "GET", 200, "", "other"), PAGE)
                found = await tracker.drain(0, FALLBACK_PHASE_S)
                reason = "" if found else tracker.summary(PAGE)
                return found, reason

            page = await self._context.new_page()  # fără opener => nu e închis ca popup
            page.on("request", tracker.on_request)
            page.on("response", tracker.on_response)
            if USE_CDP_OBSERVER:
                await tracker.attach_cdp(self._context, page)

            report(FallbackStatus.OPENING)
            response = await page.goto(source, wait_until="domcontentloaded",
                                       timeout=PAGE_TIMEOUT_MS)
            await check_antibot(page, response)
            if response is not None and response.status >= 400:
                reason = f"HTTP {response.status}"
                return None, reason

            report(FallbackStatus.WAITING_PLAYER)
            player = GatedPlayer(page, self._emit, lambda: tracker.hits)
            if await player.has_gate():
                found, reason = await self._gated_sources(player, tracker, report)
            else:
                found, reason = await self._plain_page(page, tracker, report)
            return found, reason
        except PlaywrightError as exc:
            reason = first_line(exc)
            return None, reason
        finally:
            tracker.accepting = False
            tracker.abandon("alt candidat valid" if reason == "" else f"verificare oprită: {reason}")
            tracker.service.close()  # oprește și FFprobe/FFmpeg în curs
            if page is not None:
                page.remove_listener("request", tracker.on_request)
                page.remove_listener("response", tracker.on_response)
                await tracker.detach_cdp()
                await close_page(page)

    async def _play_and_check(self, action, tracker: CandidateTracker, report, label: str):
        """Pornește redarea în paralel cu verificarea candidaților deja apăruți."""
        report(FallbackStatus.WAITING_PLAYBACK, label)
        task = asyncio.ensure_future(action)
        winner = None
        try:
            while not task.done():
                winner = winner or tracker.step()
                await asyncio.sleep(0.25)
            if task.exception() is not None:
                self._emit(Kind.WARNING, f"{label}: pornirea redării: {first_line(task.exception())}")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # Un VALID apărut în timpul pornirii se returnează abia după încercarea de PLAY.
        if winner is None:
            report(FallbackStatus.VALIDATING, label)
            winner = await tracker.drain(FALLBACK_DETECT_S, FALLBACK_PHASE_S)
        return winner

    async def _plain_page(self, page, tracker: CandidateTracker, report):
        found = await self._play_and_check(
            self._drive_playback(page, tracker), tracker, report, PAGE)
        return found, "" if found else tracker.summary(PAGE)

    async def _gated_sources(self, player: GatedPlayer, tracker: CandidateTracker, report):
        summaries = []
        for number in (1, 2):
            label = f"SOURCE {number}"
            if number == 2:
                tracker.old_frames = {
                    f.url: "SOURCE 1" for f in player.page.frames[1:] if f.url.startswith("http")
                }
            tracker.phase = label
            tracker.accepting = True

            async def start(step=number):
                problem = await (player.unlock() if step == 1 else player.select_second())
                if problem:
                    raise PlaywrightError(problem)
                # Un iframe reîncărcat cu aceeași adresă este deja al sursei noi.
                for frame in player.page.frames[1:]:
                    tracker.old_frames.pop(frame.url, None)
                await player.press_play()

            found = await self._play_and_check(start(), tracker, report, label)
            if found is not None:
                return found, ""
            summaries.append(f"{label}: {tracker.summary(label)}")
            self._emit(Kind.WARNING, f"[FALLBACK] {label} fără stream valid "
                                     f"({tracker.summary(label)}).")
        return None, "; ".join(summaries)
