"""Piese comune pentru capturile în TAB PROPRIU (canale-tv, TvTun): fără stare partajată.

Fiecare captură își are tabul și obiectul `Capture`; nimic nu se amestecă între capturi paralele
și tabul principal rămâne neatins.
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Page

from ..config import DECOY_MARKERS, MANIFEST_RE, SEGMENT_RE
from ..models import StreamCandidate
from .candidates import CandidateCollector, is_candidate_response, mask_url
from .cdp import CdpCorrelator, CdpObserver

# După primul manifest mai așteptăm puțin: câștigă ultimul manifest valid
# (la fel ca în tabul Embed, unde contează ultimul eveniment STREAM).
CAPTURE_SETTLE_S = 2.5
CAPTURE_MANIFEST_GRACE_S = 6.0   # cât mai așteptăm un manifest după ce am încercat să pornim redarea
HUMAN_DELAY_S = (0.8, 2.5)       # pauză aleatorie înainte de a acționa pe pagină (nu intrăm ca un robot)

# Semne clare de protecție anti-bot (Cloudflare etc.).
ANTIBOT_STATUSES = frozenset({403, 429})
ANTIBOT_TITLE_RE = re.compile(
    r"just a moment|attention required|verify you are human|checking your browser|"
    r"access denied|are you a robot|captcha|ddos protection",
    re.IGNORECASE,
)


class AntiBotDetected(Exception):
    """Site-ul a răspuns cu o pagină de verificare / blocare, nu cu pagina normală."""


async def check_antibot(page: Page, response) -> None:
    """Ridică AntiBotDetected dacă pagina abia încărcată e o blocare sau o verificare."""
    if response is not None and response.status in ANTIBOT_STATUSES:
        raise AntiBotDetected(f"HTTP {response.status} pe pagina principală")
    title = await page.title()
    if ANTIBOT_TITLE_RE.search(title or ""):
        raise AntiBotDetected(f"pagină de verificare («{title[:50]}»)")


class Capture:
    """Starea izolată a unei capturi (un tab)."""

    def __init__(self) -> None:
        self.manifests: list[tuple[str, str]] = []  # (url, referer), în ordinea apariției
        self.hits = 0                                # manifeste + segmente observate
        self.first_manifest = asyncio.Event()
        self._seen: set[str] = set()
        # Candidați alternativi de stream (HLS/DASH + XHR/FETCH HTML); NU suprascriu catalogul.
        self._candidates = CandidateCollector()
        # Corelarea CDP (initiator, redirect) — e partajată cu CdpObserver.
        self._correlator = CdpCorrelator()
        self._cdp: CdpObserver | None = None

    @property
    def candidates(self) -> list[StreamCandidate]:
        """URL-uri alternative păstrate pentru captură (HLS/DASH + XHR/FETCH HTML)."""
        return self._candidates.candidates

    # --- Observare CDP (metadate suplimentare: initiator, redirect-uri) ---

    async def attach_cdp(self, context, page: Page) -> bool:
        """Deschide o sesiune CDP pe pagina existentă (nu pornim al doilea browser).

        Evenimentele `Network.responseReceived` completează candidații păstrați
        deja de Playwright (prin `on_response`) cu `initiator_url`, `frame_url`
        și alte metadate, deduplicat după URL. Dacă CDP nu e disponibil,
        returnează `False` și restul fluxului funcționează.

        Păstrează și o mapare `frameId` → URL (prin `Page.getFrameTree`), ca
        `frame_url` să fie completat la `Network.responseReceived` (cerința 4
        din pas3). Dacă paginile s-au schimbat, `Capture` poate re-cheama
        `register_frames` (idempotent, no-op dacă CDP e inactiv).
        """
        observer = CdpObserver(self._correlator)
        self._cdp = observer
        observer.set_on_meta(self._on_cdp_meta)
        ok = await observer.attach(context, page)
        if ok:
            await self.register_frames(page)
        return ok

    async def register_frames(self, page: Page) -> None:
        """Reîmprospătează maparea `frameId` ↔ URL (cerința 4, pas3).

        Folosește `Page.getFrameTree` prin CDP pentru a primi `frameId`-ul
        opac al lui Chrome, corelat cu URL-ul real. Dacă CDP nu e activ sau
        nu e disponibil, e no-op (fără să ridice).
        """
        if self._cdp is None or self._cdp.session is None:
            return
        try:
            tree = await self._cdp.session.send("Page.getFrameTree")
            frames: list[dict[str, str]] = []

            def _walk(node: dict) -> None:
                child = node.get("frame") or {}
                if child.get("id"):
                    frames.append({"frameId": child["id"],
                                   "url": child.get("url", "")})
                for sub in node.get("childFrames") or []:
                    _walk(sub)

            _walk(tree.get("frameTree") or {})
            self._correlator.set_frames(frames)
        except Exception:  # noqa: BLE001 - sesiunea s-a închis / frame absent
            pass

    async def detach_cdp(self) -> None:
        if self._cdp is not None:
            await self._cdp.detach()
            self._cdp = None

    def _on_cdp_meta(self, meta: dict) -> None:
        """Callback de la CDP: completează candidații (dedup + enrich)."""
        url = meta.get("url", "")
        if not url:
            return
        path = url.split("?", 1)[0]
        content_type = meta.get("content_type", "").lower()
        status = int(meta.get("status") or 0)
        if status >= 400:
            return

        candidate = StreamCandidate(
            url=url,
            referer=meta.get("referer", ""),
            method=meta.get("method", "GET"),
            status=status,
            content_type=content_type,
            resource_type=meta.get("resource_type", "unknown"),
            frame_url=meta.get("frame_url", ""),
            initiator_url=meta.get("initiator_url", ""),
        )
        # `enrich` dedupează după URL: dacă Playwright l-a păstrat deja, CDP
        # completează doar câmpurile lipsă (initiator_url, referer, ...).
        if is_candidate_response(
            meta.get("resource_type", ""), content_type, path, status
        ):
            self._candidates.enrich(candidate)

    def on_response(self, response) -> None:
        # Handler de eveniment Playwright: nu are voie să arunce.
        try:
            if response.status >= 400:
                return

            url = response.url
            path = url.split("?", 1)[0]
            content_type = (response.headers or {}).get("content-type", "").lower()
            is_manifest = (
                bool(MANIFEST_RE.search(path)) or "mpegurl" in content_type or "dash+xml" in content_type
            )

            if is_manifest or SEGMENT_RE.search(path):
                self.hits += 1

            if is_manifest and path not in self._seen:
                self._seen.add(path)
                self.manifests.append((url, response.request.headers.get("referer", "")))
                self.first_manifest.set()

            self._collect_candidate(response, path, content_type)
        except Exception:  # noqa: BLE001
            pass

    def _collect_candidate(self, response, path: str, content_type: str) -> None:
        """Păstrează candidații alternativi (media + HTML/XHR/FETCH).

        Nu afectează manifestele; e o extensie de observare. Headerii sensibili nu se
        citesc aici — doar URL, referer, metodă, status, content-type, resource type,
        frame. Răspunsurile HTML mari nu se descarcă (metadate doar).
        """
        if not is_candidate_response(
            response.request.resource_type, content_type, path, response.status
        ):
            return
        self._candidates.from_response(
            response,
            content_type=content_type,
            path=path,
            resource_type=response.request.resource_type,
            referer=response.request.headers.get("referer", ""),
            method=response.request.method,
            status=response.status,
        )


async def wait_manifest(capture: Capture, seconds: float) -> bool:
    try:
        await asyncio.wait_for(capture.first_manifest.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def settle(capture: Capture) -> None:
    await asyncio.sleep(CAPTURE_SETTLE_S)


async def manifest_is_real(context, url: str, referer: str) -> bool:
    """False pentru manifeste decoy (segmente tiktokcdn) sau care nu se pot citi."""
    if context is None:
        return False
    headers = {"Referer": referer} if referer else {}
    try:
        response = await context.request.get(url, headers=headers, timeout=8000)
        if not response.ok:
            return False
        body = (await response.text()).lower()
    except Exception:  # noqa: BLE001
        return False
    return not any(marker in body for marker in DECOY_MARKERS)


async def pick_real_manifest(context, capture: Capture) -> tuple[str, str, str]:
    """(url, referer, motiv). Ultimul manifest valid; fără el, `motiv` spune de ce."""
    for url, referer in reversed(capture.manifests):
        if await manifest_is_real(context, url, referer):
            return url, referer, ""
    if capture.manifests:
        return "", "", "doar manifeste decoy"
    return "", "", "nu a apărut niciun manifest"


async def close_page(page: Page | None) -> None:
    """Închide tabul mereu, fără să ridice excepții (tab deja închis / Chrome oprit)."""
    if page is None:
        return
    try:
        await page.close()
    except Exception:  # noqa: BLE001
        pass
