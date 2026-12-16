"""Sursa canale-tv.net: citește lista de embed-uri și deschide canalele într-un iframe.

Pentru un site nou: creează un fișier asemănător în `sources/`, cu o clasă mixin
(vezi README) și adaug-o în `tvtester/browser.py`.
"""

from __future__ import annotations

import asyncio
import itertools
import random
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
from ..js import JS_OPEN_IFRAME, JS_READ_CHANNELS, JS_RELOAD_IFRAME, JS_REMOVE_IFRAME
from ..models import Channel, Kind
from ..util import first_line, is_http_url


# Ordinea capturilor verificate: un rezultat întârziat nu suprascrie o captură mai nouă.
_CAPTURE_IDS = itertools.count(1)


class CanaleTvMixin:
    """Metode specifice canale-tv.net (iframe cu embed, `input.embed-field`)."""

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

        raw = await page.locator(EMBED_SELECTOR).evaluate_all(JS_READ_CHANNELS)

        channels: list[Channel] = []
        seen: set[str] = set()

        for item in raw:
            name = (item.get("name") or "").strip()
            url = (item.get("url") or "").strip()

            if not is_http_url(url) or url in seen:
                continue

            seen.add(url)

            if not name:
                name = urlparse(url).path.rstrip("/").split("/")[-1] or url

            # Potrivirea cu catalogul (EPG, ordine, grup) se face în UI;
            # engine-ul raportează doar ce a găsit pe pagină.
            channels.append(
                Channel(name=name, url=url, display_label=name, tvg_name=name,
                        referer=self._main_url)
            )

        self._emit(Kind.STATUS, f"Canale găsite: {len(channels)}")
        self._emit(Kind.CHANNELS, data=channels)
        return channels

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
        current_host = urlparse(page.url).hostname
        main_host = urlparse(self._main_url).hostname
        if current_host != main_host and not await self._open_page(self._main_url):
            return

        # Un colector de capturi dedicat acestui canal: păstrează manifestele
        # (compatibilitate STREAM) și candidații alternativi (HLS/DASH + XHR/FETCH
        # HTML). Dacă CDP e disponibil, completează initiator URL și alte metadate.
        # Tabul principal e partajat între deschideri, deci handlerul de response
        # și sesiunea CDP se dezasocierează mereu la final (fără a afecta verdictul
        # playerului deja emis).
        capture = Capture()
        capture_id = self._begin_candidate_capture(channel_url)
        page.on("response", capture.on_response)
        cdp_attached = False
        try:
            if USE_CDP_OBSERVER and self._context is not None:
                try:
                    cdp_attached = await capture.attach_cdp(self._context, page)
                except Exception:  # noqa: BLE001
                    cdp_attached = False

            try:
                await page.evaluate(JS_OPEN_IFRAME, [IFRAME_ID, channel_url])
            except PlaywrightError as exc:
                self._emit(Kind.ERROR, f"Nu am putut crea iframe-ul: {first_line(exc)}")
                return

            self._emit(Kind.STATUS, "Iframe creat. Aștept playerul...")
            await page.wait_for_timeout(PLAYER_WAIT_MS)

            if not await self._page_intact(page):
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

            # Raportează candidații descoperiți (fără a suprascrie catalogul).
            # Verdictul playerului nu e afectat — e doar o informare adițională.
            # URL-urile sunt mascate în mesajul de log (cerința 5, pas4);
            # `url_full` din `data` păstrează URL-ul original pentru validare.
            cands = self._candidate_dicts(capture)
            self._verify_candidates(capture, cands, channel_url, capture_id)
            if cands:
                self._emit(
                    Kind.CANDIDATES,
                    self._candidate_message(cands),
                    data={"activity": "embed", "candidates": cands},
                )
        finally:
            # Curățăm CDP și handlerul Playwright de pe tab (se redeschide la
            # următoarea deschidere). Dacă `page` a fost închis între `evaluate`
            # și `finally` (de alt thread / anti-DevTools), `remove_listener` /
            # `detach_cdp` ar ridica PlaywrightError — îl înghitim.
            if cdp_attached:
                try:
                    await capture.detach_cdp()
                except Exception:  # noqa: BLE001
                    pass
            try:
                page.remove_listener("response", capture.on_response)
            except PlaywrightError:
                pass

    def open_channel(self, url: str):
        return self.submit(self._open_channel(url))


    async def _close_channel(self) -> None:
        page = await self._ensure_page()
        removed = await page.evaluate(JS_REMOVE_IFRAME, IFRAME_ID)
        self._emit(Kind.STATUS, "Player închis." if removed else "Niciun player deschis.")

    def close_channel(self):
        return self.submit(self._close_channel())

    async def _reload_channel(self) -> None:
        page = await self._ensure_page()

        if await page.evaluate(JS_RELOAD_IFRAME, IFRAME_ID):
            self._repeat_counts.clear()
            self._emit(Kind.STATUS, "Iframe reîncărcat.")
        else:
            await self._open_page(self._main_url)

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
                           capture_id: int) -> None:
        """Pornește verificarea în fundal, fără să aștepte rezultatele.

        Fiecare dict primește `probe` (Future cu `VerifiedCandidate`), iar fiecare
        rezultat ajunge și în coada de evenimente, ca `CANDIDATE_RESULT`.
        """
        if not VERIFY_CANDIDATES or self._verification is None or self._closing:
            return
        futures = self._verification.submit(capture.candidates)
        for item in cands:
            item["probe"] = futures[item["url_full"]]
            item["probe"].add_done_callback(
                partial(self._emit_probe_result, channel_url, capture_id)
            )

    def _emit_probe_result(self, channel_url: str, capture_id: int, future) -> None:
        if future.cancelled() or self._closing:
            return
        verified = future.result()
        if verified.result.reason == "cancelled":
            return
        self._emit(
            Kind.CANDIDATE_RESULT,
            data={"channel_url": channel_url, "capture_id": capture_id, "verified": verified},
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
        self._verify_candidates(capture, result["candidates"], channel_url, capture_id)
        return result

    async def _capture_flow(self, page: Page, capture: Capture, channel_url: str) -> None:
        # Iframe-ul trebuie injectat într-o pagină de pe host-ul principal (referrer).
        response = await page.goto(self._main_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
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
