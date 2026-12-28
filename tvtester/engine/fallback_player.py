"""Playerul cu buton de deblocare și două surse: deblocare, PLAY real, schimbarea sursei.

Se apasă controale identificate în DOM; numai dacă nu există niciunul, se face un
singur click în centrul iframe-ului playerului. Fără `video.play()`. Un control blocat (overlay, inactiv, ascuns) nu este un defect al
sursei: pagina rămâne deschisă și se așteaptă intervenția utilizatorului.
"""

from __future__ import annotations

import asyncio
import time

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..js import JS_VIDEO_STATE
from ..models import Kind
from ..util import first_line
from .fallback_probe import clean_url, is_ad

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
FRAME = "#iframePlayer"
VIDEO = "#videoPlayer"
SOURCE = '.source-button-tv[data-index="{}"]'

GATE_WAIT_S = 8.0        # fără buton în acest timp => pagină obișnuită
CONTROL_WAIT_S = 15.0
PLAYER_SETTLE_S = 3.0
PLAY_CHECK_S = 6.0       # cât așteptăm efectul unui click pe PLAY
ACCESS_WAIT_S = 300.0    # cât așteptăm, în total pe o pagină, intervenția utilizatorului
ACCESS_POLL_S = 0.5
TRIAL_CLICK_S = 1.0      # verificarea «se poate apăsa?», fără click real
MAX_ACCESS_CLICKS = 2    # nu redeschidem la nesfârșit ce utilizatorul a închis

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


# Ce se află peste centrul controlului: nimic, o piesă a playerului sau un overlay extern.
_COVER_JS = """e => {
    const r = e.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    if (!top || top === e || e.contains(top)) return '';
    const own = top.closest('#playerGate, #playerControls');
    return (own ? 'element al playerului: ' : 'overlay extern: ') + top.tagName.toLowerCase()
        + (top.id ? '#' + top.id : '') + (top.classList.length ? '.' + top.classList[0] : '');
}"""


# În interiorul iframe-ului: ce ar primi clickul din centru.
_INNER_TARGET_JS = """() => {
    const top = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
    return top && (top.tagName === 'IFRAME' ? top : top.closest('a[href]'));
}"""


class AccessUnavailable(Exception):
    """Playerul nu a devenit accesibil la timp. Nu spune nimic despre stream."""


class AccessClock:
    """Timpul petrecut așteptând utilizatorul; nu se scade din limita de verificare."""

    def __init__(self) -> None:
        self._total = 0.0
        self._since: float | None = None

    def start(self) -> None:
        if self._since is None:
            self._since = time.monotonic()

    def stop(self) -> None:
        if self._since is not None:
            self._total += time.monotonic() - self._since
            self._since = None

    def spent(self) -> float:
        running = 0.0 if self._since is None else time.monotonic() - self._since
        return self._total + running


