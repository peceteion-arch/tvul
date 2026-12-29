"""Sursa canale-tv.net: citește lista de embed-uri și deschide canalele într-un iframe.

Pentru un site nou: creează un fișier asemănător în `sources/`, cu o clasă mixin
(vezi README) și adaug-o în `tvtester/browser.py`.
"""

from __future__ import annotations

import asyncio
import itertools
import random
import time
from functools import partial
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..config import (
    AUTO_PLAY_ON_OPEN,
    EMBED_SELECTOR,
    EMBED_WAIT_MS,
    IFRAME_ID,
    PAGE_TIMEOUT_MS,
    PLAYER_WAIT_MS,
    REFRESH_VERIFY_WAIT_S,
    USE_CDP_OBSERVER,
    VERIFY_CANDIDATES,
)
from ..engine.capture import (
    HUMAN_DELAY_S,
    AntiBotDetected,
    Capture,
    check_antibot,
    close_page,
    pick_real_manifest,
)
from ..engine.cdp import CdpObserver
from ..engine.candidates import mask_url
from ..engine.embed_capture import EmbedCapture
from ..engine.media_probe import ProbeStatus
from ..engine.verification import probe_priority
from ..js import JS_READ_CHANNELS, JS_RELOAD_IFRAME, JS_REMOVE_IFRAME
from ..models import Channel, Kind
from ..util import first_line, is_http_url


# Ordinea capturilor verificate: un rezultat întârziat nu suprascrie o captură mai nouă.
_CAPTURE_IDS = itertools.count(1)

# Lista de canale se populează progresiv: se citește abia după ce numărul de
# elemente nu s-a mai schimbat `LIST_STABLE_S` secunde.
LIST_STABLE_S = 2.0
LIST_POLL_S = 0.25

# Cerințele canale-tv.net pentru embed: iframe fără `sandbox`, cu referrer.
# Toate atributele se pun ÎNAINTE de `src` și de inserarea în pagină.
JS_OPEN_IFRAME = """
([id, url]) => {
    document.getElementById(id)?.remove();

    const f = document.createElement('iframe');
    f.id = id;
    f.referrerPolicy = 'no-referrer-when-downgrade';
    f.allow = 'autoplay; encrypted-media; fullscreen; picture-in-picture';
    f.allowFullscreen = true;
    f.setAttribute('scrolling', 'no');
    f.setAttribute('frameborder', '0');
    f.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;border:0;' +
                      'z-index:2147483647;background:#000';
    f.src = url;
    document.body.appendChild(f);
}
"""


