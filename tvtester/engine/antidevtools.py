"""Protecție împotriva scripturilor anti-DevTools (site-uri care golesc pagina)."""

from __future__ import annotations

from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..config import ANTI_DEVTOOLS_MARKERS, BLOCKED_URL_PATTERN, IFRAME_ID
from ..models import Kind
from ..util import is_http_url, shorten


class AntiDevtoolsMixin:
    """Blochează scripturile cunoscute și învață scripturi noi după conținut."""

    def _is_blocked_url(self, url: str) -> bool:
        return url in self._learned_blocks or BLOCKED_URL_PATTERN.search(url) is not None

    async def _block_anti_devtools(self, route) -> None:
        self._emit_limited(
            Kind.WARNING, f"Script anti-DevTools blocat: {shorten(route.request.url)}"
        )
        await route.abort()


    async def _page_intact(self, page: Page) -> bool:
        """Verifică dacă site-ul nu a golit pagina (script anti-DevTools)."""
        try:
            has_frame = (
                not page.is_closed()
                and urlparse(page.url).hostname is not None
                and await page.evaluate("id => !!document.getElementById(id)", IFRAME_ID)
            )
        except PlaywrightError:
            has_frame = False

        if has_frame:
            return True

        self._emit(
            Kind.ERROR,
            "Site-ul a închis/golit pagina după încărcarea canalului "
            "(probabil script anti-DevTools care detectează Chrome automatizat).",
        )

        if self._scripts_seen:
            self._emit(Kind.INFO, "Scripturi cerute în timpul încărcării:")
            for url in self._scripts_seen[:25]:
                self._emit(Kind.INFO, f"  {shorten(url, 140)}")

        return False

    async def _learn_culprits(self) -> int:
        """Găsește scripturile anti-DevTools (după conținut) și le blochează."""
        learned = 0

        for url in self._scripts_seen[:25]:
            if url in self._learned_blocks or not is_http_url(url):
                continue

            try:
                response = await self._context.request.get(url, timeout=8000)
                if not response.ok:
                    continue
                body = (await response.text())[:3_000_000].lower()
            except Exception:  # noqa: BLE001 - decodare/rețea
                continue

            if any(marker in body for marker in ANTI_DEVTOOLS_MARKERS):
                self._learned_blocks.add(url)
                self._emit(Kind.WARNING, f"Script anti-DevTools identificat: {shorten(url)}")
                learned += 1

        return learned

