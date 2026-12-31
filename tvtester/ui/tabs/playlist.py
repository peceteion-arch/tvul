"""Tabul Playlist: șablonul de canale (ordine, EPG, grup), verificare și export."""

from __future__ import annotations

import asyncio
import copy
import random
import threading
import time
import tkinter as tk
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog

from ...catalog.entries import (
    RECHECK_DEFAULT,
    RECHECK_OFF,
    EPG_AUTO,
    EPG_MANUAL,
    EPG_NONE,
    NEEDS_REFRESH,
    ST_OK,
    ST_UNKNOWN,
    CatalogEntry,
)
from ...catalog.m3u_import import import_live_m3u
from ...catalog.monitor import parse_interval_text
from ...engine.fallback import fallback_limit_s, next_run_id
from ...export.m3u import build_live_playlist, select_export_items, write_text
from ...models import Event, Kind
from ...recheck import CheckItem, CheckResult, RecheckJob, check_stream
from ...settings import REFRESH_PARALLEL_MAX, REFRESH_TIMEOUT_MAX_S, REFRESH_TIMEOUT_MIN_S
from ...util import humanize_age, is_http_url
from ..epg_picker import EpgPicker
from ..monitor_driver import CaptureSlot, MonitorDriver
from ..theme import bs, style_menu, ttk
from ..fallback_dialog import FallbackDialog
from .base import BaseTab

STATUS_LABELS = {
    "ok": "OK",
    "dead": "mort",
    "decoy": "decoy",
    "blocked": "blocat",
    "error": "eroare rețea",
    ST_UNKNOWN: "neverificat",
}

# Ce se vede în coloana «Stream» (iconița ajută și pe lângă culoare).
STATUS_ICONS = {
    "ok": "✓ OK",
    "dead": "✗ mort",
    "decoy": "⚠ decoy",
    "blocked": "⚠ blocat",
    "error": "⚠ eroare rețea",
    ST_UNKNOWN: "○ neverificat",
}

VIEW_FILTERS = (
    "Toate",
    "Fără EPG",
    "EPG invalid (nu e în fișier)",
    "Fără stream",
    "Stream cu probleme",
    "Neverificate",
    "Dezactivate",
)

# Reîmprospătarea MANUALĂ pornește taburile la distanță aleatorie (anti-bot), nu toate odată.
MANUAL_STAGGER_S = (4.0, 10.0)

# Câmpurile numerice ale monitorizării: (atribut setări, minim, maxim, pas).
MONITOR_SPINS = {
    "monitor_interval_min": (1, 10080, 5),
    "monitor_max_attempts": (1, 5, 1),
    "monitor_retry_min_s": (10, 3600, 10),
    "monitor_retry_max_s": (10, 3600, 10),
}

COLUMNS = (
    ("n", "#", 40, tk.E),
    ("on", "Inc.", 52, tk.CENTER),
    ("name", "Canal", 170, tk.W),
    ("group", "Grup", 110, tk.W),
    ("epg", "ID EPG", 150, tk.W),
    ("mode", "EPG", 60, tk.CENTER),
    ("now", "Acum rulează", 170, tk.W),
    ("stream", "Stream", 120, tk.CENTER),
    ("fallbacks", "Fallback", 70, tk.CENTER),
    ("checked", "Verificat", 95, tk.CENTER),
    ("monitor", "Următoarea", 215, tk.W),
)