class GatedPlayer:
    def __init__(self, page: Page, emit, hits, clock: AccessClock | None = None,
                 on_wait=lambda reason: None) -> None:
        self.page = page
        self._emit = emit
        self._hits = hits   # câte cereri media s-au văzut până acum
        self.clock = clock or AccessClock()
        self.on_wait = on_wait      # motivul când începe așteptarea, "" când se termină
        self._waiting = False

    def log(self, text: str) -> None:
        self._emit(Kind.PLAYER, f"[FALLBACK] {text}")

    async def has_gate(self) -> bool:
        """Butonul există în pagină, chiar dacă momentan e ascuns de altceva."""
        try:
            await self.page.locator(GATE).wait_for(state="attached", timeout=GATE_WAIT_S * 1000)
            return True
        except PlaywrightError:
            return False

    # ---------- acces ----------

    async def _blocker(self, element) -> str:
        """"" dacă un click ar reuși acum; altfel de ce nu."""
        try:
            if not await element.count() or not await element.is_visible():
                return "butonul nu este vizibil"
            if not await element.is_enabled():
                return "butonul este inactiv"
            await element.click(trial=True, timeout=TRIAL_CLICK_S * 1000)
            return ""
        except PlaywrightError as exc:
            try:
                cover = await element.evaluate(_COVER_JS, timeout=1000)
            except PlaywrightError:
                cover = ""
            return f"acoperit de {cover}" if cover else first_line(exc)

    async def _wait(self, reason: str) -> None:
        if not self._waiting:
            self._waiting = True
            self.clock.start()
            self._emit(Kind.WARNING, f"[FALLBACK] Aștept intervenția ta în Chrome: {reason}. "
                                     "Pagina rămâne deschisă.")
            self.on_wait(reason)
            try:
                await self.page.bring_to_front()
            except PlaywrightError:
                pass
        if self.clock.spent() >= ACCESS_WAIT_S:
            raise AccessUnavailable(f"{reason} (am așteptat {ACCESS_WAIT_S:g} s)")
        await asyncio.sleep(ACCESS_POLL_S)

    def _resume(self) -> None:
        if self._waiting:
            self._waiting = False
            self.clock.stop()
            self.on_wait("")
            self.log("Așteptare încheiată.")

    async def _reached(self, ready, seconds: float) -> bool:
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while True:
            if await ready():
                return True
            if loop.time() >= end:
                return False
            await asyncio.sleep(0.2)

    async def _access(self, selector: str, ready, before_click) -> None:
        """Apasă controlul când chiar se poate și revine abia când `ready()` e adevărat.

        Dacă utilizatorul face singur pasul, nu se mai apasă nimic.
        """
        button = self.page.locator(selector).first
        clicks, ineffective = 0, False
        try:
            while True:
                if self.page.is_closed():
                    raise AccessUnavailable("tabul a fost închis")
                if await ready():
                    return
                blocked = await self._blocker(button)
                if blocked:
                    ineffective = False     # după deblocare merită o nouă încercare
                elif not ineffective and clicks < MAX_ACCESS_CLICKS:
                    self._resume()
                    before_click()
                    clicks += 1
                    try:
                        await button.click(timeout=5000)
                        self.log(f"Click pe {selector}.")
                        if await self._reached(ready, CONTROL_WAIT_S):
                            return
                        blocked = "clickul nu a avut efect"
                    except PlaywrightError as exc:
                        blocked = first_line(exc)
                    ineffective = True
                else:
                    blocked = "clickul nu a avut efect"
                await self._wait(f"{selector}: {blocked}")
        finally:
            self._resume()

    async def unlock(self, before_click=lambda: None) -> None:
        controls = self.page.locator(CONTROLS)
        await self._access(GATE, controls.is_visible, before_click)
        self.log("Playerul este deblocat; comenzile sunt vizibile.")

    async def select_source(self, index: int, before_click=lambda: None) -> None:
        """Selectează sursa și confirmă că playerul chiar a primit-o (nu și că redă)."""
        selector = SOURCE.format(index)
        button = self.page.locator(selector).first
        frame = self.page.locator(FRAME)
        expected, kind = "", ""
        if await button.count():
            expected, kind = await button.evaluate(
                "e => { try { return [atob(e.dataset.url || ''), e.dataset.kind || ''] }"
                " catch (_) { return ['', e.dataset.kind || ''] } }")

        async def current() -> str:
            return (await frame.get_attribute("src") or "") if await frame.count() else ""

        before = await current()

        async def active(css: str) -> bool:
            return await self.page.locator(css + ".active").count() > 0

        async def ready() -> bool:
            if not await self.page.locator(CONTROLS).is_visible():
                return False
            if kind == "hls":
                return await active(selector) and await self.page.locator(VIDEO).is_visible()
            src = await current()
            if src in ("", "about:blank"):
                return False
            if expected:
                return src == expected
            if await active(selector):
                return True
            # Fără `data-url`: prima sursă e implicită, următoarea trebuie să schimbe iframe-ul.
            return not await active(".source-button-tv") if index == 0 else src != before

        # Sursa 1 este încărcată de deblocare, cu o mică întârziere: nu o apăsăm degeaba.
        if not (index == 0 and await self._reached(ready, PLAYER_SETTLE_S)):
            await self._access(selector, ready, before_click)
        where = clean_url(await current()) if kind != "hls" else VIDEO
        self.log(f"Sursa {index + 1} selectată; player confirmat: {where}")
        await asyncio.sleep(PLAYER_SETTLE_S)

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

    async def _controls(self):
        for frame in self.page.frames:
            if _in_ad(frame):
                continue
            for selector in PLAY_CONTROLS:
                try:
                    locator = frame.locator(selector)
                    for index in range(min(await locator.count(), 5)):
                        element = locator.nth(index)
                        if await element.is_visible() and not await element.evaluate(_NOT_PLAY_JS):
                            yield element, f"{selector} în {frame.url}"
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
                    yield video, f"video cu controale native în {frame.url}"
            except PlaywrightError:
                continue

    async def _find_control(self):
        """(element, unde, motivul blocării); preferă primul control care poate fi apăsat."""
        covered = (None, "", "")
        async for element, where in self._controls():
            blocked = await self._blocker(element)
            if not blocked:
                return element, where, ""
            if covered[0] is None:
                covered = (element, where, blocked)
        return covered

    async def _describe_frames(self) -> None:
        for frame in self.page.frames:
            if _in_ad(frame):
                continue
            try:
                found = await frame.evaluate(_CLICKABLE_JS)
            except PlaywrightError:
                continue
            self.log(f"Elemente în {frame.url}: " + (" | ".join(found) or "niciunul"))

    # ---------- click unic în centrul iframe-ului ----------

    async def _inner_blocker(self, iframe) -> str:
        """Reclamă sau link în centrul iframe-ului (și al iframe-urilor din centru)."""
        element = await iframe.element_handle()
        while element is not None:
            frame = await element.content_frame()
            if frame is None:
                return "conținutul iframe-ului nu poate fi verificat"
            if _in_ad(frame):
                return "în centru este un iframe publicitar"
            target = (await frame.evaluate_handle(_INNER_TARGET_JS)).as_element()
            if target is None:
                return ""
            if await target.evaluate("e => e.tagName") != "IFRAME":
                return "în centrul iframe-ului este un link"
            element = target
        return ""

    async def _center_of_frame(self) -> tuple[tuple[float, float] | None, str]:
        """(punctul de click, "") sau (None, de ce nu se apasă)."""
        iframe = self.page.locator(FRAME)
        if not await iframe.count():
            return None, "iframe-ul nu există"
        if not await iframe.is_visible():
            return None, "iframe-ul este ascuns"
        await iframe.scroll_into_view_if_needed(timeout=3000)
        box = await iframe.bounding_box()
        if not box or box["width"] < 2 or box["height"] < 2:
            return None, "iframe-ul nu are dimensiuni valide"
        cover = await iframe.evaluate(_COVER_JS, timeout=1000)
        if cover:
            return None, f"iframe acoperit de {cover}"
        problem = await self._inner_blocker(iframe)
        if problem:
            return None, problem
        return (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2), ""

    async def _click_frame_center(self, since: int) -> None:
        """Cel mult UN click real în centrul iframe-ului; nu se repetă."""
        if self._hits() > since:
            self.log("Click în centru neexecutat: există deja trafic media "
                     "(un click ar putea opri redarea).")
            return
        try:
            point, problem = await self._center_of_frame()
            if point is None:
                self.log(f"Click în centru neexecutat: {problem}.")
                return
            hits = self._hits()
            await self.page.mouse.click(*point)
        except PlaywrightError as exc:
            self.log(f"Click în centru eșuat: {first_line(exc)}")
            return
        self.log(f"Click unic în centrul iframe-ului executat "
                 f"(x={point[0]:.0f}, y={point[1]:.0f}).")
        loop = asyncio.get_running_loop()
        end = loop.time() + PLAY_CHECK_S
        while loop.time() < end:
            if await self.playing():
                self.log("Redare confirmată după clickul în centru.")
                return
            await asyncio.sleep(0.3)
        traffic = " A apărut trafic media." if self._hits() > hits else ""
        self.log("S-a încercat un singur click în centrul iframe-ului; "
                 f"pornirea redării nu a fost confirmată.{traffic}")

    async def press_play(self, since: int) -> str:
        """PLAY real; a doua încercare numai dacă primul click n-a pornit nimic (popup).

        `since` = cererile media văzute înainte de sursa curentă. Întoarce "" sau de
        ce PLAY a rămas inaccesibil (nu este un verdict asupra sursei).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONTROL_WAIT_S
        attempt = 1
        try:
            while attempt <= 2:
                if self.page.is_closed():
                    raise AccessUnavailable("tabul a fost închis")
                if await self.playing():
                    self.log("Playerul este deja în redare; nu mai apăs PLAY.")
                    return ""
                element, where, blocked = await self._find_control()
                if element is None:
                    if loop.time() > deadline:
                        self.log("PLAY negăsit: niciun control de redare vizibil "
                                 "în pagină sau iframe-uri.")
                        await self._describe_frames()
                        if attempt == 1:    # niciun control nu a fost apăsat
                            await self._click_frame_center(since)
                        return ""
                    await asyncio.sleep(0.5)
                    continue
                if not blocked:
                    hits = self._hits()
                    try:
                        await element.click(timeout=5000)
                    except PlaywrightError as exc:
                        blocked = first_line(exc)
                if blocked:
                    if self._hits() > since:
                        self.log(f"PLAY acoperit, dar există deja trafic media ({where}).")
                        return ""
                    await self._wait(f"PLAY inaccesibil ({where}): {blocked}")
                    deadline = loop.time() + CONTROL_WAIT_S
                    continue
                self._resume()
                self.log(f"PLAY apăsat (încercarea {attempt}): {where}")
                attempt += 1
                end = loop.time() + PLAY_CHECK_S
                while loop.time() < end:
                    if await self.playing() or self._hits() > hits:
                        return ""
                    await asyncio.sleep(0.3)
            self.log("După PLAY playerul nu a pornit și nu a apărut trafic media.")
            return ""
        except AccessUnavailable as exc:
            return str(exc)
        finally:
            self._resume()
