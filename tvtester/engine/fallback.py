"""Fallback din pagini web: fiecare sursă e deschisă în Chrome, pe rând, și validată.

Se refolosesc piesele existente: `Capture`/CDP, `_drive_playback` (pagini obișnuite) și
`VerificationService` (FFprobe/FFmpeg).
O sursă e GOOD numai dacă verificarea existentă întoarce `VALID`.
"""

from __future__ import annotations

import asyncio
import copy
import itertools

from playwright.async_api import Error as PlaywrightError

from ..catalog.entries import FallbackSource
from ..config import MANIFEST_RE, PAGE_TIMEOUT_MS, USE_CDP_OBSERVER
from ..models import Kind, StreamCandidate
from ..util import first_line, is_http_url, shorten
from .candidates import mask_url
from .capture import AntiBotDetected, check_antibot, close_page
from .fallback_player import ACCESS_WAIT_S, AccessClock, AccessUnavailable, GatedPlayer
from .fallback_probe import PAGE, CandidateTracker, is_good  # noqa: F401 - is_good reexportat
from .workflow_replayer import INCOMPATIBLE, WorkflowReplayer, source_problem

FALLBACK_DETECT_S = 20.0    # cât mai ascultăm traficul după pornirea redării
FALLBACK_PHASE_S = 120.0    # limita de verificare pentru o sursă din player
FALLBACK_SOURCE_S = 360.0   # limita pentru o pagină, fără așteptarea utilizatorului
ACCESS_PHASE = "ACCES"      # trafic văzut cât playerul este încă blocat


class FallbackStatus:
    PENDING = "PENDING"
    OPENING = "OPENING PAGE"
    WAITING_PLAYER = "WAITING FOR PLAYER"
    WAITING_USER = "WAITING FOR USER"
    WAITING_PLAYBACK = "WAITING FOR PLAYBACK"
    DETECTING = "DETECTING MEDIA"
    VALIDATING = "VALIDATING"
    GOOD = "GOOD"
    FAILED = "FAILED"


_RUN_IDS = itertools.count(1)


def next_run_id() -> int:
    """ID unic al unei testări; evenimentele altor rulări se ignoră."""
    return next(_RUN_IDS)


def fallback_limit_s(sources: int) -> float:
    """Plasa de siguranță a apelantului: limitele engine-ului, inclusiv așteptarea utilizatorului."""
    return sources * (FALLBACK_SOURCE_S + ACCESS_WAIT_S) + 30


def is_direct_media_url(url: str) -> bool:
    """Intrare veche: adresă directă de manifest (.m3u8/.mpd), nu pagină web."""
    return bool(MANIFEST_RE.search(url.split("?", 1)[0]))