class PlaylistTab(BaseTab):
    title = "Playlist"
    fallback_dialog: FallbackDialog | None = None
    padding = 8

    def __init__(self, app) -> None:
        super().__init__(app)
        self._job: RecheckJob | None = None
        self._refresh: "_RefreshRun | None" = None
        self._unsaved_checks = 0
        self._next_manual_start = 0.0
        self.check_button: ttk.Button | None = None
        self.refresh_button: ttk.Button | None = None
        self.driver = MonitorDriver(self)

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def build(self, parent: ttk.Frame) -> None:
        settings = self.app.settings

        # ---- rând 1: acțiuni mari ----
        row1 = ttk.Frame(parent)
        row1.pack(fill=tk.X, pady=(2, 0))
        ttk.Button(row1, text="Descarcă EPG", command=self.download_epg,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(row1, text="Auto-potrivește EPG", command=self.auto_match_all,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=4)
        ttk.Separator(row1, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12, pady=2)
        self.check_button = ttk.Button(row1, text="Verifică streamurile",
                                       command=self.toggle_recheck, **bs("primary"))
        self.check_button.pack(side=tk.LEFT, padx=4)
        self.refresh_button = self.app.add_action(
            row1, "Reîmprospătează cu Chrome", self.toggle_refresh, style="info-outline"
        )
        ttk.Separator(row1, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12, pady=2)
        ttk.Button(row1, text="Importă M3U…", command=self.import_m3u,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=4)
        ttk.Button(row1, text="Exportă playlist…", command=self.export_playlist,
                   **bs("success")).pack(side=tk.LEFT, padx=4)

        # ---- rând 2: opțiuni + info EPG ----
        row2 = ttk.Frame(parent)
        row2.pack(fill=tk.X, pady=(14, 0))
        self.only_ok_var = tk.BooleanVar(value=settings.export_only_ok)
        self.groups_var = tk.BooleanVar(value=settings.export_groups)
        ttk.Checkbutton(row2, text="Exportă doar streamurile OK", variable=self.only_ok_var,
                        command=self._save_options, **bs("round-toggle")).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Checkbutton(row2, text="Scrie grupurile (group-title)", variable=self.groups_var,
                        command=self._save_options, **bs("round-toggle")).pack(side=tk.LEFT, padx=18)
        self.epg_info_var = tk.StringVar()
        ttk.Label(row2, textvariable=self.epg_info_var, style="Muted.TLabel").pack(side=tk.RIGHT)

        # Adresa EPG scrisă în playlistul exportat (url-tvg) și descărcată de «Descarcă EPG».
        epg_row = ttk.Frame(parent)
        epg_row.pack(fill=tk.X, pady=(10, 0))
        ttk.Label(epg_row, text="Adresa EPG (în playlist):", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 10))
        self.epg_url_var = tk.StringVar(value=settings.epg_url)
        epg_entry = ttk.Entry(epg_row, textvariable=self.epg_url_var, width=60)
        epg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        epg_entry.bind("<Return>", lambda _e: self._save_epg_url())
        epg_entry.bind("<FocusOut>", lambda _e: self._save_epg_url())

        # Reîmprospătare: câte taburi odată + timp maxim per canal (editabile, se salvează singure).
        box = ttk.Frame(parent)
        box.pack(fill=tk.X, pady=(12, 0))
        self._refresh_row = box
        ttk.Label(box, text="Reîmprospătare cu Chrome:", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 10))
        self.parallel_var = tk.StringVar(value=str(settings.refresh_parallel))
        self.timeout_var = tk.StringVar(value=str(int(settings.refresh_timeout_s)))
        parallel_spin = ttk.Spinbox(box, from_=1, to=REFRESH_PARALLEL_MAX, width=3,
                                    textvariable=self.parallel_var, command=self._save_refresh_options)
        parallel_spin.pack(side=tk.LEFT)
        ttk.Label(box, text="taburi odată   ·   max", style="Muted.TLabel").pack(side=tk.LEFT, padx=(8, 8))
        timeout_spin = ttk.Spinbox(box, from_=REFRESH_TIMEOUT_MIN_S, to=REFRESH_TIMEOUT_MAX_S,
                                   increment=5, width=4, textvariable=self.timeout_var,
                                   command=self._save_refresh_options)
        timeout_spin.pack(side=tk.LEFT)
        ttk.Label(box, text="secunde / canal   (tabul se închide după ce prinde streamul)", style="Muted.TLabel").pack(side=tk.LEFT, padx=(8, 0))
        for spin in (parallel_spin, timeout_spin):
            spin.bind("<Return>", self._save_refresh_options)
            spin.bind("<FocusOut>", self._save_refresh_options)

        self._build_monitor_row(parent)

        # ---- rând 3: filtre + editare ----
        row3 = ttk.Frame(parent)
        row3.pack(fill=tk.X, pady=(12, 8))
        ttk.Label(row3, text="Caută:").pack(side=tk.LEFT)
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self.refresh_tree())
        ttk.Entry(row3, textvariable=self.filter_var, width=16).pack(side=tk.LEFT, padx=(4, 10))
        self.view_var = tk.StringVar(value=VIEW_FILTERS[0])
        view = ttk.Combobox(row3, textvariable=self.view_var, values=VIEW_FILTERS,
                            state="readonly", width=24)
        view.pack(side=tk.LEFT)
        view.bind("<<ComboboxSelected>>", lambda _e: self.refresh_tree())
        self.count_var = tk.StringVar()
        ttk.Label(row3, textvariable=self.count_var, style="Muted.TLabel").pack(side=tk.LEFT, padx=12)

        for text, command in (
            ("Alege EPG…", self.edit_epg),
            ("Interval…", self.edit_interval),
            ("Grup…", self.edit_group),
            ("Include", self.toggle_enabled),
            ("▼", lambda: self.move(1)),   # împachetate de la dreapta: apar ca ▲ ▼
            ("▲", lambda: self.move(-1)),
        ):
            primary = text.startswith("Alege")
            ttk.Button(
                row3, text=text, command=command,
                width=3 if len(text) < 3 else None,
                **bs("primary-outline" if primary else "secondary-outline"),
            ).pack(side=tk.RIGHT, padx=3)

        # ---- tabel ----
        frame = ttk.Frame(parent)
        frame.pack(fill=tk.BOTH, expand=True)

        self.tree = ttk.Treeview(
            frame, columns=[c[0] for c in COLUMNS], show="headings", selectmode="extended"
        )
        for col, heading, width, anchor in COLUMNS:
            self.tree.heading(col, text=heading)
            self.tree.column(col, width=width, anchor=anchor, stretch=col in ("name", "now", "monitor"))

        scroll_y = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll_y.grid(row=0, column=1, sticky="ns")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        self._apply_tag_colors()

        self.tree.bind("<Double-Button-1>", lambda _e: self.edit_epg())
        self.tree.bind("<space>", lambda _e: (self.toggle_enabled(), "break")[1])
        for button in ("<Button-3>", "<Button-2>"):
            self.tree.bind(button, self._popup_menu)

        self.menu = tk.Menu(self.tree, tearoff=False)
        style_menu(self.menu, self.app.palette)
        self.menu.add_command(label="Alege EPG…", command=self.edit_epg)
        self.menu.add_command(label="Fără EPG", command=lambda: self._set_mode(EPG_NONE))
        self.menu.add_command(label="EPG automat", command=lambda: self._set_mode(EPG_AUTO))
        self.menu.add_separator()
        self.menu.add_command(label="Interval de verificare…", command=self.edit_interval)
        self.menu.add_command(label="Grup…", command=self.edit_group)
        self.menu.add_command(label="Include/Exclude din export", command=self.toggle_enabled)
        self.menu.add_separator()
        self.menu.add_command(label="Verifică selecția", command=self.recheck_selected)
        self.menu.add_command(label="Reîmprospătează linkul (Chrome)", command=self.refresh_selected)
        self.menu.add_command(label="Copiază stream", command=self.copy_stream)
        self.menu.add_command(label="Copiază comandă VLC", command=self.copy_vlc)
        self.menu.add_separator()
        self.menu.add_command(label="➕ Adaugă sursă fallback…", command=self.add_fallback)
        self.menu.add_command(label="✏️ Editează surse fallback…", command=self.edit_fallbacks)

        self.refresh_tree()
        self._update_epg_info()
        self.driver.start()   # dacă monitorizarea era activă la ultima închidere

    def _build_monitor_row(self, parent: ttk.Frame) -> None:
        """Monitorizare automată: pornire + interval + reîncercări (toate editabile)."""
        settings = self.app.settings
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=(12, 0))

        self.monitor_var = tk.BooleanVar(value=settings.monitor_enabled)
        ttk.Checkbutton(row, text="Monitorizare automată", variable=self.monitor_var,
                        command=self.toggle_monitor, **bs("round-toggle")).pack(side=tk.LEFT, padx=(0, 16))

        self._spin_vars: dict[str, tk.StringVar] = {}

        def spin(attr: str, width: int):
            low, high, step = MONITOR_SPINS[attr]
            var = tk.StringVar(value=str(getattr(settings, attr)))
            self._spin_vars[attr] = var
            widget = ttk.Spinbox(row, from_=low, to=high, increment=step, width=width,
                                 textvariable=var, command=self._save_monitor_options)
            widget.bind("<Return>", self._save_monitor_options)
            widget.bind("<FocusOut>", self._save_monitor_options)
            widget.pack(side=tk.LEFT)

        def label(text: str, pad=(8, 8)) -> None:
            ttk.Label(row, text=text, style="Muted.TLabel").pack(side=tk.LEFT, padx=pad)

        label("verifică la fiecare", (0, 8))
        spin("monitor_interval_min", 5)
        label("min   ·   dacă pică: reîncearcă max")
        spin("monitor_max_attempts", 3)
        label("ori, la")
        spin("monitor_retry_min_s", 4)
        label("–", (4, 4))
        spin("monitor_retry_max_s", 4)
        label("s distanță")

        self.monitor_info_var = tk.StringVar(value=self.driver.summary())
        ttk.Label(self._refresh_row, textvariable=self.monitor_info_var,
                  style="Muted.TLabel").pack(side=tk.RIGHT)

    def on_browser_state(self, state: str) -> None:
        if state != "ready":
            self.driver.cancel_captures()
        if state != "ready" and self._refresh is not None:
            self._stop_refresh("Chrome s-a oprit; reîmprospătarea a fost întreruptă.")

    def on_epg_changed(self) -> None:
        self._update_epg_info()
        self.refresh_tree()

    def on_theme_changed(self) -> None:
        self._apply_tag_colors()
        style_menu(self.menu, self.app.palette)
        self.refresh_tree()

    def on_close(self) -> None:
        # Valorile tastate dar necomise (fără Enter / fără a ieși din câmp) s-ar pierde altfel.
        self._save_refresh_options()
        self._save_monitor_options()
        self.driver.stop()

    def _apply_tag_colors(self) -> None:
        """Rândurile OK au culoarea normală (lista rămâne calmă); doar problemele se colorează."""
        pal = self.app.palette
        for tag, color in (
            ("st_ok", pal.input_fg),
            ("st_bad", pal.bad),
            ("st_warn", pal.warn),
            ("st_none", pal.muted),
            ("off", pal.muted),
        ):
            self.tree.tag_configure(tag, foreground=color)
        self.tree.tag_configure("odd", background=pal.stripe)
        self.tree.tag_configure("even", background=pal.input_bg)

    def on_catalog_changed(self) -> None:
        self.refresh_tree()

    def on_stream_changed(self, key: str) -> None:
        self._update_row(key)

    def _save_epg_url(self) -> None:
        """Salvează adresa EPG; una nouă se descarcă imediat (cache-ul vechi era de la alta)."""
        url = self.epg_url_var.get().strip()
        settings = self.app.settings
        if url == settings.epg_url:
            return
        if not is_http_url(url):
            messagebox.showerror("EPG", "Adresa EPG trebuie să înceapă cu http:// sau https://")
            self.epg_url_var.set(settings.epg_url)
            return
        settings.epg_url = url
        self.app.save_settings()
        self.app.log_line(Kind.INFO, f"Adresa EPG: {url}")
        self.download_epg()

    def _save_options(self) -> None:
        self.app.settings.export_only_ok = bool(self.only_ok_var.get())
        self.app.settings.export_groups = bool(self.groups_var.get())
        self.app.save_settings()

    # --------------------------------------------------------
    # TABEL
    # --------------------------------------------------------

    def _view_entries(self) -> list[CatalogEntry]:
        query = self.filter_var.get().strip().lower()
        view = self.view_var.get()
        guide = self.app.guide
        streams = self.app.streams
        result: list[CatalogEntry] = []

        for entry in self.app.catalog.entries:
            if query and query not in " ".join(
                (entry.label, entry.source_label, entry.tvg_name, entry.tvg_id, entry.group)
            ).lower():
                continue

            record = streams.get(entry.key)
            tvg_id = entry.effective_tvg_id()

            if view == "Fără EPG" and tvg_id:
                continue
            if view.startswith("EPG invalid") and not (tvg_id and guide and not guide.has(tvg_id)):
                continue
            if view == "Fără stream" and record is not None:
                continue
            if view == "Stream cu probleme" and not (record and record.status in NEEDS_REFRESH):
                continue
            if view == "Neverificate" and not (record and record.status == ST_UNKNOWN):
                continue
            if view == "Dezactivate" and entry.enabled:
                continue
            result.append(entry)
        return result

    def _row(self, entry: CatalogEntry, position: int, stripe: int) -> tuple[tuple, tuple]:
        guide = self.app.guide
        record = self.app.streams.get(entry.key)
        tvg_id = entry.effective_tvg_id()

        epg_text = tvg_id or "—"
        now_text = ""
        if tvg_id and guide is not None:
            if not guide.has(tvg_id):
                epg_text += "  ⚠ nu e în EPG"
            else:
                current, _next = guide.now_next(tvg_id, count=1)
                if current is not None:
                    now_text = f"{current.start.astimezone():%H:%M} {current.title}"

        if record is None:
            stream_text, checked, tag = "— fără", "", "st_none"
            fallback_text = ""
        else:
            stream_text = STATUS_ICONS.get(record.status, record.status)
            checked = humanize_age(record.last_check)
            tag = {"ok": "st_ok", "dead": "st_bad", "decoy": "st_bad", "blocked": "st_warn",
                   "error": "st_warn"}.get(record.status, "st_none")
            fallback_text = f"{len(record.fallback_urls)} surse" if record.fallback_urls else ""

        mode = {EPG_AUTO: "auto", EPG_MANUAL: "manual", EPG_NONE: "fără"}[entry.epg_mode]
        values = (
            position,
            "✓" if entry.enabled else "",
            entry.display_name,
            entry.group,
            epg_text,
            mode,
            now_text,
            stream_text,
            fallback_text,
            checked,
            self._monitor_text(entry, record),
        )
        zebra = "odd" if stripe % 2 else "even"
        tags = ("off", zebra) if not entry.enabled else (tag, zebra)
        return values, tags

    def _monitor_text(self, entry: CatalogEntry, record) -> str:
        if not self.driver.enabled:
            return "" if entry.recheck_min == RECHECK_DEFAULT else self._interval_label(entry)
        return self.driver.monitor.status_text(record, entry)

    @staticmethod
    def _interval_label(entry: CatalogEntry) -> str:
        if entry.recheck_min == RECHECK_OFF:
            return "oprit"
        return f"la {entry.recheck_min} min" if entry.recheck_min > 0 else ""

    def update_monitor_column(self) -> None:
        """Reîmprospătează doar coloana de timp (rulează la fiecare tick, e ieftin)."""
        for key in self.tree.get_children():
            entry = self.app.catalog.get(key)
            if entry is not None:
                text = self._monitor_text(entry, self.app.streams.get(key))
                if self.tree.set(key, "monitor") != text:
                    self.tree.set(key, "monitor", text)

    def refresh_row(self, key: str) -> None:
        self._update_row(key)

    def recheck_running(self) -> bool:
        return self._job is not None and self._job.is_running()

    def manual_refresh_running(self) -> bool:
        return self._refresh is not None

    def refresh_tree(self) -> None:
        selected = set(self.tree.selection())
        scroll = self.tree.yview()[0]

        self.tree.delete(*self.tree.get_children())
        order = {e.key: i for i, e in enumerate(self.app.catalog.entries, start=1)}
        shown = self._view_entries()

        for index, entry in enumerate(shown):
            values, tags = self._row(entry, order[entry.key], index)
            self.tree.insert("", tk.END, iid=entry.key, values=values, tags=tags)

        keep = [k for k in selected if self.tree.exists(k)]
        if keep:
            self.tree.selection_set(keep)
        self.tree.yview_moveto(scroll)

        total = len(self.app.catalog.entries)
        self.count_var.set(f"{len(shown)} din {total} canale")

    def _update_row(self, key: str) -> None:
        entry = self.app.catalog.get(key)
        if entry is None or not self.tree.exists(key):
            return
        position = self.app.catalog.entries.index(entry) + 1
        values, tags = self._row(entry, position, self.tree.index(key))
        self.tree.item(key, values=values, tags=tags)

    def _selected_entries(self) -> list[CatalogEntry]:
        entries = []
        for key in self.tree.selection():
            entry = self.app.catalog.get(key)
            if entry is not None:
                entries.append(entry)
        return entries

    def _popup_menu(self, event) -> None:
        row = self.tree.identify_row(event.y)
        if row:
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            self.menu.tk_popup(event.x_root, event.y_root)

    def _update_epg_info(self) -> None:
        guide = self.app.guide
        if guide is None:
            self.epg_info_var.set("EPG: neîncărcat (apasă «Descarcă EPG»)")
            return
        stamp = datetime.fromtimestamp(guide.file_mtime).strftime("%d.%m %H:%M") if guide.file_mtime else "?"
        self.epg_info_var.set(
            f"EPG: {len(guide)} canale, {guide.programme_count} emisiuni, descărcat {stamp}"
        )

    # --------------------------------------------------------
    # EDITARE
    # --------------------------------------------------------

    def edit_epg(self) -> None:
        entries = self._selected_entries()
        if not entries:
            messagebox.showinfo("EPG", "Selectează un canal.")
            return
        guide = self.app.guide
        if guide is None:
            messagebox.showinfo("EPG", "EPG-ul nu este încărcat. Apasă «Descarcă EPG» mai întâi.")
            return

        entry = entries[0]
        result = EpgPicker(self.app, entry, guide).show()
        if result is None:
            return

        mode, tvg_id = result
        self.app.catalog.set_epg(entry.key, tvg_id, mode)
        self.app.save_catalog()
        self._update_row(entry.key)
        self.app.notify_catalog_changed(source=self)
        shown = tvg_id or "fără EPG"
        if mode == EPG_AUTO and not tvg_id:
            shown = "nicio potrivire automată"
        self.app.log_line(Kind.INFO, f"EPG {entry.display_name}: {shown} ({mode})")

    def _set_mode(self, mode: str) -> None:
        entries = self._selected_entries()
        guide = self.app.guide
        for entry in entries:
            tvg_id = ""
            if mode == EPG_AUTO and guide is not None:
                tvg_id = guide.auto_match(entry.tvg_id, entry.label, entry.tvg_name, entry.source_label)
            self.app.catalog.set_epg(entry.key, tvg_id, mode)
            self._update_row(entry.key)
        if entries:
            self.app.save_catalog()
            self.app.notify_catalog_changed(source=self)

    def edit_group(self) -> None:
        entries = self._selected_entries()
        if not entries:
            messagebox.showinfo("Grup", "Selectează unul sau mai multe canale.")
            return
        groups = sorted({e.group for e in self.app.catalog.entries if e.group})
        answer = simpledialog.askstring(
            "Grup",
            "Numele grupului (gol = fără grup).\nGrupuri existente: " + (", ".join(groups) or "—"),
            initialvalue=entries[0].group,
            parent=self.app.root,
        )
        if answer is None:
            return
        for entry in entries:
            entry.group = answer.strip()
            self._update_row(entry.key)
        self.app.save_catalog()

    def toggle_enabled(self) -> None:
        entries = self._selected_entries()
        if not entries:
            return
        # Dacă măcar unul e activ, dezactivăm toate; altfel le activăm.
        new_state = not any(e.enabled for e in entries)
        for entry in entries:
            entry.enabled = new_state
            self._update_row(entry.key)
        self.app.save_catalog()

    def move(self, delta: int) -> None:
        if self.filter_var.get().strip() or self.view_var.get() != VIEW_FILTERS[0]:
            messagebox.showinfo(
                "Ordine", "Ordinea se schimbă doar cu lista completă (fără căutare și fără filtru)."
            )
            return
        keys = [k for k in self.tree.selection()]
        if not keys:
            return

        catalog = self.app.catalog
        index_of = {e.key: i for i, e in enumerate(catalog.entries)}
        positions = sorted(index_of[k] for k in keys if k in index_of)
        if (delta < 0 and positions[0] == 0) or (delta > 0 and positions[-1] == len(catalog.entries) - 1):
            return  # blocul selectat e deja la margine

        order = positions if delta < 0 else list(reversed(positions))
        for pos in order:
            catalog.move(catalog.entries[pos].key, delta)

        self.app.save_catalog()
        self.refresh_tree()
        self.tree.selection_set([k for k in keys if self.tree.exists(k)])
        if keys and self.tree.exists(keys[0]):
            self.tree.see(keys[0])
        self.app.notify_catalog_changed(source=self)

    def toggle_monitor(self) -> None:
        self.driver.set_enabled(bool(self.monitor_var.get()))

    def _save_monitor_options(self, _event=None) -> None:
        settings = self.app.settings
        values: dict[str, int] = {}
        for attr, var in self._spin_vars.items():
            low, high, _step = MONITOR_SPINS[attr]
            try:
                number = int(float(str(var.get()).replace(",", ".").strip()))
            except (ValueError, tk.TclError):
                number = getattr(settings, attr)
            values[attr] = max(low, min(high, number))
        values["monitor_retry_max_s"] = max(values["monitor_retry_max_s"], values["monitor_retry_min_s"])

        changed = False
        for attr, number in values.items():
            self._spin_vars[attr].set(str(number))   # valoarea invalidă din câmp se corectează la loc
            if getattr(settings, attr) != number:
                setattr(settings, attr, number)
                changed = True
        if changed:
            self.app.save_settings()
            self.update_monitor_column()

    def edit_interval(self) -> None:
        entries = self._selected_entries()
        if not entries:
            messagebox.showinfo("Interval", "Selectează unul sau mai multe canale.")
            return

        current = entries[0].recheck_min
        initial = "" if current == RECHECK_DEFAULT else ("0" if current == RECHECK_OFF else str(current))
        answer = simpledialog.askstring(
            "Interval de verificare",
            "Minute între verificări pentru canalele selectate.\n"
            f"Gol = intervalul implicit ({self.app.settings.monitor_interval_min} min).\n"
            "0 sau «off» = fără monitorizare automată pentru ele.",
            initialvalue=initial,
            parent=self.app.root,
        )
        if answer is None:
            return
        try:
            minutes = parse_interval_text(answer)
        except ValueError:
            messagebox.showerror("Interval", "Introdu un număr de minute (minim 1), «off» sau lasă gol.")
            return

        for entry in entries:
            entry.recheck_min = minutes
            record = self.app.streams.get(entry.key)
            if record is not None:
                self.driver.monitor.reschedule(record, entry)  # reprogramare de la zero
            self._update_row(entry.key)
        self.driver.dirty = True
        self.app.save_catalog()
        self.app.save_streams()
        label = {RECHECK_DEFAULT: "implicit", RECHECK_OFF: "oprit"}.get(minutes, f"{minutes} min")
        self.app.log_line(Kind.INFO, f"Interval de verificare ({label}) setat pentru {len(entries)} canale.")

    def copy_stream(self) -> None:
        entries = self._selected_entries()
        record = self.app.streams.get(entries[0].key) if entries else None
        if record is None:
            self.app.log_line(Kind.WARNING, "Canalul selectat nu are stream.")
            return
        self.app.to_clipboard(record.url)
        self.app.log_line(Kind.INFO, "URL-ul streamului a fost copiat.")

    def copy_vlc(self) -> None:
        entries = self._selected_entries()
        record = self.app.streams.get(entries[0].key) if entries else None
        if record is None:
            self.app.log_line(Kind.WARNING, "Canalul selectat nu are stream.")
            return
        referer = record.referer or entries[0].referer
        command = (
            f'vlc --http-referrer="{referer}" "{record.url}"' if referer else f'vlc "{record.url}"'
        )
        self.app.to_clipboard(command)
        self.app.log_line(Kind.INFO, "Comanda VLC a fost copiată.")

    # --------------------------------------------------------
    # FALLBACK
    # --------------------------------------------------------

    def add_fallback(self) -> None:
        """Deschide fereastra surselor și cere direct o pagină web nouă."""
        dialog = self._open_fallbacks()
        if dialog is not None:
            dialog.add()

    def edit_fallbacks(self) -> None:
        """Toate sursele fallback ale canalului: editare, ordine, ștergere, testare."""
        self._open_fallbacks()

    def _open_fallbacks(self) -> FallbackDialog | None:
        entries = self._selected_entries()
        if not entries:
            messagebox.showinfo("Fallback", "Selectează un canal.")
            return None
        entry = entries[0]
        if self.app.streams.get(entry.key) is None:
            messagebox.showinfo("Fallback", f"Canalul '{entry.display_name}' nu are stream principal.")
            return None
        if self.fallback_dialog is not None:
            self.fallback_dialog.close()  # oprește și un test în curs
        self.fallback_dialog = FallbackDialog(self, entry.key, entry.display_name)
        return self.fallback_dialog

    # --------------------------------------------------------
    # EPG
    # --------------------------------------------------------

    def download_epg(self) -> None:
        self.app.refresh_epg(force=True)

    def _normalize_epg_ids(self, guide) -> int:
        """Scrie în catalog ID-ul exact din ghid pentru ID-urile care diferă doar prin spații
        sau majuscule («Antena 1.ro» -> «Antena1.ro»). Sigur și pentru canalele manuale: e
        același ID, scris cum îl are ghidul. Întoarce câte ID-uri s-au schimbat."""
        renamed = 0
        for entry in self.app.catalog.entries:
            tvg_id = entry.tvg_id.strip()
            if not tvg_id or entry.epg_mode == EPG_NONE or guide.has(tvg_id):
                if tvg_id != entry.tvg_id and tvg_id and guide.has(tvg_id):
                    entry.tvg_id, renamed = tvg_id, renamed + 1
                continue
            # Potrivit în ghid, altfel măcar fără spații (ca ID-urile open-epg).
            fixed = guide.resolve_id(tvg_id) or "".join(tvg_id.split())
            if fixed != entry.tvg_id:
                entry.tvg_id, renamed = fixed, renamed + 1
        if renamed:
            self.app.save_catalog()
            self.refresh_tree()
            self.app.notify_catalog_changed(source=self)
            self.app.log_line(Kind.INFO, f"ID-uri EPG redenumite ca în ghid: {renamed}.")
        return renamed

    def auto_match_all(self) -> None:
        guide = self.app.guide
        if guide is None:
            messagebox.showinfo("EPG", "EPG-ul nu este încărcat. Apasă «Descarcă EPG» mai întâi.")
            return

        self._normalize_epg_ids(guide)
        changed, unmatched = 0, []
        for entry in self.app.catalog.entries:
            if entry.epg_mode != EPG_AUTO:
                continue  # manual / fără EPG: nu se ating niciodată automat
            if entry.tvg_id and guide.has(entry.tvg_id):
                continue
            match = guide.auto_match(entry.tvg_id, entry.label, entry.tvg_name, entry.source_label)
            if match:
                entry.tvg_id = match
                changed += 1
            else:
                unmatched.append(entry.display_name)

        if changed:
            self.app.save_catalog()
            self.refresh_tree()
            self.app.notify_catalog_changed(source=self)

        self.app.log_line(Kind.INFO, f"Auto-potrivire EPG: {changed} canale potrivite.")
        if unmatched:
            self.app.log_line(
                Kind.WARNING,
                f"Fără potrivire automată ({len(unmatched)}): {', '.join(unmatched)}. "
                "Dublu-click pe canal pentru a alege manual din EPG.",
            )

    # --------------------------------------------------------
    # VERIFICARE (HTTP, fără Chrome)
    # --------------------------------------------------------

    def _check_items(self, entries: list[CatalogEntry]) -> list[CheckItem]:
        items = []
        for entry in entries:
            record = self.app.streams.get(entry.key)
            if record is not None and record.url:
                items.append(CheckItem(entry.key, record.url, record.referer or entry.referer))
        return items

    def toggle_recheck(self) -> None:
        if self._job is not None and self._job.is_running():
            self._job.cancel()
            self.app.log_line(Kind.INFO, "Verificarea se oprește...")
            return
        self._start_recheck(self._check_items(self.app.catalog.entries))

    def recheck_selected(self) -> None:
        if self._job is not None and self._job.is_running():
            self.app.log_line(Kind.WARNING, "O verificare rulează deja.")
            return
        self._start_recheck(self._check_items(self._selected_entries()))

    def _start_recheck(self, items: list[CheckItem]) -> None:
        if not items:
            self.app.log_line(Kind.WARNING, "Nu există streamuri de verificat.")
            return

        settings = self.app.settings
        self._unsaved_checks = 0
        self._job = RecheckJob(
            items, self.app.events, settings.recheck_workers, settings.recheck_timeout_s
        )
        self._job.start()
        if self.check_button is not None:
            self.check_button.configure(text="Oprește verificarea")
        self.app.log_line(Kind.INFO, f"Verific {len(items)} streamuri (HTTP, fără Chrome)...")

    def handle_event(self, event: Event) -> bool:
        if event.kind == Kind.FALLBACK and self._refresh is not None:
            key, run_id = event.data["key"], event.data["run_id"]
            slot = self._refresh.inflight.get(key)
            if slot is not None and slot.run_id == run_id:
                entry = self.app.catalog.get(key)
                self.app.log_line(Kind.INFO, f"{entry.display_name if entry else key}: {event.message}")
                return True
        if event.kind == Kind.FALLBACK:
            driver = getattr(self, "driver", None)
            key = driver.fallback_key(event.data["run_id"]) if driver is not None else None
            if key is not None:
                entry = self.app.catalog.get(key)
                self.app.log_line(Kind.INFO, f"{entry.display_name if entry else key}: {event.message}")
                return True
            if self.fallback_dialog is not None:
                self.fallback_dialog.on_event(event.data)
            return False  # rămâne și în log
        if event.kind == Kind.RECORDER:
            if self.fallback_dialog is not None:
                self.fallback_dialog.on_recorder_event(event.data)
            return False  # rămâne și în log
        if event.kind == Kind.RECHECK_PROGRESS:
            key, result, done, total = event.data
            self._on_check_result(key, result, done, total)
            return True

        if event.kind == Kind.RECHECK_DONE:
            self._on_check_done(event.data)
            return True

        return False

    def _on_check_result(self, key: str, result: CheckResult, done: int, total: int) -> None:
        monitor_owned = self.driver.owns_check(key)   # monitorul își loghează singur tranzițiile
        self.app.streams.apply_check(key, result.status, result.detail)
        self.driver.dirty = True
        self.driver.on_check_result(key, result)
        self._update_row(key)
        self.app.notify_stream_changed(key, source=self)

        if result.status != ST_OK and not monitor_owned:
            entry = self.app.catalog.get(key)
            name = entry.display_name if entry else key
            self.app.log_line(
                Kind.WARNING, f"{name}: {STATUS_LABELS.get(result.status, result.status)} — {result.detail}"
            )

        self._unsaved_checks += 1
        if self._unsaved_checks >= 15:
            self.app.save_streams()
            self._unsaved_checks = 0
        self.app.set_status(f"Verificare: {done}/{total}")

    def _on_check_done(self, summary: dict) -> None:
        self.app.save_streams()
        self._unsaved_checks = 0
        self._job = None
        if self.check_button is not None:
            self.check_button.configure(text="Verifică streamurile")

        counts: dict[str, int] = summary.get("counts", {})
        parts = [f"{STATUS_LABELS.get(k, k)}: {v}" for k, v in sorted(counts.items())]
        suffix = " (oprită)" if summary.get("cancelled") else ""
        self.app.log_line(
            Kind.INFO,
            f"Verificare terminată{suffix}: {summary.get('done', 0)}/{summary.get('total', 0)} — "
            + (", ".join(parts) or "nimic verificat"),
        )

        dupes = self.app.streams.duplicates()
        for group in dupes:
            names = [(self.app.catalog.get(k).display_name if self.app.catalog.get(k) else k) for k in group]
            self.app.log_line(Kind.WARNING, f"Același stream la mai multe canale: {', '.join(names)}")

    # --------------------------------------------------------
    # REÎMPROSPĂTARE CU CHROME (canalele cu stream mort)
    # --------------------------------------------------------
    # Fiecare canal se deschide într-un TAB propriu, care se închide imediat ce streamul e prins
    # (sau la timeout/eroare). Câte taburi rulează odată se setează din interfață și se citește
    # LIVE din setări: poți schimba valoarea chiar în timpul unei reîmprospătări.

    def _read_refresh_options(self) -> tuple[int, float]:
        def number(var: tk.StringVar, default: float) -> float:
            try:
                return float(str(var.get()).replace(",", ".").strip())
            except (ValueError, tk.TclError):
                return default

        settings = self.app.settings
        parallel = int(max(1, min(REFRESH_PARALLEL_MAX, number(self.parallel_var, settings.refresh_parallel))))
        timeout = max(REFRESH_TIMEOUT_MIN_S, min(REFRESH_TIMEOUT_MAX_S,
                                                 number(self.timeout_var, settings.refresh_timeout_s)))
        return parallel, float(int(timeout))

    def _save_refresh_options(self, _event=None) -> None:
        parallel, timeout = self._read_refresh_options()
        self.parallel_var.set(str(parallel))      # valoarea invalidă din câmp se corectează la loc
        self.timeout_var.set(str(int(timeout)))
        settings = self.app.settings
        if (parallel, timeout) != (settings.refresh_parallel, settings.refresh_timeout_s):
            settings.refresh_parallel, settings.refresh_timeout_s = parallel, timeout
            self.app.save_settings()

    def toggle_refresh(self) -> None:
        if self._refresh is not None:
            self._stop_refresh("Reîmprospătare oprită de utilizator.")
            return

        keys = []
        for entry in self.app.catalog.entries:
            record = self.app.streams.get(entry.key)
            if not entry.enabled or not entry.embed_url:
                continue
            if record is None or record.status in NEEDS_REFRESH:
                keys.append(entry.key)

        if not keys:
            messagebox.showinfo(
                "Reîmprospătare",
                "Nu există canale cu stream mort sau lipsă (cu pagină embed cunoscută).\n"
                "Rulează întâi «Verifică streamurile».",
            )
            return

        self._begin_refresh(keys)

    def refresh_selected(self) -> None:
        """Click dreapta: reîmprospătează doar canalele selectate (indiferent de starea lor)."""
        if self._refresh is not None:
            self.app.log_line(Kind.WARNING, "O reîmprospătare rulează deja; oprește-o mai întâi.")
            return
        entries = self._selected_entries()
        keys = [e.key for e in entries if e.embed_url]
        if len(keys) < len(entries):
            self.app.log_line(
                Kind.WARNING,
                f"{len(entries) - len(keys)} canale selectate nu au pagină embed cunoscută; le sar.",
            )
        if not keys:
            return
        self._begin_refresh(keys, confirm=len(keys) > 5)  # 1-5 canale: pornește direct

    def _begin_refresh(self, keys: list[str], confirm: bool = True) -> None:
        if self.driver.slots:
            messagebox.showinfo(
                "Reîmprospătare",
                "Monitorizarea automată are o captură în curs. Așteaptă să se termine sau oprește "
                "monitorizarea, ca să nu deschidem taburi multe deodată pe site.",
            )
            return

        self._save_refresh_options()
        settings = self.app.settings
        minutes = max(1, round(len(keys) * 20 / settings.refresh_parallel / 60))
        if confirm and not messagebox.askyesno(
            "Reîmprospătare cu Chrome",
            f"Voi reîmprospăta {len(keys)} canale, câte {settings.refresh_parallel} odată "
            f"(max {settings.refresh_timeout_s:g} s/canal, aprox. {minutes} min).\n"
            "Fiecare tab se închide imediat ce prinde streamul. Poți opri oricând.\n\nContinui?",
        ):
            return

        self._refresh = _RefreshRun(keys)
        self._next_manual_start = 0.0
        if self.refresh_button is not None:
            self.refresh_button.configure(text="Oprește reîmprospătarea")
        self.app.log_line(
            Kind.INFO, f"Reîmprospătare: {len(keys)} canale, {settings.refresh_parallel} taburi odată."
        )
        self._refresh_pump()

    def _refresh_pump(self) -> None:
        """Rulează la ~300 ms: strânge capturile terminate, apoi umple sloturile libere."""
        run = self._refresh
        if run is None:
            return

        settings = self.app.settings
        now = time.monotonic()

        for key, slot in list(run.inflight.items()):
            # Plasă de siguranță: engine-ul are propriul timeout, dar nu ne bazăm doar pe el.
            limit = (fallback_limit_s(slot.sources)
                     if slot.sources else settings.refresh_timeout_s + 30)
            overdue = now - slot.started > limit
            if slot.future.done() or overdue:
                if not slot.future.done():
                    slot.future.cancel()
                del run.inflight[key]
                self._refresh_finished(run, key, slot)
                if self._refresh is not run:
                    return  # oprită în `_refresh_finished` (ex. anti-bot)

        # `refresh_parallel` e citit la fiecare pas: modificarea din interfață se aplică imediat.
        while (
            run.queue
            and len(run.inflight) < settings.refresh_parallel
            and time.monotonic() >= self._next_manual_start   # nu pornim taburile în rafală
        ):
            key = run.queue.pop(0)
            entry = self.app.catalog.get(key)
            if entry is None or not entry.embed_url:
                run.done += 1
                continue

            future = self.app.safe(
                self.app.browser.capture_stream, entry.embed_url, settings.refresh_timeout_s
            )
            if future is None:
                self._stop_refresh("Chrome nu rulează; reîmprospătarea s-a oprit.")
                return
            run.inflight[key] = _RefreshSlot(future, time.monotonic(), self._stream_url(key))
            self._next_manual_start = time.monotonic() + random.uniform(*MANUAL_STAGGER_S)

        self.app.set_status(
            f"Reîmprospătare {run.done}/{run.total}  ·  {len(run.inflight)} taburi deschise acum"
        )

        if not run.queue and not run.inflight:
            self._stop_refresh("Reîmprospătare terminată.")
            return

        self.app.root.after(300, self._refresh_pump)

    def _refresh_finished(self, run: "_RefreshRun", key: str, slot: CaptureSlot) -> None:
        entry = self.app.catalog.get(key)
        name = entry.display_name if entry else key

        try:
            result = slot.future.result(timeout=0)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - anulat / eroare engine
            result = {"url": "", "referer": "", "reason": str(exc) or "anulat"}

        if slot.sources:
            self._fallback_finished(run, key, name, slot, result)
            return

        url = result.get("url", "")
        reason = result.get("reason") or "?"
        if not url and not reason.lower().startswith("anti-bot") and self._start_fallback(run, key, name, slot, reason):
            return  # canalul rămâne în lucru până termină sursele fallback

        run.done += 1
        if not url:
            run.failed += 1
            self.app.log_line(Kind.WARNING, f"{name}: niciun stream prins ({reason})")
            if reason.lower().startswith("anti-bot"):
                # Insistența agravează blocarea: oprim tot și anunțăm și monitorizarea automată.
                self.driver.monitor.note_antibot()
                self._stop_refresh(
                    "Protecție anti-bot detectată pe site; am oprit reîmprospătarea. "
                    "Așteaptă ~30 min, apoi încearcă cu mai puține taburi odată."
                )
            return

        changed = self.app.streams.set_found(key, url, result.get("referer", ""))
        run.captured += 1
        self.app.save_streams()
        self.app.notify_stream_changed(key, source=self)
        self._update_row(key)
        self.app.log_line(Kind.INFO, f"{name}: " + ("stream nou prins." if changed else "același stream."))
        self._check_in_background(key)

    def _stream_url(self, key: str) -> str:
        record = self.app.streams.get(key)
        return record.url if record else ""

    def _start_fallback(self, run: "_RefreshRun", key: str, name: str,
                        slot: "_RefreshSlot", reason: str) -> bool:
        """Pornește sursele fallback în locul capturii eșuate (același slot din coadă)."""
        record = self.app.streams.get(key)
        sources = copy.deepcopy(record.fallback_sources) if record else []
        if not sources:
            return False

        dialog = self.fallback_dialog
        if dialog is not None and dialog.key == key:
            dialog.stop()  # nu testăm același canal de două ori în paralel
        driver = getattr(self, "driver", None)
        if driver is not None:
            driver.cancel_fallback(key)

        run_id = next_run_id()
        future = self.app.safe(self.app.browser.test_fallbacks, key, sources, run_id)
        if future is None:
            return False

        self.app.log_line(
            Kind.WARNING,
            f"{name}: niciun stream pe pagina principală ({reason}); încerc {len(sources)} surse fallback.",
        )
        run.inflight[key] = _RefreshSlot(future, time.monotonic(), slot.url_before,
                                         sources=len(sources), run_id=run_id)
        return True

    def _fallback_finished(self, run: "_RefreshRun", key: str, name: str,
                           slot: "_RefreshSlot", found: dict | None) -> None:
        run.done += 1
        url = (found or {}).get("url", "")
        if not url:
            run.failed += 1
            why = (found or {}).get("reason") or "nicio sursă fallback validă"
            self.app.log_line(Kind.WARNING, f"{name}: fără rezultat ({why})")
            return

        # Între timp streamul a fost schimbat din altă parte (Embed, dialog): acela e mai nou.
        if self._stream_url(key) != slot.url_before:
            self.app.log_line(Kind.INFO, f"{name}: stream schimbat între timp; ignor rezultatul fallback.")
            return

        self.app.streams.adopt_fallback(key, found)
        run.captured += 1
        self.app.save_streams()
        self.app.notify_stream_changed(key, source=self)
        self._update_row(key)
        self.app.log_line(Kind.INFO, f"{name}: stream nou salvat din fallback.")

    def _check_in_background(self, key: str) -> None:
        """Verifică HTTP streamul abia prins, fără să blocheze interfața sau Chrome."""
        record = self.app.streams.get(key)
        entry = self.app.catalog.get(key)
        if record is None or entry is None:
            return

        url, referer = record.url, record.referer or entry.referer
        timeout = self.app.settings.recheck_timeout_s
        events = self.app.events

        def work() -> None:
            events.put(Event(Kind.RECHECK_PROGRESS, data=(key, check_stream(url, referer, timeout), 1, 1)))

        threading.Thread(target=work, name="refresh-check", daemon=True).start()

    def _stop_refresh(self, message: str) -> None:
        run = self._refresh
        if run is None:
            return

        self._refresh = None
        run.queue.clear()
        for slot in run.inflight.values():
            slot.future.cancel()  # anulează captura => engine-ul închide tabul
        run.inflight.clear()

        if self.refresh_button is not None:
            self.refresh_button.configure(text="Reîmprospătează cu Chrome")
        self.app.save_streams()
        self.app.log_line(
            Kind.INFO,
            f"{message} {run.captured} streamuri prinse, {run.failed} fără rezultat "
            f"(din {run.total}).",
        )

    # --------------------------------------------------------
    # IMPORT / EXPORT
    # --------------------------------------------------------

    def import_m3u(self) -> None:
        path = filedialog.askopenfilename(
            title="Importă canale live dintr-un playlist M3U",
            initialdir=self.app.settings.last_dir or None,
            filetypes=[("Playlist M3U", "*.m3u *.m3u8"), ("All files", "*.*")],
        )
        if not path:
            return

        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            messagebox.showerror("Import", f"Nu pot citi fișierul: {exc}")
            return

        stats = import_live_m3u(text, self.app.catalog, self.app.streams, self.app.guide,
                                self.app.settings.main_url)
        self.app.remember_dir(path)
        self.app.save_catalog()
        self.app.save_streams()
        self.refresh_tree()
        self.app.notify_catalog_changed(source=self)
        self.app.log_line(
            Kind.INFO,
            f"Import: {stats.matched} canale existente, {stats.added} noi, {stats.streams} streamuri "
            f"actualizate, {stats.skipped} intrări ignorate (alt site / VOD).",
        )

    def export_playlist(self) -> None:
        guide = self.app.guide
        if guide is not None:
            self._normalize_epg_ids(guide)
        selection = select_export_items(
            self.app.catalog.entries,
            self.app.streams,
            guide,
            only_ok=bool(self.only_ok_var.get()),
            max_age_h=self.app.settings.export_max_age_h,
        )

        if not selection.items:
            messagebox.showinfo("Export", "Nu există niciun canal de exportat cu setările curente.")
            return

        path = filedialog.asksaveasfilename(
            title="Salvează playlistul live (cu EPG)",
            initialdir=self.app.settings.last_dir or None,
            initialfile="lista.m3u",
            defaultextension=".m3u",
            filetypes=[("Playlist M3U", "*.m3u"), ("All files", "*.*")],
        )
        if not path:
            return

        content = build_live_playlist(
            selection.items, [self.app.settings.epg_url], include_groups=bool(self.groups_var.get())
        )
        try:
            write_text(Path(path), content)
        except OSError as exc:
            messagebox.showerror("Export", f"Nu pot scrie fișierul: {exc}")
            return

        self.app.remember_dir(path)
        self.app.log_line(
            Kind.INFO,
            f"Exportat {len(selection.items)} canale în {path} (EPG: {self.app.settings.epg_url}).",
        )

        if selection.fixed_ids:
            self.app.log_line(
                Kind.INFO,
                f"ID-uri EPG corectate în playlist: {len(selection.fixed_ids)} "
                f"(ex. «{selection.fixed_ids[0][0]}» -> «{selection.fixed_ids[0][1]}»).",
            )
        if guide is None:
            self.app.log_line(
                Kind.WARNING, "EPG neîncărcat: ID-urile n-au putut fi verificate. Apasă «Descarcă EPG»."
            )

        if selection.skipped:
            reasons = Counter(reason for _name, reason in selection.skipped)
            self.app.log_line(
                Kind.INFO,
                "Omise: " + ", ".join(f"{count}× {reason}" for reason, count in reasons.most_common()),
            )
        for warning in selection.warnings[:12]:
            self.app.log_line(Kind.WARNING, warning)
        if len(selection.warnings) > 12:
            self.app.log_line(Kind.WARNING, f"... și încă {len(selection.warnings) - 12} avertismente EPG.")


class _RefreshSlot(CaptureSlot):
    """Canal în lucru: captura principală sau, dacă `sources` > 0, etapa fallback."""

    def __init__(self, future, started: float, url_before: str,
                 sources: int = 0, run_id: int = 0) -> None:
        super().__init__(future, started)
        self.url_before = url_before
        self.sources = sources
        self.run_id = run_id


class _RefreshRun:
    """Starea unei reîmprospătări: coada de canale și capturile aflate în lucru."""

    def __init__(self, keys: list[str]) -> None:
        self.queue = list(keys)
        self.total = len(keys)
        self.done = 0
        self.captured = 0
        self.failed = 0
        self.inflight: dict[str, CaptureSlot] = {}
