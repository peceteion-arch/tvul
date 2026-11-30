"""Sursa tvtun.com: canale LIVE și VOD/catchup.

Prinde manifestele prin hook-urile din `SnifferMixin` și interceptează
răspunsurile JSON de catchup.
"""

from __future__ import annotations

import asyncio
import random
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from ..config import AUTO_PLAY_ON_OPEN, PAGE_TIMEOUT_MS, TVTUN_BASE_URL
from ..engine.capture import (
    HUMAN_DELAY_S,
    AntiBotDetected,
    Capture,
    check_antibot,
    close_page,
    pick_real_manifest,
)
from ..js import JS_INSPECT_TVTUN
from ..models import Kind, TvTunChannelResult, TvTunVodItem
from ..util import first_line, is_http_url, shorten


# Cât așteptăm răspunsul JSON al unui «catchup» și câte VOD rezolvăm cel mult într-o scanare.
CATCHUP_WAIT_S = 8.0
MAX_RESOLVE_PER_SCAN = 30

JS_TRIGGER_CATCHUP = """id => {
    if (typeof window.tvtCatchup === "function") {
        window.tvtCatchup(Number(id) || id);
        return true;
    }
    const btn = document.querySelector(`[data-program-id="${id}"], [data-prog-id="${id}"]`);
    if (btn) { btn.click(); return true; }
    return false;
}"""


def _same_site(a: str, b: str) -> bool:
    ha, hb = urlparse(a).hostname or "", urlparse(b).hostname or ""
    return bool(ha and hb) and (ha == hb or ("tvtun.com" in ha and "tvtun.com" in hb))


