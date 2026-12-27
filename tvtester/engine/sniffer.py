"""Detectarea traficului media: manifeste, segmente, WASM, XHR/fetch, erori de rețea."""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

from playwright.async_api import Page

from ..config import (
    DECOY_MARKERS,
    IGNORED_NETWORK_FAILURES,
    LOG_STREAM_CONTENT_TYPES,
    LOG_WASM_AND_MEDIA_FETCH,
    LOG_XHR_FETCH,
    MANIFEST_RE,
    SEGMENT_RE,
    STREAM_CONTENT_TYPE_RE,
    USE_CDP_OBSERVER,
    XHR_FETCH_SKIP_RE,
)
from ..models import Kind
from ..util import first_line, is_http_url, shorten
from .candidates import mask_url
from .diagnostics import DiagnosticRecorder, is_asp_php_url, mask_diag_url


class SnifferMixin:
    """Ascultă evenimentele paginii și raportează ce trafic media apare."""

    # --- Puncte de extindere pentru surse (suprascrise în sources/*.py) ---

    def _on_json_response(self, response, url: str, path: str, ct_lower: str) -> None:
        """Apelat pentru fiecare răspuns HTTP valid; o sursă îl poate folosi la captură JSON."""

    def _on_manifest_found(self, url: str, referer: str) -> None:
        """Apelat o singură dată pentru fiecare manifest nou (.m3u8/.mpd) detectat."""

    def _on_response(self, response) -> None:
        """Detectează manifestul (.m3u8/.mpd), segmentele, WASM, payload-uri /p/ și XHR/FETCH."""
        diagnostic = self._observe_diagnostic(response)  # inclusiv 4xx/5xx
        if response.status >= 400:
            return

        url = response.url
        path = url.split("?", 1)[0]
        headers = response.headers or {}
        content_type = headers.get("content-type", "")
        ct_lower = content_type.lower()
        ct_short = content_type.split(";", 1)[0].strip()

        self._on_json_response(response, url, path, ct_lower)

        is_manifest = (
            bool(MANIFEST_RE.search(path))
            or "mpegurl" in ct_lower
            or "dash+xml" in ct_lower
        )
        is_segment = bool(SEGMENT_RE.search(path))
        is_media_ct = LOG_STREAM_CONTENT_TYPES and bool(
            STREAM_CONTENT_TYPE_RE.search(content_type)
        )
        is_wasm = LOG_WASM_AND_MEDIA_FETCH and (
            path.lower().endswith(".wasm") or "wasm" in ct_lower
        )

        if is_wasm and url not in self._wasm_seen:
            self._wasm_seen.add(url)
            referer = response.request.headers.get("referer", "")
            self._emit(Kind.INFO, f"WASM detectat [{response.status}]: {url}")
            if referer:
                self._emit(Kind.INFO, f"  WASM Referer: {referer}")

        if is_manifest or is_segment or is_media_ct:
            # Manifestul live este reîncărcat periodic: și asta înseamnă "stream activ".
            self._media_hits += 1
            self._last_media_at = time.monotonic()

            if is_manifest and path not in self._manifests_seen:
                self._manifests_seen.add(path)
                referer = response.request.headers.get("referer", "")

                self._on_manifest_found(url, referer)

                self._emit(
                    Kind.STREAM,
                    url,
                    data={"url": url, "referer": referer, "activity": self._activity},
                )

                if referer:
                    self._emit(Kind.INFO, f"  Referer necesar: {referer}")

                if (
                    self._loop is not None
                    and not self._closing
                    and url not in self._inspected_manifests
                ):
                    self._inspected_manifests.add(url)
                    asyncio.run_coroutine_threadsafe(
                        self._inspect_manifest(url, referer), self._loop
                    )
            elif is_media_ct and not is_segment:
                # Cele diagnostice au deja linia lor, cu URL mascat.
                if not diagnostic and not XHR_FETCH_SKIP_RE.search(url):
                    self._emit_limited(
                        Kind.NETWORK,
                        f"Media Content-Type [{ct_short or 'unknown'}]: {url}",
                    )
                if (
                    "/p/" in urlparse(url).path
                    and self._loop is not None
                    and not self._closing
                    and url not in self._inspected_blobs
                ):
                    self._inspected_blobs.add(url)
                    referer = response.request.headers.get("referer", "")
                    asyncio.run_coroutine_threadsafe(
                        self._inspect_payload(url, referer, ct_short or "octet-stream"),
                        self._loop,
                    )
            return

        if LOG_XHR_FETCH and response.request.resource_type in ("xhr", "fetch"):
            if not XHR_FETCH_SKIP_RE.search(url):
                self._emit_limited(
                    Kind.NETWORK,
                    f"{response.request.resource_type.upper()} [{response.status} | {ct_short or 'unknown'}]: "
                    f"{mask_url(url)}",
                )
                self._observe_candidate(response, path, ct_lower)

    # --- Diagnostic .asp/.php + application/octet-stream (strict pasiv) ---

    _diag: DiagnosticRecorder | None = None

    def _diagnostics(self) -> DiagnosticRecorder:
        if self._diag is None:
            self._diag = DiagnosticRecorder()
        return self._diag

    def _observe_diagnostic(self, response) -> bool:
        """True dacă răspunsul e o observație diagnostică. Nu aruncă niciodată."""
        try:
            diagnostic, message = self._diagnostics().observe(response)
            if message:
                self._emit(Kind.NETWORK, message)
            return diagnostic
        except Exception:  # noqa: BLE001 - nu perturbăm detectarea existentă
            return False

    def _watch_initiators(self, target) -> None:
        """Pornește în fundal ascultarea CDP pentru pagină sau iframe."""
        context = getattr(self, "_context", None)
        if not USE_CDP_OBSERVER or context is None or self._loop is None or self._closing:
            return
        asyncio.run_coroutine_threadsafe(
            self._diagnostics().watch(context, target), self._loop
        )

    def _unwatch_initiators(self, target) -> None:
        if self._loop is None or self._closing:
            return
        asyncio.run_coroutine_threadsafe(self._diagnostics().unwatch(target), self._loop)

    def _observe_candidate(self, response, path: str, ct_lower: str) -> None:
        """Descoperire: identifică URL-uri candidate alternative (XHR/FETCH HTML).

        Nu e o hotărâre de stream — doar o observare logată (metadate, URL mascat
        la credențiale). Adevăratul set de candidați al unei capturi stă în
        `Capture.candidates` (module `engine/candidates.py`).
        """
        from .candidates import is_candidate_response

        if not is_candidate_response(
            response.request.resource_type, ct_lower, path, response.status
        ):
            return
        self._emit_limited(
            Kind.NETWORK,
            f"CANDIDAT stream [{response.request.resource_type} | {response.status}]: {mask_url(path)}",
        )


    async def _inspect_manifest(self, url: str, referer: str) -> None:
        """Verifică conținutul unui manifest .m3u8 pentru decoy-uri sau segmente reale."""
        if self._context is None or not is_http_url(url):
            return

        req_headers: dict[str, str] = {}
        if referer:
            req_headers["Referer"] = referer

        try:
            resp = await self._context.request.get(url, headers=req_headers, timeout=8000)
            if not resp.ok:
                self._emit(Kind.WARNING, f"  Manifest HTTP {resp.status}: {url}")
                return
            body = await resp.text()
        except Exception as exc:  # noqa: BLE001
            self._emit(Kind.WARNING, f"  Nu am putut citi manifestul: {first_line(exc)}")
            return

        lower_body = body.lower()
        if any(marker in lower_body for marker in DECOY_MARKERS):
            self._emit(
                Kind.WARNING,
                "  ATENTIE: Manifest DECOY detectat (conține URL-uri tiktokcdn în loc de segmente video reale).",
            )
            return

        lines = [
            line.strip()
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        sample = lines[:3]
        if sample:
            self._emit(
                Kind.INFO,
                f"  Manifest valid ({len(lines)} intrări). Ex.: {' | '.join(sample)}",
            )

    async def _inspect_payload(self, url: str, referer: str, content_type: str) -> None:
        """Inspectează un răspuns binar/text suspect (ex. /p/<token>) pentru indicii de stream."""
        if self._context is None or not is_http_url(url):
            return

        req_headers: dict[str, str] = {}
        if referer:
            req_headers["Referer"] = referer

        try:
            resp = await self._context.request.get(url, headers=req_headers, timeout=8000)
            if not resp.ok:
                self._emit(Kind.WARNING, f"  Payload HTTP {resp.status}: {url}")
                return
            raw_bytes = await resp.body()
        except Exception as exc:  # noqa: BLE001
            self._emit(Kind.WARNING, f"  Nu am putut citi payload-ul: {first_line(exc)}")
            return

        size = len(raw_bytes)
        text_preview = raw_bytes[:240].decode("utf-8", errors="replace").strip()
        printable = sum(1 for ch in text_preview if ch.isprintable() or ch in "\r\n\t")
        is_text = bool(text_preview) and (printable / max(len(text_preview), 1)) > 0.85

        if is_text:
            clean = " ".join(text_preview.splitlines())
            self._emit(
                Kind.INFO,
                f"  Payload [{content_type}, {size}B] text: {shorten(clean, 180)}",
            )
        else:
            hex_head = raw_bytes[:16].hex(" ")
            self._emit(
                Kind.INFO,
                f"  Payload [{content_type}, {size}B] binar (head: {hex_head})",
            )

    def _on_request(self, request) -> None:
        # Păstrăm scripturile cerute în timpul încărcării unui canal, ca să
        # putem identifica scriptul care golește pagina.
        if request.resource_type == "script" and len(self._scripts_seen) < 150:
            self._scripts_seen.append(request.url)

    def _attach_page_events(self, page: Page) -> None:
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        page.on("console", self._on_console)
        page.on(
            "pageerror",
            lambda error: self._emit_limited(Kind.CONSOLE, f"JS error: {error}"),
        )
        page.on("requestfailed", self._on_request_failed)
        page.on("framenavigated", self._on_frame_navigated)
        # Diagnostic: CDP pe pagină și pe iframe-urile cross-origin (doar citire).
        self._watch_initiators(page)
        page.on(
            "framenavigated",
            lambda frame: frame.parent_frame is not None and self._watch_initiators(frame),
        )
        page.on("framedetached", self._unwatch_initiators)

    def _on_console(self, message) -> None:
        text = message.text.strip()

        # Zgomot produs de console.clear().
        if text.lower() == "console.clear":
            return

        if message.type in ("error", "warning"):
            self._emit_limited(Kind.CONSOLE, f"{message.type}: {shorten(text, 220)}")

    def _on_request_failed(self, request) -> None:
        failure = request.failure or "failed"

        if self._is_blocked_url(request.url):
            return  # blocat intenționat de noi

        if any(noise in failure for noise in IGNORED_NETWORK_FAILURES):
            return

        url = mask_diag_url(request.url) if is_asp_php_url(request.url) else request.url
        self._emit_limited(
            Kind.NETWORK,
            f"{request.method} {request.resource_type} {failure}: "
            f"{shorten(url)}",
        )

    def _on_frame_navigated(self, frame) -> None:
        if frame.url and frame.url != "about:blank":
            self._emit_limited(Kind.FRAME, f"Navigare frame: {frame.url}")

    # --------------------------------------------------------
    # PAGE HELPERS (thread-ul engine)
    # --------------------------------------------------------
