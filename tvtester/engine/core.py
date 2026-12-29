"""Nucleul engine-ului: thread propriu, event loop, Chrome (Playwright), pagina principală."""

from __future__ import annotations

import asyncio
import queue
import threading
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from ..config import (
    ADBLOCK_STORE_URL,
    BLOCK_POPUPS,
    MAIN_URL,
    MAX_REPEATS,
    PAGE_TIMEOUT_MS,
    PROFILE_DIR,
    USE_EXTENSIONS,
    VIEWPORT,
)
from ..models import BrowserNotRunning, Event, Kind
from ..util import find_chrome, first_line, is_http_url, shorten
from .verification import VerificationService


# Plasă de siguranță: un pas de închidere care nu răspunde nu are voie să țină thread-ul.
_CLOSE_S = 10.0


class BrowserCore:
    """Controlează Chrome într-un thread dedicat, cu event loop propriu.

    Metodele publice sunt thread-safe: pot fi apelate din thread-ul UI și
    returnează un Future. Rezultatele se raportează prin coada de evenimente.
    """

    def __init__(self, events: "queue.Queue[Event]") -> None:
        self._events = events

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop_requested = threading.Event()

        # Accesate doar din thread-ul engine-ului.
        self._playwright = None
        self._driver_tasks: set = set()      # task-urile interne ale conexiunii Playwright
        self._context = None
        self._page: Page | None = None
        self._verification: VerificationService | None = None
        self._main_url = MAIN_URL
        self._closing = False
        self._startup_task: asyncio.Task | None = None
        self._repeat_counts: dict[tuple[str, str], int] = {}
        self._scripts_seen: list[str] = []
        self._learned_blocks: set[str] = set()
        self._manifests_seen: set[str] = set()
        self._inspected_manifests: set[str] = set()
        self._inspected_blobs: set[str] = set()
        self._wasm_seen: set[str] = set()
        self._media_hits = 0
        self._last_media_at = 0.0

        # Ce operație produce acum traficul observat ("embed", "tvtun", ...).
        # Se trimite în evenimentele STREAM, ca fiecare tab să-și recunoască streamurile.
        self._activity = ""

    # --------------------------------------------------------
    # EVENTS
    # --------------------------------------------------------

    def _emit(self, kind: str, message: Any = "", data: Any = None) -> None:
        self._events.put(Event(kind, str(message), data))

    def _emit_limited(self, kind: str, message: str) -> None:
        """Emite un mesaj, dar ascunde repetițiile excesive (reclame, spam)."""
        if len(self._repeat_counts) > 2000:
            self._repeat_counts.clear()

        key = (kind, message)
        count = self._repeat_counts.get(key, 0) + 1
        self._repeat_counts[key] = count

        if count <= MAX_REPEATS:
            self._emit(kind, message)
        elif count == MAX_REPEATS + 1:
            self._emit(kind, "(mesaj repetat; următoarele sunt ascunse)")

    def _reset_session(self, activity: str = "") -> None:
        """Pregătește starea pentru o nouă operație (canal, scanare etc.)."""
        self._activity = activity
        self._repeat_counts.clear()
        if diag := getattr(self, "_diag", None):  # creat de SnifferMixin
            diag.new_session()
        self._scripts_seen.clear()
        self._manifests_seen.clear()
        self._inspected_manifests.clear()
        self._inspected_blobs.clear()
        self._wasm_seen.clear()
        self._media_hits = 0
        self._last_media_at = 0.0

    # --------------------------------------------------------
    # LIFECYCLE (thread-ul UI)
    # --------------------------------------------------------

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, start_url: str = MAIN_URL) -> None:
        with self._lock:
            if self.is_alive():
                return

            self._stop_requested.clear()
            self._thread = threading.Thread(
                target=self._thread_main,
                args=(start_url,),
                name="browser-engine",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Cere oprirea; închiderea efectivă se face în thread-ul engine."""
        self._stop_requested.set()
        self._close_verification()  # imediat, chiar dacă oprirea Chrome durează

        loop = self._loop
        if loop is not None and self._ready.is_set():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass  # loop-ul este deja închis

    def _close_verification(self) -> None:
        """Thread-safe și neblocant."""
        service = self._verification
        if service is not None:
            service.close()

    def submit(self, coroutine):
        """Trimite o corutină în thread-ul engine-ului."""
        loop = self._loop

        if loop is None or not self._ready.is_set():
            coroutine.close()  # evită warning-ul "never awaited"
            raise BrowserNotRunning("Browserul nu este pornit.")

        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        future.add_done_callback(self._report_failure)
        return future

    def _report_failure(self, future) -> None:
        if future.cancelled():
            return

        exc = future.exception()
        if exc is not None:
            self._emit(Kind.ERROR, first_line(exc))

    # --------------------------------------------------------
    # THREAD MAIN (thread-ul engine)
    # --------------------------------------------------------

    def _thread_main(self, start_url: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._closing = False

        try:
            loop.run_until_complete(self._launch(start_url))

            if not self._stop_requested.is_set():
                loop.run_forever()

        except Exception as exc:  # noqa: BLE001 - raportăm orice eșec
            if not self._stop_requested.is_set():
                self._emit(Kind.ERROR, f"Pornirea Chrome a eșuat: {exc}")
                self._emit(
                    Kind.INFO,
                    "Verifică: Chrome instalat, nicio altă instanță a "
                    "aplicației deschisă (profilul ar fi blocat).",
                )

        finally:
            self._ready.clear()

            self._run_to_end(loop, self._shutdown())
            self._run_to_end(loop, loop.shutdown_asyncgens())

            loop.close()
            self._loop = None
            self._emit(Kind.STOPPED)

    def _run_to_end(self, loop: asyncio.AbstractEventLoop, coroutine) -> None:
        """Rulează corutina până la capăt, chiar dacă un `loop.stop()` întârziat (al doilea
        `stop()`, fereastra închisă) întrerupe `run_until_complete`."""
        task = loop.create_task(coroutine)
        while not task.done():
            try:
                loop.run_until_complete(task)
            except RuntimeError:
                pass     # loop oprit înainte de final (reluăm) sau eroarea task-ului (mai jos)
            except Exception:  # noqa: BLE001 - raportată mai jos
                pass
        if not task.cancelled() and (exc := task.exception()) is not None:
            self._emit(Kind.ERROR, f"Oprirea Chrome a eșuat: {first_line(exc) or type(exc).__name__}")

    async def _launch(self, start_url: str) -> None:
        self._verification = VerificationService()
        if self._stop_requested.is_set():  # stop() cerut înainte de creare
            self._verification.close()
        self._embed_capture, self._embed_url = None, ""  # pagină nouă: nimic de capturat
        chrome = find_chrome()
        first_run = not PROFILE_DIR.exists()
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)

        self._emit(Kind.STATUS, "Pornesc Google Chrome...")
        self._emit(Kind.INFO, f"Profil dedicat: {PROFILE_DIR}")

        launch_options: dict[str, Any] = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": False,
            "args": ["--autoplay-policy=no-user-gesture-required"],
        }

        if VIEWPORT:
            launch_options["viewport"] = VIEWPORT
        else:
            launch_options["no_viewport"] = True

        if USE_EXTENSIONS:
            # Playwright pornește Chrome cu --disable-extensions; fără această
            # excepție AdBlock nu poate funcționa.
            launch_options["ignore_default_args"] = ["--disable-extensions"]

        if chrome:
            launch_options["executable_path"] = chrome
        else:
            # Playwright găsește singur Chrome-ul instalat.
            launch_options["channel"] = "chrome"
            self._emit(Kind.WARNING, "chrome.exe nu a fost găsit; folosesc channel='chrome'.")

        before = asyncio.all_tasks()
        self._playwright = await async_playwright().start()
        self._driver_tasks = asyncio.all_tasks() - before
        self._context = await self._playwright.chromium.launch_persistent_context(
            **launch_options
        )

        self._context.on("close", self._on_context_closed)
        await self._context.route(self._is_blocked_url, self._block_anti_devtools)
        if BLOCK_POPUPS:
            self._context.on("page", self._on_new_page)

        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()
        self._attach_page_events(self._page)

        if first_run and USE_EXTENSIONS:
            self._emit(
                Kind.WARNING,
                "Profil nou, fără extensii. Apasă «Instalează AdBlock» "
                "(se face o singură dată).",
            )

        self._ready.set()
        self._emit(Kind.STATUS, "Google Chrome pornit.")
        self._emit(Kind.READY)

        # Navigarea inițială rulează în fundal: un timeout aici nu trebuie
        # să oprească aplicația.
        self._startup_task = asyncio.ensure_future(self._open_page(start_url))
        self._startup_task.add_done_callback(self._report_failure)

    async def _shutdown(self) -> None:
        self._closing = True

        self._close_verification()

        embed_capture = getattr(self, "_embed_capture", None)
        if embed_capture is not None:
            await self._close_step("captura Embed", embed_capture.close())

        # Conexiunea Playwright rămâne activă: fără ea `context.close()` nu primește răspuns.
        await self._cancel_tasks(keep=self._driver_tasks)

        if self._context:
            browser = self._context.browser
            await self._close_step("închiderea contextului", self._context.close())
            # `context.close()` revine imediat dacă închiderea a început deja (fereastră închisă,
            # alt apel întrerupt); fără acest pas, Playwright s-ar opri înaintea deconectării.
            if browser is not None:
                await self._close_step("închiderea browserului", browser.close())
        if self._playwright:
            await self._close_step("oprirea Playwright", self._playwright.stop())

        await self._cancel_tasks()

        self._driver_tasks = set()
        self._context = None
        self._playwright = None
        self._page = None

    async def _close_step(self, label: str, awaitable) -> None:
        """Un pas eșuat se raportează și nu îi împiedică pe următorii."""
        try:
            await asyncio.wait_for(awaitable, _CLOSE_S)
        except Exception as exc:  # noqa: BLE001
            self._emit(Kind.WARNING, f"Oprire, {label}: {first_line(exc) or type(exc).__name__}")

    async def _cancel_tasks(self, keep: set = frozenset()) -> None:
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not current and t not in keep]
        for task in pending:
            task.cancel()
        for result in await asyncio.gather(*pending, return_exceptions=True):
            if isinstance(result, Exception):
                self._emit(Kind.WARNING, f"Oprire, task: {first_line(result) or type(result).__name__}")

    # --------------------------------------------------------
    # EVENT HANDLERS (thread-ul engine)
    # --------------------------------------------------------

    def _on_context_closed(self, *_args) -> None:
        if self._closing:
            return

        self._emit(Kind.WARNING, "Fereastra Chrome a fost închisă.")
        loop = self._loop
        if loop is not None:
            loop.stop()

    async def _on_new_page(self, page: Page) -> None:
        """Închide popup-urile (tab-uri cu `opener`), nu tab-urile manuale."""
        try:
            opener = await page.opener()
            if opener is None:
                return

            self._emit(Kind.WARNING, f"Popup blocat: {shorten(page.url or 'about:blank')}")
            await page.close()
        except PlaywrightError:
            pass


    async def _ensure_page(self) -> Page:
        """Returnează pagina principală; o recreează dacă a fost închisă."""
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
            self._attach_page_events(self._page)

        return self._page

    # --------------------------------------------------------
    # OPEN PAGE
    # --------------------------------------------------------

    async def _open_page(self, url: str) -> bool:
        if not is_http_url(url):
            self._emit(Kind.ERROR, "Introdu o adresă HTTP sau HTTPS validă.")
            return False

        self._main_url = url
        self._emit(Kind.STATUS, "Deschid pagina...")

        try:
            page = await self._ensure_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        except PlaywrightError as exc:
            if not self._closing:
                self._emit(Kind.ERROR, f"Nu am putut deschide {url}: {first_line(exc)}")
            return False

        self._emit(Kind.STATUS, "Pagina a fost deschisă.")
        return True

    def open_page(self, url: str):
        return self.submit(self._open_page(url))

    async def _open_adblock_store(self) -> None:
        if not USE_EXTENSIONS:
            self._emit(
                Kind.WARNING,
                "Extensiile sunt dezactivate (USE_EXTENSIONS = False); "
                "AdBlock nu va rula chiar dacă îl instalezi.",
            )
        page = await self._context.new_page()  # fără opener => nu e blocat
        try:
            await page.goto(ADBLOCK_STORE_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            self._emit(Kind.STATUS, "Pagina AdBlock deschisă într-un tab nou.")
        except PlaywrightError as exc:
            self._emit(Kind.ERROR, f"Nu am putut deschide Web Store: {first_line(exc)}")

    def open_adblock_store(self):
        return self.submit(self._open_adblock_store())

