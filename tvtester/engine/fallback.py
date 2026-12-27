"""Fallback din pagini web: fiecare sursă e deschisă în Chrome, pe rând, și validată.

Se refolosesc piesele existente: `_drive_playback` (pornirea redării), `EmbedCapture`
(ascultători + verificare pe loturi) și `VerificationService` (FFprobe/FFmpeg).
O sursă e GOOD numai dacă verificarea existentă întoarce `VALID`.
"""

from __future__ import annotations

import asyncio

from playwright.async_api import Error as PlaywrightError

from ..config import MANIFEST_RE, PAGE_TIMEOUT_MS, USE_CDP_OBSERVER
from ..models import Kind, StreamCandidate
from ..util import first_line, is_http_url, shorten
from .candidates import mask_url
from .capture import AntiBotDetected, Capture, check_antibot, close_page
from .embed_capture import EmbedCapture
from .media_probe import ProbeStatus
from .verification import probe_priority

FALLBACK_DETECT_S = 30.0    # cât urmărim traficul după încercarea de pornire a redării
FALLBACK_SOURCE_S = 120.0   # limita totală pentru o sursă (încărcare + redare + verificare)
FALLBACK_POLL_S = 0.5
_FULL_FILE_MIN_S = 60.0     # un .mp4 mai scurt de atât e considerat segment, nu stream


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


def is_good(verified) -> bool:
    """`VALID` și nu un simplu segment dintr-un stream."""
    result = verified.result
    if result.status is not ProbeStatus.VALID:
        return False
    if any(name in result.format_name for name in ("hls", "dash")):
        return True
    if probe_priority(verified.candidate) != 2:
        return True
    path = verified.candidate.url.split("?", 1)[0].lower()
    return path.endswith(".mp4") and (result.duration or 0) >= _FULL_FILE_MIN_S


class FallbackCapture(Capture):
    """`Capture` care păstrează și media fără extensie sau Content-Type specific."""

    def _collect_candidate(self, response, path: str, content_type: str) -> None:
        super()._collect_candidate(response, path, content_type)
        request = response.request
        kind = request.resource_type
        if kind == "media" or (kind in ("xhr", "fetch") and "octet-stream" in content_type):
            self._candidates.add(StreamCandidate(
                url=response.url,
                referer=request.headers.get("referer", ""),
                method=request.method,
                status=response.status,
                content_type=content_type,
                resource_type=kind,
            ))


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

    async def _try_fallback_source(self, source: str, report):
        """(candidat valid, "") sau (None, motiv). Tabul și ascultătorii se închid mereu."""
        if not is_http_url(source):
            return None, "URL invalid"
        if self._verification is None or self._context is None or self._closing:
            return None, "Chrome nu rulează"

        if is_direct_media_url(source):
            report(FallbackStatus.VALIDATING, "adresă directă de manifest")
            candidate = StreamCandidate(source, "", "GET", 200, "", "other")
            futures = self._verification.submit([candidate])
            verified = await asyncio.wrap_future(futures[source])
            if is_good(verified):
                return verified.candidate, ""
            return None, self._probe_reason([verified])

        futures: list[asyncio.Future] = []

        def verify(batch) -> None:
            report(FallbackStatus.VALIDATING, f"{len(batch)} candidați")
            futures.extend(asyncio.wrap_future(f)
                           for f in self._verification.submit(batch).values())

        page = await self._context.new_page()  # fără opener => nu e închis ca popup
        watcher = None
        playback = None
        try:
            watcher = EmbedCapture(page, source, 0, verify)
            watcher.capture = FallbackCapture()
            await watcher.start(self._context if USE_CDP_OBSERVER else None)

            report(FallbackStatus.OPENING)
            response = await page.goto(source, wait_until="domcontentloaded",
                                       timeout=PAGE_TIMEOUT_MS)
            await check_antibot(page, response)
            if response is not None and response.status >= 400:
                return None, f"HTTP {response.status}"

            report(FallbackStatus.WAITING_PLAYER)
            playback = asyncio.ensure_future(self._drive_playback(page, watcher.capture))
            report(FallbackStatus.WAITING_PLAYBACK)

            loop = asyncio.get_running_loop()
            deadline = None
            announced = False
            while True:
                done = [f.result() for f in futures if f.done() and not f.cancelled()]
                for verified in done:
                    if is_good(verified):
                        return verified.candidate, ""

                if playback.done():
                    if deadline is None:
                        if not playback.cancelled() and playback.exception() is not None:
                            # Click-ul poate eșua; traficul deja observat rămâne valabil.
                            self._emit(Kind.WARNING,
                                       f"Pornirea redării: {first_line(playback.exception())}")
                        deadline = loop.time() + FALLBACK_DETECT_S
                    if not announced and not futures:
                        report(FallbackStatus.DETECTING)
                        announced = True
                    if loop.time() >= deadline and all(f.done() for f in futures):
                        if done:
                            return None, self._probe_reason(done)
                        return None, "nu a apărut niciun candidat media verificabil"
                await asyncio.sleep(FALLBACK_POLL_S)
        except PlaywrightError as exc:
            return None, first_line(exc)
        finally:
            if playback is not None:
                playback.cancel()
                await asyncio.gather(playback, return_exceptions=True)
            for future in futures:
                future.cancel()  # scoate din coadă verificările care n-au început
            if watcher is not None:
                await watcher.close()
            await close_page(page)

    @staticmethod
    def _probe_reason(results) -> str:
        parts = sorted({f"{v.result.status.value} {v.result.reason}".strip() for v in results})
        return "niciun candidat valid: " + ", ".join(parts)
