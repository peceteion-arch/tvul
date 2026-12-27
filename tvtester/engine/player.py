"""Diagnosticarea playerului: verificarea redării, click pe Play, fallback-uri."""

from __future__ import annotations

import asyncio
import time

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..config import (
    CENTER_CLICK_ATTEMPTS,
    CENTER_CLICK_WAIT_MS,
    MEDIA_FLOW_WINDOW_S,
    PLAY_SELECTORS,
    PLAY_SETTLE_MS,
    PROGRESS_SAMPLE_S,
)
from ..config import PLAYER_WAIT_MS
from ..js import JS_CENSUS, JS_FORCE_PLAY, JS_VIDEO_STATE
from .capture import CAPTURE_MANIFEST_GRACE_S, Capture, settle, wait_manifest
from ..models import Kind
from ..util import shorten


class PlayerMixin:
    """Metode comune tuturor surselor care au un player video în pagină."""

    # --------------------------------------------------------

    @staticmethod
    async def _collect_videos(page: Page) -> list[tuple[str, dict]]:
        found: list[tuple[str, dict]] = []

        for frame in page.frames:
            try:
                states = await frame.evaluate(JS_VIDEO_STATE)
            except PlaywrightError:
                continue  # frame detașat sau inaccesibil

            found.extend((frame.url, state) for state in states)

        return found

    async def _log_census(self, page: Page) -> None:
        """Când nu găsim <video>, arătăm ce elemente există în fiecare frame."""
        for frame in page.frames:
            try:
                census = await frame.evaluate(JS_CENSUS)
            except PlaywrightError:
                continue

            self._emit(
                Kind.FRAME,
                f"  elemente în {shorten(frame.url or 'about:blank', 60)}: {census}",
            )

    async def _inspect_player(self) -> None:
        page = await self._ensure_page()
        self._emit(Kind.STATUS, f"Frame-uri active: {len(page.frames)}")

        for frame in page.frames:
            self._emit(Kind.FRAME, f"  frame: {frame.url or 'about:blank'}")

        before = await self._collect_videos(page)

        # Un stream funcționează dacă timpul de redare avansează.
        await asyncio.sleep(PROGRESS_SAMPLE_S)
        after = await self._collect_videos(page) if before else []

        any_playing = False

        for index, (frame_url, state) in enumerate(before):
            later = after[index][1] if index < len(after) else state
            advanced = later["currentTime"] - state["currentTime"] > 0.2
            playing = advanced and not later["paused"]
            any_playing = any_playing or playing

            self._emit(
                Kind.PLAYER,
                f"{'REDĂ' if playing else 'NU REDĂ'} | paused={later['paused']}, "
                f"readyState={later['readyState']}, networkState={later['networkState']}, "
                f"{later['width']}x{later['height']}, t={later['currentTime']:.1f}s, "
                f"error={later['errorCode']} | src={later['src'] or '(none)'} | frame={frame_url}",
            )

        # Al doilea semnal, independent de DOM: segmente video primite recent.
        flowing = (
            self._media_hits > 0
            and time.monotonic() - self._last_media_at < MEDIA_FLOW_WINDOW_S
        )

        if not before:
            await self._log_census(page)

        if any_playing:
            self._emit(Kind.VERDICT, "Canalul REDĂ", data=True)
        elif flowing:
            self._emit(
                Kind.VERDICT,
                f"Stream ACTIV ({self._media_hits} cereri media)"
                + ("" if before else "; <video> inaccesibil în DOM"),
                data=True,
            )
        else:
            self._emit(
                Kind.WARNING,
                "Niciun <video> care redă și nicio cerere media. Playerul se "
                "poate încă încărca sau cere un click.",
            )
            self._emit(Kind.VERDICT, "Canalul NU redă (încă)", data=False)

    def inspect_player(self):
        return self.submit(self._inspect_player())

    # --------------------------------------------------------
    # PLAY
    # --------------------------------------------------------

    async def _click_play_button(self, page: Page) -> bool:
        for frame in page.frames:
            for selector in PLAY_SELECTORS:
                try:
                    locator = frame.locator(selector)

                    for index in range(min(await locator.count(), 3)):
                        element = locator.nth(index)

                        if not await element.is_visible():
                            continue

                        await element.click(timeout=3000)
                        self._emit(Kind.PLAYER, f"Buton Play apăsat ({selector}).")
                        return True

                except PlaywrightError:
                    continue

        return False

    async def _force_play(self, page: Page) -> bool:
        """Fallback: apelează direct video.play() (la nevoie, fără sunet)."""
        for frame in page.frames:
            try:
                result = await frame.evaluate(JS_FORCE_PLAY)
            except PlaywrightError:
                continue

            if result == "playing":
                self._emit(Kind.PLAYER, "video.play() reușit.")
                return True

            if result == "muted":
                self._emit(Kind.PLAYER, "video.play() reușit doar fără sunet (muted).")
                return True

        return False

    def _stream_started(self) -> bool:
        return self._media_hits > 0

    async def _click_player_center(self, page: Page) -> bool:
        """Click în centrul ecranului (playerul acoperă tot iframe-ul).

        Playerul creează <video> abia după click; primul click poate deschide
        un popup publicitar (închis automat), de aceea reîncercăm.
        """
        width, height = await page.evaluate("() => [innerWidth, innerHeight]")
        x, y = width / 2, height / 2

        for attempt in range(1, CENTER_CLICK_ATTEMPTS + 1):
            await page.mouse.click(x, y)
            self._emit(
                Kind.PLAYER,
                f"Click în centrul playerului ({attempt}/{CENTER_CLICK_ATTEMPTS}).",
            )
            await page.wait_for_timeout(CENTER_CLICK_WAIT_MS)

            if self._stream_started():
                return True

        return False

    async def _play(self) -> None:
        page = await self._ensure_page()

        # Captura expirată sau epuizată: redarea pornită acum merită una nouă.
        if self._embed_url and not (self._embed_capture and self._embed_capture.active):
            await self._start_embed_capture(page, self._embed_url)

        # Dacă streamul rulează deja, un click suplimentar l-ar pune pe pauză.
        started = self._stream_started()

        if not started:
            started = await self._click_play_button(page) or await self._force_play(page)

        if not started:
            started = await self._click_player_center(page)

        if not started:
            self._emit(
                Kind.WARNING,
                "Nu am putut porni redarea automat. Poți apăsa Play manual în Chrome.",
            )

        await page.wait_for_timeout(PLAY_SETTLE_MS)
        await self._inspect_player()

    def play(self):
        return self.submit(self._play())

    async def _play_with_fallback(self, page: Page, stream_url: str, fallback_urls: list[str]) -> bool:
        """Încearcă să redă streamul principal; dacă nu merge, trece prin fallback-uri."""
        all_sources = [stream_url] + [u for u in fallback_urls if u.strip()]

        for index, url in enumerate(all_sources):
            label = "principal" if index == 0 else f"fallback {index}"
            self._emit(Kind.STATUS, f"Încerc sursa {label}: {shorten(url, 80)}")

            # Încearcă să pornești redarea pentru acest URL
            started = await self._click_play_button(page) or await self._force_play(page)

            if not started:
                started = await self._click_player_center(page)

            if started:
                self._emit(Kind.VERDICT, f"Redare pornită pe sursa {label}.", data=True)
                return True

            if index < len(all_sources) - 1:
                self._emit(
                    Kind.WARNING,
                    f"Sursa {label} nu a pornit. Încerc următoarea..."
                )

        self._emit(Kind.VERDICT, "Nicio sursă nu a pornit redarea.", data=False)
        return False

    def play_with_fallback(self, stream_url: str, fallback_urls: list[str]):
        return self.submit(self._play_with_fallback(self._page, stream_url, fallback_urls))

    async def _drive_playback(self, page: Page, capture: Capture, guard=None) -> None:
        """Pornește redarea într-un tab de captură și așteaptă manifestul (cu pauza de «așezare»).

        Comună canale-tv și TvTun. `guard` (opțional) e o coroutină apelată dacă nu a apărut
        niciun manifest de la sine, înainte de click-uri (ex.: verificarea paginii golite).
        """
        # Unele playere pornesc singure: dăm șansa manifestului să apară înainte de orice click.
        if await wait_manifest(capture, PLAYER_WAIT_MS / 1000):
            return await settle(capture)

        if guard is not None:
            await guard()

        started = capture.hits > 0 or await self._click_play_button(page) or await self._force_play(page)

        if not started:
            width, height = await page.evaluate("() => [innerWidth, innerHeight]")
            for _attempt in range(CENTER_CLICK_ATTEMPTS):
                await page.mouse.click(width / 2, height / 2)
                if await wait_manifest(capture, CENTER_CLICK_WAIT_MS / 1000):
                    break

        if await wait_manifest(capture, CAPTURE_MANIFEST_GRACE_S):
            await settle(capture)