class CanaleTvMixin:
    """Metode specifice canale-tv.net (iframe cu embed, `input.embed-field`)."""

    _embed_capture: EmbedCapture | None = None  # captura activă de pe pagina principală
    _embed_url: str = ""                        # canalul încărcat în iframe
    _parent_url: str = ""                       # pagina de pe care s-au citit canalele

    # --------------------------------------------------------
    # READ CHANNELS
    # --------------------------------------------------------

    async def _read_channels(self) -> list[Channel]:
        page = await self._ensure_page()
        self._emit(Kind.STATUS, "Citesc lista canalelor...")

        try:
            await page.locator(EMBED_SELECTOR).first.wait_for(
                state="attached", timeout=EMBED_WAIT_MS
            )
        except PlaywrightError:
            self._emit(
                Kind.WARNING,
                f"Nu am găsit {EMBED_SELECTOR}. Deschide o pagină cu lista "
                "de canale și așteaptă să se încarce complet.",
            )
            self._emit(Kind.CHANNELS, data=[])
            return []

        rows = page.locator(EMBED_SELECTOR)
        await self._wait_list_stable(rows)

        # Ținută separat: `_main_url` se schimbă la orice pagină deschisă.
        self._parent_url = page.url
        raw = await rows.evaluate_all(JS_READ_CHANNELS)

        channels: list[Channel] = []
        seen: set[str] = set()
        duplicates = invalid = 0

        for item in raw:
            name = (item.get("name") or "").strip()
            url = (item.get("url") or "").strip()

            if not is_http_url(url):
                invalid += 1
                continue
            if url in seen:
                duplicates += 1
                continue

            seen.add(url)

            if not name:
                name = urlparse(url).path.rstrip("/").split("/")[-1] or url

            # Potrivirea cu catalogul (EPG, ordine, grup) se face în UI;
            # engine-ul raportează doar ce a găsit pe pagină.
            channels.append(
                Channel(name=name, url=url, display_label=name, tvg_name=name,
                        referer=self._parent_url)
            )

        self._emit(
            Kind.INFO,
            f"Lista de canale: elemente HTML={len(raw)}, URL valide={len(raw) - invalid}, "
            f"duplicate={duplicates}, URL invalide={invalid}, canale emise={len(channels)}",
        )
        self._emit(Kind.STATUS, f"Canale găsite: {len(channels)}")
        self._emit(Kind.CHANNELS, data=channels)
        return channels

    async def _wait_list_stable(self, rows) -> None:
        """Așteaptă ca numărul de elemente să nu se mai schimbe, cel mult `EMBED_WAIT_MS`."""
        started = changed = time.monotonic()
        deadline = started + EMBED_WAIT_MS / 1000
        count = await rows.count()

        while time.monotonic() - changed < LIST_STABLE_S:
            left = deadline - time.monotonic()
            if left <= 0:
                self._emit(
                    Kind.WARNING,
                    f"Lista de canale nu s-a stabilizat în {EMBED_WAIT_MS / 1000:g} s; "
                    f"citesc elementele disponibile ({count} la ultima verificare).",
                )
                return
            await asyncio.sleep(min(LIST_POLL_S, left))
            current = await rows.count()
            if current != count:
                count, changed = current, time.monotonic()

    def read_channels(self):
        return self.submit(self._read_channels())

    # --------------------------------------------------------

    async def _open_channel(self, channel_url: str, _retry: bool = True) -> None:
        if not is_http_url(channel_url):
            self._emit(Kind.ERROR, "URL invalid.")
            return

        page = await self._ensure_page()
        self._reset_session("embed")
        self._emit(Kind.STATUS, "Încarc canalul în iframe...")

        # Iframe-ul trebuie injectat într-o pagină de pe host-ul principal
        # (embed-urile verifică de obicei referrer-ul).
        parent = self._parent_url or self._main_url
        if urlparse(page.url).hostname != urlparse(parent).hostname and not await self._open_page(parent):
            return
        self._emit(Kind.INFO, f"Pagina părinte a iframe-ului: {page.url}")

        # Captura rămâne activă și după ce această metodă se termină.
        self._embed_url = channel_url
        await self._start_embed_capture(page, channel_url)

        try:
            await page.evaluate(JS_OPEN_IFRAME, [IFRAME_ID, channel_url])
        except PlaywrightError as exc:
            await self._stop_embed_capture()
            self._emit(Kind.ERROR, f"Nu am putut crea iframe-ul: {first_line(exc)}")
            return

        self._emit(Kind.STATUS, "Iframe creat. Aștept playerul...")
        await page.wait_for_timeout(PLAYER_WAIT_MS)

        if not await self._page_intact(page):
            await self._stop_embed_capture()
            if _retry and await self._learn_culprits():
                self._emit(Kind.STATUS, "Script blocat; reîncerc canalul...")
                await self._open_channel(channel_url, _retry=False)
            else:
                self._emit(Kind.VERDICT, "Pagina a fost golită de site", data=False)
            return

        if AUTO_PLAY_ON_OPEN:
            await self._play()
        else:
            await self._inspect_player()

    # --------------------------------------------------------
    # CAPTURA DE PE PAGINA EXISTENTĂ
    # --------------------------------------------------------

    async def _start_embed_capture(self, page: Page, channel_url: str) -> None:
        """Înlocuiește captura curentă cu una nouă pentru `channel_url`."""
        previous = self._embed_capture
        capture_id = self._begin_candidate_capture(channel_url)

        def verify(batch) -> None:
            self._report_candidates(current.capture, batch, channel_url, capture_id)

        current = EmbedCapture(page, channel_url, capture_id, verify)
        self._embed_capture = current
        if previous is not None:
            await previous.close()
        await current.start(self._context)

    async def _stop_embed_capture(self) -> None:
        current, self._embed_capture = self._embed_capture, None
        if current is not None:
            await current.close()

    def _report_candidates(self, capture: Capture, batch: list, channel_url: str,
                           capture_id: int) -> None:
        """Verifică un lot și îl raportează în log (URL mascat; `url_full` e originalul)."""
        urls = {c.url for c in batch}
        cands = [c for c in self._candidate_dicts(capture) if c["url_full"] in urls]
        self._verify_candidates(capture, cands, channel_url, capture_id, batch, embed=True)
        self._emit(
            Kind.CANDIDATES,
            self._candidate_message(cands),
            data={"activity": "embed", "candidates": cands},
        )

    def open_channel(self, url: str):
        return self.submit(self._open_channel(url))


    async def _leave_and_open(self, url: str) -> bool:
        await self._stop_embed_capture()
        self._embed_url = ""
        return await self._open_page(url)

    def open_page(self, url: str):
        return self.submit(self._leave_and_open(url))

    async def _close_channel(self) -> None:
        page = await self._ensure_page()
        await self._stop_embed_capture()
        self._embed_url = ""
        removed = await page.evaluate(JS_REMOVE_IFRAME, IFRAME_ID)
        self._emit(Kind.STATUS, "Player închis." if removed else "Niciun player deschis.")

    def close_channel(self):
        return self.submit(self._close_channel())

    async def _reload_channel(self) -> None:
        page = await self._ensure_page()

        # Captura nouă pornește înaintea reîncărcării, ca să nu piardă primele cereri.
        if self._embed_url:
            await self._start_embed_capture(page, self._embed_url)

        if await page.evaluate(JS_RELOAD_IFRAME, IFRAME_ID):
            self._repeat_counts.clear()
            self._emit(Kind.STATUS, "Iframe reîncărcat.")
        else:
            await self._stop_embed_capture()
            self._embed_url = ""
            await self._open_page(self._parent_url or self._main_url)

    def reload_channel(self):
        return self.submit(self._reload_channel())

    # --------------------------------------------------------
    # CAPTURĂ ÎN TAB PROPRIU (pentru reîmprospătarea în masă)
    # --------------------------------------------------------

    @staticmethod
    def _candidate_dicts(capture: Capture) -> list[dict]:
        """Serișcizează candidații: `url` e mascat la afișare/log, `url_full`
        e URL-ul original (pentru validarea ulterioară — pasul FFprobe).

        `initiator_url` și `frame_url` pot conține tokenuri; sunt mascate la
        fel. `referer` NU e mascat (e public, nu un secret).
        """
        out: list[dict] = []
        for c in capture.candidates:
            out.append({
                "url": mask_url(c.url),
                "url_full": c.url,
                # Referer e de asemenea un URL: parametii sensibili din query
                # (token/sig/...) se maschează; origin+path rămân (cerința 4, pas5).
                "referer": mask_url(c.referer),
                "method": c.method,
                "status": c.status,
                "content_type": c.content_type,
                "resource_type": c.resource_type,
                "frame_url": mask_url(c.frame_url),
                "initiator_url": mask_url(c.initiator_url),
            })
        return out

    def _begin_candidate_capture(self, channel_url: str) -> int:
        """Anunță o captură nouă (chiar dacă nu va găsi candidați) și îi dă ID-ul."""
        capture_id = next(_CAPTURE_IDS)
        self._emit(
            Kind.CANDIDATE_CAPTURE_STARTED,
            data={"channel_url": channel_url, "capture_id": capture_id},
        )
        return capture_id

    def _verify_candidates(self, capture: Capture, cands: list[dict], channel_url: str,
                           capture_id: int, batch: list | None = None,
                           embed: bool = False) -> None:
        """Pornește verificarea în fundal, fără să aștepte rezultatele.

        Fiecare dict primește `probe` (Future cu `VerifiedCandidate`), iar fiecare
        rezultat ajunge și în coada de evenimente, ca `CANDIDATE_RESULT`.
        """
        if not VERIFY_CANDIDATES or self._verification is None or self._closing:
            return
        futures = self._verification.submit(capture.candidates if batch is None else batch)
        for item in cands:
            if item["url_full"] not in futures:
                continue  # n-a fost trimis în acest lot
            item["probe"] = futures[item["url_full"]]
            item["probe"].add_done_callback(
                partial(self._emit_probe_result, channel_url, capture_id, embed)
            )

    def _emit_probe_result(self, channel_url: str, capture_id: int, embed: bool, future) -> None:
        if future.cancelled() or self._closing:
            return
        verified = future.result()
        if verified.result.reason == "cancelled":
            return
        self._emit(
            Kind.CANDIDATE_RESULT,
            # `embed`: captură de pe pagina Embed (nu reîmprospătare / monitorizare).
            data={"channel_url": channel_url, "capture_id": capture_id, "verified": verified,
                  "embed": embed},
        )

    @staticmethod
    def _candidate_message(cands: list[dict]) -> str:
        """Mesajul uman de log: doar URL-uri mascate (cerința 5, pas4)."""
        return (
            f"{len(cands)} candidate stream descoperite: "
            + "; ".join(f"{c['resource_type']} [{c['status']}] {c['url']}"
                       for c in cands[:5])
        )

    async def _capture_stream(self, channel_url: str, timeout_s: float = 45.0) -> dict:
        """Deschide canalul într-un TAB NOU, prinde streamul și ÎNCHIDE tabul.

        Merge în paralel cu alte capturi (fiecare are tab și stare proprii) și nu atinge
        tabul principal. Tabul se închide mereu (timeout, eroare sau anulare).
        Întoarce {"url", "referer", "reason"}; `url` gol = nimic prins, `reason` spune de ce.
        """
        result = {"url": "", "referer": "", "reason": "", "candidates": []}

        if not is_http_url(channel_url):
            result["reason"] = "URL invalid"
            return result
        if self._context is None or self._closing:
            result["reason"] = "Chrome nu rulează"
            return result

        capture = Capture()
        capture_id = self._begin_candidate_capture(channel_url)
        page: Page | None = None

        try:
            page = await self._context.new_page()  # fără opener => nu e închis ca popup
            page.on("response", capture.on_response)
            if USE_CDP_OBSERVER:
                try:
                    await capture.attach_cdp(self._context, page)
                except Exception:  # noqa: BLE001 - CDP indisponibil: Playwright singur
                    pass
            await asyncio.wait_for(self._capture_flow(page, capture, channel_url), timeout=timeout_s)
        except asyncio.TimeoutError:
            result["reason"] = f"timp depășit ({timeout_s:g} s)"
        except AntiBotDetected as exc:
            # Prefixul e contractul cu planificatorul: «anti-bot» => pauză lungă pentru toate capturile.
            result["reason"] = f"anti-bot: {exc}"
        except PlaywrightError as exc:
            result["reason"] = first_line(exc)
        finally:
            await capture.detach_cdp()
            await close_page(page)

        url, referer, why = await pick_real_manifest(self._context, capture)
        if url:
            result.update(url=url, referer=referer, reason="")
        elif not result["reason"]:
            result["reason"] = why
        # Candidați alternativi (HLS/DASH + XHR/FETCH HTML), păstrați pentru pasul de
        # alegea (FFprobe). NU se suprascrie URL-ul din catalog aici — doar se raportează.
        # `url` e mascat la log; `url_full` e URL-ul original pentru validare.
        result["candidates"] = self._candidate_dicts(capture)
        # Fără manifest .m3u8/.mpd (ex. playlist `.htm`): adresa o dă verificarea.
        playlists = [c for c in capture.candidates if probe_priority(c) == 0]
        batch = playlists if not url and playlists else None
        self._verify_candidates(capture, result["candidates"], channel_url, capture_id, batch)
        if not url and not result["reason"].startswith("anti-bot"):
            found = await self._first_valid_playlist(result["candidates"])
            if found is not None:
                result.update(url=found.url, referer=found.referer, reason="")
        return result

    async def _first_valid_playlist(self, cands: list[dict]):
        """Primul candidat decodat ca HLS/DASH, sau None după `REFRESH_VERIFY_WAIT_S`."""
        pending = {asyncio.wrap_future(c["probe"]) for c in cands if "probe" in c}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REFRESH_VERIFY_WAIT_S
        while pending and loop.time() < deadline:
            done, pending = await asyncio.wait(
                pending, timeout=deadline - loop.time(), return_when=asyncio.FIRST_COMPLETED
            )
            for future in done:
                if future.cancelled():
                    continue
                verified = future.result()
                result = verified.result
                if result.status is ProbeStatus.VALID and any(
                    name in result.format_name for name in ("hls", "dash")
                ):
                    return verified.candidate
        return None

    async def _capture_flow(self, page: Page, capture: Capture, channel_url: str) -> None:
        # Iframe-ul trebuie injectat într-o pagină de pe host-ul principal (referrer).
        parent = self._parent_url or self._main_url
        response = await page.goto(parent, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        await check_antibot(page, response)

        await asyncio.sleep(random.uniform(*HUMAN_DELAY_S))
        await page.evaluate(JS_OPEN_IFRAME, [IFRAME_ID, channel_url])

        async def guard() -> None:
            if not await page.evaluate("id => !!document.getElementById(id)", IFRAME_ID):
                raise PlaywrightError("site-ul a golit pagina (anti-DevTools); deschide canalul manual o dată")

        await self._drive_playback(page, capture, guard)

    def capture_stream(self, channel_url: str, timeout_s: float = 45.0):
        """Future cu {"url", "referer", "reason"}; `.cancel()` oprește captura și închide tabul."""
        return self.submit(self._capture_stream(channel_url, timeout_s))