async def _within(coro, limit_s: float, clock: AccessClock):
    """Ca `wait_for`, dar timpul în care se așteaptă utilizatorul nu consumă limita."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            left = limit_s + clock.spent() - (loop.time() - start)
            if left <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait({task}, timeout=min(left, 0.5))
        return task.result()
    finally:
        if not task.done():     # limită depășită sau anulare: tabul se închide curat
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class FallbackMixin:
    """Testarea secvențială a surselor fallback ale unui canal."""

    def test_fallbacks(self, key: str, sources: list[FallbackSource], run_id: int):
        """Future cu {"url", "referer", "source", "source_id"} sau None; `.cancel()` oprește testul.

        Engine-ul primește copii: editările din UI nu ating testul în curs.
        """
        return self.submit(self._test_fallbacks(key, copy.deepcopy(list(sources)), run_id))

    def _fallback_event(self, key: str, run_id: int, index: int, status: str,
                        detail: str = "", url: str = "", referer: str = "") -> None:
        text = f"Fallback {index + 1}: {status}"
        if detail:
            text += f" — {detail}"
        self._emit(Kind.FALLBACK, text, data={
            "key": key, "run_id": run_id, "index": index, "status": status,
            "detail": detail, "url": url, "referer": referer,
        })

    async def _test_fallbacks(self, key: str, sources: list, run_id: int) -> dict | None:
        for index in range(len(sources)):
            self._fallback_event(key, run_id, index, FallbackStatus.PENDING)

        for index, item in enumerate(sources):
            # Un URL simplu este o sursă fără workflow.
            item = item if isinstance(item, FallbackSource) else FallbackSource(url=item)
            source = item.url
            replay = () if item.workflow is None else (item,)

            def report(status: str, detail: str = "", _index: int = index, **extra) -> None:
                self._fallback_event(key, run_id, _index, status, detail, **extra)

            report.clock = AccessClock()
            self._emit(Kind.STATUS, f"Fallback {index + 1}/{len(sources)}: "
                                    f"{shorten(mask_url(source), 80)}")
            try:
                found, reason = await _within(
                    self._try_fallback_source(source, report, *replay), FALLBACK_SOURCE_S, report.clock)
            except asyncio.TimeoutError:
                found, reason = None, f"timp depășit ({FALLBACK_SOURCE_S:g} s)"
            except AntiBotDetected as exc:
                found, reason = None, f"anti-bot: {exc}"
            except Exception as exc:  # noqa: BLE001 - o sursă defectă nu oprește restul
                found, reason = None, first_line(exc)

            if found is not None:
                report(FallbackStatus.GOOD, url=found.url, referer=found.referer)
                self._emit(Kind.VERDICT, f"Sursa fallback {index + 1} este validă.", data=True)
                return {"url": found.url, "referer": found.referer, "source": source,
                        "source_id": item.id}
            report(FallbackStatus.FAILED, reason)

        self._emit(Kind.VERDICT, f"Toate cele {len(sources)} surse fallback au fost testate; "
                                 "niciuna nu a dat un stream valid.", data=False)
        return None

    def _new_tracker(self, label: str) -> CandidateTracker:
        return CandidateTracker(self._emit, label)

    async def _try_fallback_source(self, source: str, report,
                                   recorded: FallbackSource | None = None):
        """(candidat valid, "") sau (None, motiv). Tabul și ascultătorii se închid mereu."""
        if not is_http_url(source):
            return None, "URL invalid"
        if self._context is None or self._closing:
            return None, "Chrome nu rulează"
        if recorded is not None:
            problem = source_problem(recorded)
            if problem:
                return None, f"{INCOMPATIBLE}: {problem}"

        tracker = self._new_tracker(shorten(source, 200))
        page = None
        reason = "oprit sau anulat"
        try:
            if recorded is None and is_direct_media_url(source):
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

            if recorded is not None:
                found, reason = await self._replay_source(page, recorded, tracker, report)
                return found, reason

            report(FallbackStatus.WAITING_PLAYER)
            player = GatedPlayer(page, self._emit, lambda: tracker.hits,
                                 clock=getattr(report, "clock", None))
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

    async def _replay_source(self, page, source: FallbackSource, tracker: CandidateTracker,
                             report):
        """Execută workflow-ul sursei, verificând în paralel traficul apărut.

        Un replay eșuat înseamnă sursă eșuată; unul reușit nu înseamnă sursă validă.
        """
        replayer = WorkflowReplayer(
            page, source.workflow,
            lambda text: report(FallbackStatus.WAITING_PLAYBACK, text))
        task = asyncio.ensure_future(replayer.run())
        winner = None
        try:
            while not task.done():
                winner = winner or tracker.step()
                await asyncio.sleep(0.25)
            result = task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if not result.ok:
            return None, f"replay, {result.status}: {result.detail}"
        if winner is None:
            report(FallbackStatus.VALIDATING, "după workflow")
            winner = await tracker.drain(FALLBACK_DETECT_S, FALLBACK_PHASE_S)
        if winner is not None:
            return winner, ""
        return None, f"workflow executat, fără stream valid ({tracker.summary(PAGE)})"

    async def _play_and_check(self, action, tracker: CandidateTracker, report, label: str):
        """Pornește redarea în paralel cu verificarea candidaților deja apăruți."""
        report(FallbackStatus.WAITING_PLAYBACK, label)
        task = asyncio.ensure_future(action)
        winner = None
        try:
            while not task.done():
                winner = winner or tracker.step()
                await asyncio.sleep(0.25)
            error = task.exception()
            if isinstance(error, AccessUnavailable):
                if winner is None:
                    raise error     # fără acces nu există rezultat de probă media
            elif error is not None:
                self._emit(Kind.WARNING, f"{label}: pornirea redării: {first_line(error)}")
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
            tracker.accepting = True
            if number == 1:
                tracker.phase = label
            state = {"switched": False, "since": tracker.hits, "play": ""}

            def switch(step=number, name=label, state=state):
                """Chiar înaintea clickului care încarcă sursa: de aici traficul e al ei."""
                if step == 2 and not state["switched"]:
                    tracker.old_frames = {
                        f.url: "SOURCE 1" for f in player.page.frames[1:]
                        if f.url.startswith("http")
                    }
                    state["since"] = tracker.hits
                state["switched"] = True
                tracker.phase = name

            def on_wait(reason: str, step=number, name=label):
                if reason:
                    report(FallbackStatus.WAITING_USER, reason)
                    if step == 1 and not state["switched"]:
                        tracker.phase = ACCESS_PHASE    # nu consumă limita de candidați a sursei
                else:
                    tracker.phase = name if step == 1 else tracker.phase
                    report(FallbackStatus.WAITING_PLAYBACK, name)

            player.on_wait = on_wait

            async def start(step=number, switch=switch, state=state):
                if step == 1:
                    await player.unlock(switch)
                await player.select_source(step - 1, switch)
                switch()    # utilizatorul a putut selecta sursa singur
                # Un iframe reîncărcat cu aceeași adresă este deja al sursei noi.
                for frame in player.page.frames[1:]:
                    tracker.old_frames.pop(frame.url, None)
                state["play"] = await player.press_play(state["since"])

            try:
                found = await self._play_and_check(start(), tracker, report, label)
            except AccessUnavailable as exc:
                summaries.append(f"{label} neverificată, acces indisponibil: {exc}")
                self._emit(Kind.WARNING, f"[FALLBACK] {summaries[-1]}")
                break   # fără acces la comenzi nu trecem la sursa următoare
            if found is not None:
                return found, ""
            summary = tracker.summary(label)
            if state["play"]:
                summary += f" (PLAY inaccesibil, nu e verdict asupra sursei: {state['play']})"
            summaries.append(f"{label}: {summary}")
            self._emit(Kind.WARNING, f"[FALLBACK] {label} fără stream valid ({summary}).")
        return None, "; ".join(summaries)
