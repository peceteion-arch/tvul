"""Playerul cu buton de deblocare și două surse: deblocare, PLAY real, schimbarea sursei.

Se apasă numai controale identificate în DOM: fără click în centrul paginii și fără
`video.play()`.
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..js import JS_VIDEO_STATE
from ..models import Kind
from ..util import first_line
from .fallback_probe import is_ad

def _in_ad(frame) -> bool:
    """Frame de reclamă sau copil al unuia (inclusiv `about:blank`)."""
    while frame is not None:
        if is_ad(frame.url):
            return True
        frame = frame.parent_frame
    return False


# Pentru diagnostic când PLAY nu e găsit: ce se poate apăsa în frame.
_CLICKABLE_JS = """() => [...document.querySelectorAll(
    'button, video, [role=button], [onclick], [id*=play i], [class*=play i]')]
    .filter(e => e.getBoundingClientRect().width > 0).slice(0, 12)
    .map(e => e.cloneNode(false).outerHTML.slice(0, 160))"""

GATE = "#playerGateBtn"
CONTROLS = "#playerControls"
PLAYER = "#iframePlayer, #videoPlayer"
SOURCE_2 = '.source-button-tv[data-index="1"]'

GATE_WAIT_S = 8.0        # fără buton în acest timp => pagină obișnuită
CONTROL_WAIT_S = 15.0
PLAYER_SETTLE_S = 3.0
PLAY_CHECK_S = 6.0       # cât așteptăm efectul unui click pe PLAY

PLAY_CONTROLS = (
    ".jw-icon-display", ".jw-icon-playback", ".vjs-big-play-button", ".vjs-play-control.vjs-paused",
    ".plyr__control--overlaid", "[data-plyr='play']", ".fp-play", ".play-wrapper[data-poster]",
    "[data-playpause]", "#play", "#tvt-play", ".play-button", ".play-btn", ".btn-play",
    "[aria-label*='play' i]", "[title*='play' i]",
)

# Deblocarea și butoanele de sursă nu sunt PLAY; nici «player» / «playlist».
_NOT_PLAY_JS = """e => {
    if (e.closest('#playerGateBtn, .source-button-tv')) return true;
    const own = e.matches("#play, [class*='jw-'], [class*='vjs-'], [class*='plyr'], [data-playpause]");
    const label = (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '')
                + ' ' + e.id + ' ' + e.className;
    return !own && !/play(?!er|list)/i.test(label);
}"""


class GatedPlayer:
    def __init__(self, page: Page, emit, hits) -> None:
        self.page = page
        self._emit = emit
        self._hits = hits   # câte cereri media s-au văzut până acum

    def log(self, text: str) -> None:
        self._emit(Kind.PLAYER, f"[FALLBACK] {text}")

    async def has_gate(self) -> bool:
        try:
            await self.page.locator(GATE).wait_for(state="visible", timeout=GATE_WAIT_S * 1000)
            return True
        except PlaywrightError:
            return False

    async def unlock(self) -> str:
        """Un singur click pe deblocare. Întoarce motivul eșecului sau ""."""
        gate = self.page.locator(GATE)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONTROL_WAIT_S
        while not await gate.is_enabled():
            if loop.time() > deadline:
                return "butonul de deblocare a rămas inactiv"
            await asyncio.sleep(0.3)
        try:
            await gate.click(timeout=5000)
            self.log("Deblocare apăsată (o singură dată).")
            await self.page.locator(CONTROLS).wait_for(state="visible",
                                                       timeout=CONTROL_WAIT_S * 1000)
        except PlaywrightError as exc:
            return f"deblocarea nu a afișat controalele: {first_line(exc)}"
        await self.wait_player()
        return ""

    async def wait_player(self) -> None:
        try:
            await self.page.locator(PLAYER).first.wait_for(state="attached",
                                                           timeout=CONTROL_WAIT_S * 1000)
        except PlaywrightError as exc:
            self.log(f"Playerul nu a apărut: {first_line(exc)}")
        await asyncio.sleep(PLAYER_SETTLE_S)

    async def select_second(self) -> str:
        try:
            await self.page.locator(SOURCE_2).first.click(timeout=CONTROL_WAIT_S * 1000)
        except PlaywrightError as exc:
            return f"butonul Sursa 2 nu poate fi apăsat: {first_line(exc)}"
        self.log("Sursa 2 selectată.")
        await self.wait_player()
        return ""

    async def _videos(self) -> list[tuple[int, dict]]:
        found = []
        for number, frame in enumerate(self.page.frames):
            if _in_ad(frame):
                continue        # o reclamă care rulează nu înseamnă că playerul merge
            try:
                states = await frame.evaluate(JS_VIDEO_STATE)
            except PlaywrightError:
                continue
            found.extend((number, state) for state in states)
        return found

    async def playing(self) -> bool:
        before = await self._videos()
        await asyncio.sleep(0.8)
        after = await self._videos()
        return any(
            n1 == n2 and not now["paused"] and now["readyState"] >= 2
            and now["currentTime"] > old["currentTime"]
            for (n1, old), (n2, now) in zip(before, after)
        )

    async def _find_control(self):
        for frame in self.page.frames:
            if _in_ad(frame):
                continue
            for selector in PLAY_CONTROLS:
                try:
                    locator = frame.locator(selector)
                    for index in range(min(await locator.count(), 5)):
                        element = locator.nth(index)
                        if await element.is_visible() and not await element.evaluate(_NOT_PLAY_JS):
                            return element, f"{selector} în {frame.url}"
                except PlaywrightError:
                    continue
        # Controale native HTML5: click chiar pe elementul video oprit.
        for frame in self.page.frames:
            if _in_ad(frame):
                continue
            try:
                video = frame.locator("video[controls]").first
                if await video.count() and await video.is_visible() \
                        and await video.evaluate("v => v.paused"):
                    return video, f"video cu controale native în {frame.url}"
            except PlaywrightError:
                continue
        return None, ""

    async def _describe_frames(self) -> None:
        for frame in self.page.frames:
            if _in_ad(frame):
                continue
            try:
                found = await frame.evaluate(_CLICKABLE_JS)
            except PlaywrightError:
                continue
            self.log(f"Elemente în {frame.url}: " + (" | ".join(found) or "niciunul"))

    async def press_play(self) -> None:
        """PLAY real; a doua încercare numai dacă primul click n-a pornit nimic (popup)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONTROL_WAIT_S
        for attempt in (1, 2):
            while True:
                if await self.playing():
                    self.log("Playerul este deja în redare; nu mai apăs PLAY.")
                    return
                element, where = await self._find_control()
                if element is not None or loop.time() > deadline:
                    break
                await asyncio.sleep(0.5)
            if element is None:
                self.log("PLAY negăsit: niciun control de redare vizibil în pagină sau iframe-uri.")
                await self._describe_frames()
                return
            hits = self._hits()
            try:
                await element.click(timeout=5000)
            except PlaywrightError as exc:
                self.log(f"PLAY inaccesibil ({where}): {re.sub(chr(10), ' ', first_line(exc))}")
                return
            self.log(f"PLAY apăsat (încercarea {attempt}): {where}")
            end = loop.time() + PLAY_CHECK_S
            while loop.time() < end:
                if await self.playing() or self._hits() > hits:
                    return
                await asyncio.sleep(0.3)
        self.log("După PLAY playerul nu a pornit și nu a apărut trafic media.")