class TvTunMixin:
    """Metode specifice tvtun.com."""

    def _init_tvtun_state(self) -> None:
        self._last_stream_url = ""
        self._last_stream_referer = TVTUN_BASE_URL
        self._catchup_urls_by_id: dict[str, tuple[str, str]] = {}
        self._current_tvtun_result: TvTunChannelResult | None = None

    def _reset_tvtun_state(self) -> None:
        self._last_stream_url = ""
        self._last_stream_referer = TVTUN_BASE_URL
        self._catchup_urls_by_id.clear()
        self._current_tvtun_result = None

    # --- hook-uri apelate de SnifferMixin ---

    def _on_json_response(self, response, url: str, path: str, ct_lower: str) -> None:
        if (
            "tvtun.com" in url
            and response.request.method == "POST"
            and "json" in ct_lower
            and self._loop is not None
            and not self._closing
        ):
            last_seg = path.rstrip("/").split("/")[-1]
            if last_seg.isdigit():
                asyncio.run_coroutine_threadsafe(
                    self._capture_tvtun_catchup_json(response, last_seg), self._loop
                )

    def _on_manifest_found(self, url: str, referer: str) -> None:
        self._last_stream_url = url
        self._last_stream_referer = referer or TVTUN_BASE_URL

        result = self._current_tvtun_result
        if result is not None and not result.live_url:
            result.live_url = url
            result.live_referer = referer or TVTUN_BASE_URL
            if result.mode == "LIVE":
                self._emit(
                    Kind.TVTUN_VOD_URL,
                    data={
                        "prog_id": "-",
                        "title": result.now_title or f"{result.channel_name} (LIVE)",
                        "time_str": result.now_time or "LIVE",
                        "stream_url": url,
                        "referer": referer or TVTUN_BASE_URL,
                    },
                )

    # --------------------------------------------------------
    # CATCHUP JSON
    # --------------------------------------------------------

    async def _capture_tvtun_catchup_json(self, response, prog_id: str) -> None:
        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001
            return

        if isinstance(payload, dict) and payload.get("url"):
            stream_url = str(payload["url"]).strip()
            referer = response.request.headers.get("referer") or TVTUN_BASE_URL
            self._catchup_urls_by_id[prog_id] = (stream_url, referer)
            title = str(payload.get("title") or "").strip()
            time_str = str(payload.get("time") or "").strip()
            self._emit(
                Kind.INFO,
                f"TvTun catchup [{prog_id}] {title} ({time_str}) -> {shorten(stream_url, 80)}",
            )
            self._emit(
                Kind.TVTUN_VOD_URL,
                data={
                    "prog_id": prog_id,
                    "title": title,
                    "time_str": time_str,
                    "stream_url": stream_url,
                    "referer": referer,
                },
            )


    async def _scan_tvtun_urls(self, urls: list[str]) -> None:
        page = await self._ensure_page()

        for url in urls:
            if not is_http_url(url):
                self._emit(Kind.ERROR, f"URL TvTun invalid: {url}")
                continue

            self._reset_session("tvtun")
            self._reset_tvtun_state()

            self._emit(Kind.STATUS, f"Deschid TvTun: {shorten(url, 70)}")

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                await page.wait_for_timeout(2000)
            except PlaywrightError as exc:
                self._emit(Kind.ERROR, f"Nu am putut deschide {url}: {first_line(exc)}")
                continue

            try:
                info = await page.evaluate(JS_INSPECT_TVTUN)
            except PlaywrightError as exc:
                self._emit(Kind.ERROR, f"Eroare citire DOM TvTun: {first_line(exc)}")
                continue

            channel_name = (
                (info.get("channelName") or "").strip()
                or urlparse(url).path.rstrip("/").split("/")[-1]
                or url
            )
            now_title = str(info.get("nowTitle") or "").strip()
            now_time = str(info.get("nowTime") or "").strip()

            vod_items: list[TvTunVodItem] = []
            for entry in info.get("vod") or []:
                pid = str(entry.get("id") or "").strip()
                time_str = str(entry.get("timeStr") or "").strip()
                title = str(entry.get("title") or "").strip()
                if not pid or not title:
                    continue
                cached_url, cached_ref = self._catchup_urls_by_id.get(pid, ("", TVTUN_BASE_URL))
                vod_items.append(
                    TvTunVodItem(
                        channel_name=channel_name,
                        prog_id=pid,
                        time_str=time_str,
                        title=title,
                        stream_url=cached_url,
                        referer=cached_ref,
                    )
                )

            mode = "VOD" if vod_items else "LIVE"
            result = TvTunChannelResult(
                page_url=url,
                channel_name=channel_name,
                mode=mode,
                now_title=now_title,
                now_time=now_time,
                live_url=self._last_stream_url,
                live_referer=self._last_stream_referer,
                vod_items=vod_items,
            )
            self._current_tvtun_result = result

            if mode == "LIVE" and not self._last_stream_url and AUTO_PLAY_ON_OPEN:
                await self._play()
                result.live_url = self._last_stream_url
                result.live_referer = self._last_stream_referer

            self._emit(
                Kind.INFO,
                f"TvTun [{channel_name}] -> {mode}"
                + (f" ({len(vod_items)} VOD-uri)" if mode == "VOD" else f" | ACUM: {now_title or '-'}"),
            )
            self._emit(Kind.TVTUN_RESULT, data=result)

    def scan_tvtun_urls(self, urls: list[str]):
        return self.submit(self._scan_tvtun_urls(urls))

    async def _trigger_tvtun_catchup(self, prog_id: str) -> None:
        if not prog_id.strip():
            return
        page = await self._ensure_page()
        self._emit(Kind.STATUS, f"Cer catchup pentru ID {prog_id}...")
        try:
            await page.evaluate(
                """id => {
                    if (typeof window.tvtCatchup === "function") {
                        window.tvtCatchup(Number(id) || id);
                        return true;
                    }
                    const btn = document.querySelector(`[data-program-id="${id}"], [data-prog-id="${id}"]`);
                    if (btn) { btn.click(); return true; }
                    return false;
                }""",
                prog_id,
            )
        except PlaywrightError as exc:
            self._emit(Kind.ERROR, f"Eroare declanșare catchup {prog_id}: {first_line(exc)}")

    def trigger_tvtun_catchup(self, prog_id: str):
        return self.submit(self._trigger_tvtun_catchup(prog_id))

    # --------------------------------------------------------
    # SCANARE ÎN TAB PROPRIU (canale programate; nu atinge tabul principal)
    # --------------------------------------------------------

    async def _scan_tvtun_tab(
        self,
        url: str,
        timeout_s: float = 90.0,
        resolve_ids: tuple[str, ...] = (),
        resolve_first: int = 0,
    ) -> dict:
        """Scanează un canal TvTun într-un TAB NOU și îl ÎNCHIDE la sfârșit.

        Întoarce un dict cu: channel_name, mode ("LIVE"/"VOD"), now_title, now_time, live_url,
        live_referer, vod (listă de {prog_id, time_str, title, stream_url, referer}) și `reason`
        (gol = totul bine). Rezultatul parțial se păstrează la timeout (ex. lista VOD).
        `resolve_ids` + primele `resolve_first` programe din listă își primesc și URL-ul de stream.
        """
        result: dict = {
            "reason": "", "channel_name": "", "mode": "", "now_title": "", "now_time": "",
            "live_url": "", "live_referer": "", "vod": [],
        }

        if not is_http_url(url):
            result["reason"] = "URL invalid"
            return result
        if self._context is None or self._closing:
            result["reason"] = "Chrome nu rulează"
            return result

        capture = Capture()
        catchups: dict[str, dict] = {}
        tasks: set = set()
        page: Page | None = None

        def on_json(response) -> None:
            # Răspunsul POST JSON al unui «catchup»: ultimul segment de cale e ID-ul programului.
            try:
                if response.request.method != "POST" or not _same_site(response.url, url):
                    return
                if "json" not in (response.headers or {}).get("content-type", "").lower():
                    return
                prog_id = response.url.split("?")[0].rstrip("/").split("/")[-1]
                if not prog_id.isdigit():
                    return
                task = asyncio.get_running_loop().create_task(self._read_catchup(response, prog_id, catchups))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            except Exception:  # noqa: BLE001 - handler de eveniment: nu are voie să arunce
                pass

        try:
            page = await self._context.new_page()
            page.on("response", capture.on_response)
            page.on("response", on_json)
            await asyncio.wait_for(
                self._tvtun_tab_flow(page, capture, catchups, result, url, tuple(resolve_ids), resolve_first),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            result["reason"] = f"timp depășit ({timeout_s:g} s)"
        except AntiBotDetected as exc:
            result["reason"] = f"anti-bot: {exc}"
        except PlaywrightError as exc:
            result["reason"] = first_line(exc)
        finally:
            await close_page(page)

        if result["mode"] == "LIVE":
            live, referer, why = await pick_real_manifest(self._context, capture)
            result.update(live_url=live, live_referer=referer or TVTUN_BASE_URL)
            if not live and not result["reason"]:
                result["reason"] = why

        for item in result["vod"]:
            found = catchups.get(item["prog_id"])
            if found:
                item.update(stream_url=found["url"], referer=found["referer"])
        return result

    async def _read_catchup(self, response, prog_id: str, catchups: dict) -> None:
        try:
            payload = await response.json()
        except Exception:  # noqa: BLE001
            return
        if isinstance(payload, dict) and payload.get("url"):
            catchups[prog_id] = {
                "url": str(payload["url"]).strip(),
                "referer": response.request.headers.get("referer") or TVTUN_BASE_URL,
            }

    async def _tvtun_tab_flow(
        self,
        page: Page,
        capture: Capture,
        catchups: dict,
        result: dict,
        url: str,
        resolve_ids: tuple[str, ...],
        resolve_first: int,
    ) -> None:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        await check_antibot(page, response)
        await asyncio.sleep(random.uniform(1.5, 3.0))  # lăsăm JS-ul paginii să randeze (ca înainte: 2 s)

        info = await page.evaluate(JS_INSPECT_TVTUN)
        result["channel_name"] = (
            (info.get("channelName") or "").strip()
            or urlparse(url).path.rstrip("/").split("/")[-1]
            or url
        )
        result["now_title"] = str(info.get("nowTitle") or "").strip()
        result["now_time"] = str(info.get("nowTime") or "").strip()

        for raw in info.get("vod") or []:
            prog_id = str(raw.get("id") or "").strip()
            title = str(raw.get("title") or "").strip()
            if prog_id and title:
                result["vod"].append({
                    "prog_id": prog_id, "time_str": str(raw.get("timeStr") or "").strip(),
                    "title": title, "stream_url": "", "referer": "",
                })
        result["mode"] = "VOD" if result["vod"] else "LIVE"

        if result["mode"] == "LIVE":
            if AUTO_PLAY_ON_OPEN:
                await self._drive_playback(page, capture)
            return

        wanted: list[str] = []
        for prog_id in (*resolve_ids, *(v["prog_id"] for v in result["vod"][: max(0, resolve_first)])):
            if prog_id and prog_id not in wanted:
                wanted.append(prog_id)

        for prog_id in wanted[:MAX_RESOLVE_PER_SCAN]:
            await asyncio.sleep(random.uniform(*HUMAN_DELAY_S))
            if not await page.evaluate(JS_TRIGGER_CATCHUP, prog_id):
                continue
            waited = 0.0
            while prog_id not in catchups and waited < CATCHUP_WAIT_S:
                await asyncio.sleep(0.2)
                waited += 0.2

    def scan_tvtun_tab(self, url: str, timeout_s: float = 90.0,
                       resolve_ids: tuple[str, ...] = (), resolve_first: int = 0):
        """Future cu rezultatul scanării; `.cancel()` o oprește și închide tabul."""
        return self.submit(self._scan_tvtun_tab(url, timeout_s, resolve_ids, resolve_first))

