"""Fereastra principală: servicii comune (log, status, evenimente) și taburile."""

from __future__ import annotations

import queue
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Callable

from ..browser import BrowserEngine
from ..catalog.epg import EpgGuide, start_epg_refresh
from ..catalog.quiet import QuietHours, format_clock, parse_clock, quiet_from_settings
from ..catalog.store import Catalog, StreamStore
from ..catalog.tvtun_store import TvTunStore
from ..config import APP_TITLE, EPG_CACHE_FILE, MAIN_URL, POLL_MS, SHUTDOWN_WAIT_S
from ..models import BrowserNotRunning, Event, Kind
from ..settings import Settings
from central_sync.integration.service import CentralSyncService
from .log_panel import LogPanel
from .tabs import TAB_CLASSES, BaseTab
from .theme import (UI_FONT_BOLD, apply_theme, available_themes, bs,
                    current_palette, current_theme_name, customize_styles, ttk)


class App:
    """Ține starea comună; taburile o folosesc prin `self.app`."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1280x860")
        self.root.minsize(980, 620)

        self.settings = Settings.load()
        self.palette = current_palette()
        customize_styles(self.palette)
        self.catalog = Catalog()
        self.catalog.load()
        self.streams = StreamStore()
        self.streams.load()
        self.tvtun = TvTunStore()
        self.tvtun.load()
        self.guide: EpgGuide | None = None

        self.events: "queue.Queue[Event]" = queue.Queue()
        self.browser = BrowserEngine(self.events)
        self.central_sync = CentralSyncService(self)
        self._central_sync_drain_running = False
        self.browser_state = "starting"
        self._closing = False
        self._action_buttons: list[ttk.Button] = []
        self.tabs: list[BaseTab] = []

        self._build_ui()
        self.set_browser_state("starting")
        self._quiet_tick()

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(POLL_MS, self._drain_events)

        self.log_line(Kind.INFO, "Aplicația este pregătită.")
        self.log_line(
            Kind.INFO,
            f"Catalog: {len(self.catalog.entries)} canale, {len(self.streams.records)} streamuri, "
            f"{len(self.tvtun.entries)} canale TvTun ({self.catalog.path.parent}).",
        )
        self.refresh_epg(force=False)
        self.browser.start(self.settings.main_url or MAIN_URL)

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def _build_ui(self) -> None:
        self._build_header()

        paned = ttk.PanedWindow(self.root, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=16, pady=(6, 14))

        self.notebook = ttk.Notebook(paned)
        paned.add(self.notebook, weight=4)

        bottom = ttk.Frame(paned)
        paned.add(bottom, weight=1)

        self.status_var = tk.StringVar(value="Aștept pornirea Chrome...")
        ttk.Label(bottom, textvariable=self.status_var, font=UI_FONT_BOLD).pack(
            anchor=tk.W, pady=(8, 6)
        )
        self.log = LogPanel(bottom, self.palette)
        self.log.pack(fill=tk.BOTH, expand=True)

        for tab_class in TAB_CLASSES:
            tab = tab_class(self)
            frame = ttk.Frame(self.notebook, padding=tab.padding)
            self.notebook.add(frame, text=tab.title)
            self.tabs.append(tab)
            tab.build(frame)

    def _build_header(self) -> None:
        header = ttk.Frame(self.root, padding=(20, 14, 20, 2))
        header.pack(fill=tk.X)

        titles = ttk.Frame(header)
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="TV Channel Tester", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(titles, text="Canale  •  EPG  •  Playlist", style="Muted.TLabel").pack(anchor=tk.W)

        right = ttk.Frame(header)
        right.pack(side=tk.RIGHT)

        self.chrome_badge = ttk.Label(right, text="", font=UI_FONT_BOLD)
        self.chrome_badge.pack(side=tk.LEFT, padx=(0, 16))

        # Pauza orară: în acest interval nu rulează nicio operație AUTOMATĂ (verificări, scanări).
        self.quiet_badge = ttk.Label(right, text="", font=UI_FONT_BOLD)
        self.quiet_badge.pack(side=tk.LEFT, padx=(0, 12))
        box = ttk.Frame(right)
        box.pack(side=tk.LEFT, padx=(0, 18))
        quiet = quiet_from_settings(self.settings)
        self.quiet_var = tk.BooleanVar(value=quiet.enabled)
        self.quiet_start_var = tk.StringVar(value=format_clock(quiet.start_min))
        self.quiet_end_var = tk.StringVar(value=format_clock(quiet.end_min))
        ttk.Checkbutton(box, text="Pauză orară", variable=self.quiet_var, command=self.save_quiet,
                        **bs("round-toggle")).pack(side=tk.LEFT, padx=(0, 8))
        for index, var in enumerate((self.quiet_start_var, self.quiet_end_var)):
            if index:
                ttk.Label(box, text="–", style="Muted.TLabel").pack(side=tk.LEFT, padx=4)
            entry = ttk.Entry(box, textvariable=var, width=6, justify=tk.CENTER)
            entry.pack(side=tk.LEFT)
            entry.bind("<Return>", self.save_quiet)
            entry.bind("<FocusOut>", self.save_quiet)

        themes = available_themes()
        if themes:
            ttk.Label(right, text="Temă", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 6))
            self.theme_var = tk.StringVar(value=current_theme_name())
            picker = ttk.Combobox(right, textvariable=self.theme_var, values=themes,
                                  state="readonly", width=18)
            picker.pack(side=tk.LEFT)
            picker.bind("<<ComboboxSelected>>", lambda _e: self.switch_theme(self.theme_var.get()))

    # ---------- pauza orară ----------

    def quiet_hours(self) -> QuietHours:
        """Pauza orară curentă (citită LIVE din setări, deci o modificare se aplică imediat)."""
        return quiet_from_settings(self.settings)

    def save_quiet(self, _event=None) -> None:
        """Validează orele tastate; cele invalide revin la valoarea salvată."""
        current = self.quiet_hours()
        try:
            start = parse_clock(self.quiet_start_var.get())
        except ValueError:
            start = current.start_min
        try:
            end = parse_clock(self.quiet_end_var.get())
        except ValueError:
            end = current.end_min
        self.quiet_start_var.set(format_clock(start))
        self.quiet_end_var.set(format_clock(end))

        new = (bool(self.quiet_var.get()), format_clock(start), format_clock(end))
        old = (self.settings.quiet_enabled, self.settings.quiet_start, self.settings.quiet_end)
        if new != old:
            self.settings.quiet_enabled, self.settings.quiet_start, self.settings.quiet_end = new
            self.save_settings()
            quiet = self.quiet_hours()
            if quiet.enabled and not quiet.active:
                self.log_line(Kind.WARNING, "Pauza orară are început = sfârșit, deci nu are efect (interval gol).")
            elif quiet.enabled:
                self.log_line(Kind.INFO, f"Pauză orară {quiet.label}: în acest interval nu rulează nimic automat.")
            else:
                self.log_line(Kind.INFO, "Pauza orară dezactivată.")
        self._update_quiet_badge()

    def _update_quiet_badge(self) -> None:
        quiet = self.quiet_hours()
        left = quiet.seconds_left(time.time())
        if left > 0:
            self.quiet_badge.configure(text=f"◐  pauză până la {quiet.end_label}", foreground=self.palette.warn)
        else:
            self.quiet_badge.configure(text="")

    def _quiet_tick(self) -> None:
        if self._closing:
            return
        self._update_quiet_badge()
        self.root.after(15000, self._quiet_tick)

    def switch_theme(self, name: str) -> None:
        """Schimbă tema la rulare și recolorează tot ce nu e gestionat de ttk."""
        if not apply_theme(name):
            return
        self.palette = current_palette()
        customize_styles(self.palette)
        self.settings.theme = name
        self.save_settings()
        self.log.restyle(self.palette)
        self._update_badge()
        self._update_quiet_badge()
        for tab in self.tabs:
            tab.on_theme_changed()

    def _update_badge(self) -> None:
        text, level = {
            "starting": ("●  Chrome pornește…", "warn"),
            "ready": ("●  Chrome pornit", "ok"),
            "stopped": ("●  Chrome oprit", "bad"),
        }.get(self.browser_state, ("", "warn"))
        self.chrome_badge.configure(text=text, foreground=getattr(self.palette, level))

    # --------------------------------------------------------
    # SERVICII PENTRU TABURI
    # --------------------------------------------------------

    def add_action(self, parent, text, command, *, fill=False, pady=0, style="") -> ttk.Button:
        """Buton activ doar cât timp Chrome rulează. `style`: stil ttkbootstrap (opțional)."""
        button = ttk.Button(parent, text=text, command=command, **(bs(style) if style else {}))

        if fill:
            button.pack(fill=tk.X, pady=pady)
        else:
            button.pack(side=tk.LEFT, padx=3)

        self._action_buttons.append(button)
        button.state(["!disabled"] if self.browser_state == "ready" else ["disabled"])
        return button

    def safe(self, action: Callable[..., Any], *args) -> Any:
        """Rulează o acțiune; erorile se raportează în log. Întoarce rezultatul sau None."""
        try:
            return action(*args)
        except BrowserNotRunning as exc:
            self.log_line(Kind.WARNING, str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log_line(Kind.ERROR, exc)
        return None

    def log_line(self, tag: str, message: Any, label: str | None = None) -> None:
        self.log.line(tag, message, label)

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def to_clipboard(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def remember_dir(self, path: str) -> None:
        folder = str(Path(path).parent)
        if folder != self.settings.last_dir:
            self.settings.last_dir = folder
            self.save_settings()

    # ---------- persistență (erorile de disc nu trebuie să dărâme aplicația) ----------

    def _persist(self, what: str, save: Callable[[], None]) -> None:
        try:
            save()
        except OSError as exc:
            self.log_line(Kind.ERROR, f"Nu pot salva {what}: {exc}")

    def save_catalog(self) -> None:
        self._persist("catalogul", self.catalog.save)

    def save_streams(self) -> None:
        self._persist("streamurile", self.streams.save)

    def save_tvtun(self) -> None:
        self._persist("canalele TvTun", self.tvtun.save)

    def save_settings(self) -> None:
        self._persist("setările", self.settings.save)

    # ---------- notificări între taburi ----------

    def notify_stream_changed(self, key: str, source: BaseTab | None = None) -> None:
        for tab in self.tabs:
            if tab is not source:
                tab.on_stream_changed(key)

    def notify_catalog_changed(self, source: BaseTab | None = None) -> None:
        for tab in self.tabs:
            if tab is not source:
                tab.on_catalog_changed()

    # ---------- stare Chrome ----------

    def set_browser_state(self, state: str) -> None:
        """state: 'starting' | 'ready' | 'stopped'."""
        self.browser_state = state
        for button in self._action_buttons:
            button.state(["!disabled"] if state == "ready" else ["disabled"])
        self._update_badge()
        for tab in self.tabs:
            tab.on_browser_state(state)

    # ---------- EPG ----------

    def refresh_epg(self, force: bool) -> None:
        start_epg_refresh(
            self.settings.epg_url,
            EPG_CACHE_FILE,
            self.settings.epg_max_age_h,
            force,
            self.events,
        )

    # --------------------------------------------------------
    # EVENIMENTE (engine / task-uri de fundal -> UI)
    # --------------------------------------------------------

    def _drain_events(self) -> None:
        try:
            while True:
                self._handle_event(self.events.get_nowait())
        except queue.Empty:
            pass
        finally:
            self.root.after(POLL_MS, self._drain_events)

    def _handle_event(self, event: Event) -> None:
        kind = event.kind

        if kind == Kind.READY:
            self.set_browser_state("ready")
            return

        if kind == Kind.STOPPED:
            if not self._closing:
                self.set_browser_state("stopped")
                self.set_status("Chrome este oprit. Apasă «Repornește Chrome» (tabul Embed).")
                self.log_line(Kind.WARNING, "Chrome oprit.")
            return

        if kind == Kind.EPG_LOADED:
            if isinstance(event.data, EpgGuide):
                self.guide = event.data
                self.log_line(
                    Kind.INFO,
                    f"EPG încărcat ({event.message}): {len(event.data)} canale, "
                    f"{event.data.programme_count} emisiuni.",
                )
                for tab in self.tabs:
                    tab.on_epg_changed()
            return

        # Preluare mesajele de log de la CentralSyncService (thread-safe)
        if not self._closing:
            for level, message in self.central_sync.drain_logs():
                self.log_line(level, message)

        for tab in self.tabs:
            if tab.handle_event(event):
                return

        if kind == Kind.STATUS:
            self.set_status(event.message)

        if kind == Kind.VERDICT:
            self.set_status(event.message)
            self.log_line(
                "VERDICT_OK" if event.data else "VERDICT_FAIL", event.message, label=Kind.VERDICT
            )
            return

        self.log_line(kind, event.message)

    # --------------------------------------------------------
    # ÎNCHIDERE
    # --------------------------------------------------------

    def close(self) -> None:
        if self._closing:
            return

        self._closing = True
        self.set_status("Închidere...")
        self.set_browser_state("starting")

        # Întâi comitem ce a rămas tastat dar necomis (altfel s-ar pierde), apoi salvăm tot.
        self.save_quiet()
        for tab in self.tabs:
            tab.on_close()
        self.save_streams()
        self.save_catalog()
        self.save_tvtun()
        self.save_settings()

        # Opri acceptarea de noi sincronizări și curățarea colei de log
        self.central_sync.mark_closing()
        for level, message in self.central_sync.drain_logs():
            self.log_line(level, message)

        self.browser.stop()
        self._await_shutdown(time.monotonic() + SHUTDOWN_WAIT_S)

    def _await_shutdown(self, deadline: float) -> None:
        """Așteaptă închiderea Chrome (fără a bloca UI) înainte de exit."""
        if self.browser.is_alive() and time.monotonic() < deadline:
            self.root.after(100, self._await_shutdown, deadline)
            return

        # La final, așteptăm worker-ii de sincronizare pentru a evita blocări neașteptate.
        # Respectăm o limită scurtă, după care distrugem UI-ul.
        if not self._central_sync_drain_running:
            self._central_sync_drain_running = True
            self.central_sync.wait_pending(timeout=2.0)

        self.root.destroy()
