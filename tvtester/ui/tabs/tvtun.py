"""Tabul TvTun: canale salvate (buton ＋), scanare per canal / programată, VOD și LIVE.

Fără EPG. Canalele se țin minte în tvtun.json; fiecare are intervalul lui de scanare și,
opțional, rezolvarea automată a streamurilor pentru primele N programe VOD.
Scanările rulează într-un TAB PROPRIU, care se închide imediat ce termină.
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

from ...catalog.entries import (
    RECHECK_DEFAULT,
    RECHECK_OFF,
    ST_BLOCKED,
    ST_DEAD,
    ST_DECOY,
    ST_ERROR,
    ST_OK,
    ST_UNKNOWN,
)
from ...catalog.monitor import parse_interval_text
from ...catalog.tvtun_store import MAX_RESOLVE_FIRST, MODE_LIVE, MODE_VOD, TvTunEntry
from ...export.m3u import build_m3u_entries, write_text
from ...models import Event, Kind
from ...util import humanize_age, is_http_url, shorten, slugify_filename
from ..theme import bs, style_menu, style_text, style_toplevel, ttk
from ..tvtun_driver import TvTunDriver
from .base import BaseTab

COLUMNS = (
    ("n", "#", 40, tk.E),
    ("on", "Inc.", 52, tk.CENTER),
    ("name", "Canal", 210, tk.W),
    ("kind", "Tip", 60, tk.CENTER),
    ("result", "Rezultat", 220, tk.W),
    ("scan", "Ultimul scan", 115, tk.CENTER),
    ("interval", "Interval", 100, tk.CENTER),
    ("next", "Următorul scan", 210, tk.W),
)

ITEM_COLUMNS = (
    ("time", "Ora", 90, tk.CENTER),
    ("title", "Titlu film / program", 400, tk.W),
    ("stream", "Stream (.m3u8)", 240, tk.CENTER),
)


class TvTunTab(BaseTab):
    title = "TvTun"
    padding = 8

    def __init__(self, app) -> None:
        super().__init__(app)
        self.driver = TvTunDriver(self)
        self.scan_button: ttk.Button | None = None
        self.scan_all_button: ttk.Button | None = None
        self.resolve_button: ttk.Button | None = None
        self._details_key: str | None = None   # canalul ale cărui programe sunt afișate jos

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def build(self, parent: ttk.Frame) -> None:
        settings = self.app.settings

        # ---- rând 1: canale ----
        row1 = ttk.Frame(parent)
        row1.pack(fill=tk.X, pady=(2, 0))
        ttk.Button(row1, text="＋  Adaugă canale", command=self.open_add_dialog,
                   **bs("success")).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(row1, text="Șterge", command=self.remove_selected,
                   **bs("danger-outline")).pack(side=tk.LEFT, padx=4)
        ttk.Separator(row1, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12, pady=2)
        self.scan_button = self.app.add_action(row1, "Scanează selecția", self.scan_selected, style="primary")
        self.scan_all_button = self.app.add_action(row1, "Scanează toate", self.scan_all,
                                                   style="secondary-outline")
        ttk.Button(row1, text="Oprește scanările", command=self.stop_scans,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=4)
        ttk.Separator(row1, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12, pady=2)
        ttk.Button(row1, text="Opțiuni…", command=self.edit_options,
                   **bs("primary-outline")).pack(side=tk.LEFT, padx=4)
        ttk.Button(row1, text="Include", command=self.toggle_enabled,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=4)

        # ---- rând 2: scanare automată ----
        row2 = ttk.Frame(parent)
        row2.pack(fill=tk.X, pady=(12, 0))
        self.monitor_var = tk.BooleanVar(value=settings.tvtun_monitor_enabled)
        ttk.Checkbutton(row2, text="Scanare automată", variable=self.monitor_var,
                        command=self.toggle_monitor, **bs("round-toggle")).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(row2, text="la fiecare", style="Muted.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        self.interval_var = tk.StringVar(value=str(settings.tvtun_interval_min))
        spin = ttk.Spinbox(row2, from_=1, to=7 * 24 * 60, increment=5, width=5,
                           textvariable=self.interval_var, command=self._save_options)
        spin.pack(side=tk.LEFT)
        spin.bind("<Return>", self._save_options)
        spin.bind("<FocusOut>", self._save_options)
        ttk.Label(
            row2,
            text="min (implicit; fiecare canal poate avea altul)",
            style="Muted.TLabel",
        ).pack(side=tk.LEFT, padx=8)
        self.info_var = tk.StringVar(value=self.driver.summary())
        ttk.Label(row2, textvariable=self.info_var, style="Muted.TLabel").pack(side=tk.RIGHT)

        # ---- canale (sus) și detalii (jos) ----
        paned = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

        top = ttk.Frame(paned)
        paned.add(top, weight=4)
        self.tree = ttk.Treeview(top, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="extended", height=8)
        for col, heading, width, anchor in COLUMNS:
            self.tree.heading(col, text=heading)
            self.tree.column(col, width=width, anchor=anchor, stretch=col in ("name", "result", "next"))
        scroll = ttk.Scrollbar(top, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        top.rowconfigure(0, weight=1)
        top.columnconfigure(0, weight=1)

        bottom = ttk.LabelFrame(paned, text="  Detalii canal selectat  ", padding=10)
        paned.add(bottom, weight=1)

        self.detail_var = tk.StringVar(value="Selectează un canal.")
        ttk.Label(bottom, textvariable=self.detail_var, justify=tk.LEFT, wraplength=1100).pack(anchor=tk.W)

        actions = ttk.Frame(bottom)
        actions.pack(fill=tk.X, pady=(8, 6))
        self.resolve_button = self.app.add_action(actions, "Rezolvă streamurile selectate",
                                                  self.resolve_selected, style="primary")
        ttk.Button(actions, text="Verifică streamurile selectate", command=self.check_selected,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=3)
        ttk.Button(actions, text="Copiază VLC", command=self.copy_vlc,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=3)
        ttk.Button(actions, text="Exportă VOD selectate (.m3u)", command=self.export_vod,
                   **bs("success")).pack(side=tk.LEFT, padx=3)
        ttk.Button(actions, text="Copiază stream (.m3u8)", command=self.copy_live,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=3)

        items_frame = ttk.Frame(bottom)
        items_frame.pack(fill=tk.BOTH, expand=True)
        self.items_tree = ttk.Treeview(items_frame, columns=[c[0] for c in ITEM_COLUMNS],
                                       show="headings", selectmode="extended", height=4)
        for col, heading, width, anchor in ITEM_COLUMNS:
            self.items_tree.heading(col, text=heading)
            self.items_tree.column(col, width=width, anchor=anchor, stretch=col == "title")
        items_scroll = ttk.Scrollbar(items_frame, orient=tk.VERTICAL, command=self.items_tree.yview)
        self.items_tree.configure(yscrollcommand=items_scroll.set)
        self.items_tree.grid(row=0, column=0, sticky="nsew")
        items_scroll.grid(row=0, column=1, sticky="ns")
        items_frame.rowconfigure(0, weight=1)
        items_frame.columnconfigure(0, weight=1)

        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_details())
        self.tree.bind("<space>", lambda _e: (self.toggle_enabled(), "break")[1])
        self.menu = tk.Menu(self.tree, tearoff=False)
        style_menu(self.menu, self.app.palette)
        self.menu.add_command(label="Scanează acum", command=self.scan_selected)
        self.menu.add_command(label="Opțiuni…", command=self.edit_options)
        self.menu.add_command(label="Include/Exclude din scanarea automată", command=self.toggle_enabled)
        self.menu.add_separator()
        self.menu.add_command(label="Șterge", command=self.remove_selected)
        for button in ("<Button-3>", "<Button-2>"):
            self.tree.bind(button, self._popup_menu)

        self._apply_tag_colors()
        self.refresh_tree()
        self.driver.start()

    # --------------------------------------------------------
    # hook-uri ale taburilor
    # --------------------------------------------------------

    def handle_event(self, event: Event) -> bool:
        return False   # scanările vin prin pilot, nu prin coada de evenimente

    def on_browser_state(self, state: str) -> None:
        if state != "ready":
            self.driver.cancel_all()

    def on_theme_changed(self) -> None:
        self._apply_tag_colors()
        style_menu(self.menu, self.app.palette)
        self.refresh_tree()

    def on_close(self) -> None:
        self._save_options()
        self.driver.stop()

    def _apply_tag_colors(self) -> None:
        pal = self.app.palette
        for tree in (self.tree, self.items_tree):
            for tag, color in (("st_ok", pal.input_fg), ("st_bad", pal.bad), ("st_warn", pal.warn),
                               ("st_none", pal.muted), ("off", pal.muted)):
                tree.tag_configure(tag, foreground=color)
            tree.tag_configure("odd", background=pal.stripe)
            tree.tag_configure("even", background=pal.input_bg)

    # --------------------------------------------------------
    # tabel
    # --------------------------------------------------------

    def _result_text(self, entry: TvTunEntry) -> tuple[str, str]:
        """(text, etichetă de culoare) pentru coloana Rezultat."""
        if not entry.last_scan and not entry.last_error:
            return "— nescanat", "st_none"
        if entry.last_error and (not entry.mode or entry.status == ST_DEAD):
            return f"⚠ {shorten(entry.last_error, 38)}", "st_warn"
        if entry.mode == MODE_VOD:
            resolved = sum(1 for item in entry.items if item.stream_url)
            return f"✓ {len(entry.items)} programe ({resolved} cu stream)", "st_ok"
        return {
            ST_OK: ("✓ LIVE funcționează", "st_ok"),
            ST_DEAD: ("✗ LIVE mort", "st_bad"),
            ST_DECOY: ("✗ LIVE decoy", "st_bad"),
            ST_BLOCKED: ("⚠ LIVE blocat", "st_warn"),
            ST_ERROR: ("⚠ eroare rețea", "st_warn"),
        }.get(entry.status, ("○ LIVE neverificat", "st_none"))

    @staticmethod
    def _interval_text(entry: TvTunEntry) -> str:
        if entry.recheck_min == RECHECK_OFF:
            return "oprit"
        return f"{entry.recheck_min} min" if entry.recheck_min > 0 else "implicit"

    def _row(self, entry: TvTunEntry, position: int, stripe: int) -> tuple[tuple, tuple]:
        result_text, tag = self._result_text(entry)
        values = (
            position,
            "✓" if entry.enabled else "",
            entry.display_name,
            entry.mode or "—",
            result_text,
            humanize_age(entry.last_scan) if entry.last_scan else "—",
            self._interval_text(entry),
            self.driver.row_status(entry) if entry.enabled else "exclus",
        )
        zebra = "odd" if stripe % 2 else "even"
        return values, (("off", zebra) if not entry.enabled else (tag, zebra))

    def refresh_tree(self) -> None:
        selected = set(self.tree.selection())
        scroll = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        for index, entry in enumerate(self.app.tvtun.entries):
            values, tags = self._row(entry, index + 1, index)
            self.tree.insert("", tk.END, iid=entry.key, values=values, tags=tags)
        keep = [k for k in selected if self.tree.exists(k)]
        if keep:
            self.tree.selection_set(keep)
        self.tree.yview_moveto(scroll)
        self._show_details()
        self.info_var.set(self.driver.summary())

    def refresh_row(self, key: str) -> None:
        entry = self.app.tvtun.get(key)
        if entry is None or not self.tree.exists(key):
            return
        index = self.tree.index(key)
        values, tags = self._row(entry, index + 1, index)
        self.tree.item(key, values=values, tags=tags)
        if key in self.tree.selection():
            self._show_details()

    def refresh_all_rows(self) -> None:
        """Rulează la fiecare tick: actualizează numărătoarea inversă doar acolo unde s-a schimbat."""
        for index, key in enumerate(self.tree.get_children()):
            entry = self.app.tvtun.get(key)
            if entry is None:
                continue
            values, tags = self._row(entry, index + 1, index)
            if tuple(str(v) for v in values) != tuple(str(v) for v in self.tree.item(key, "values")):
                self.tree.item(key, values=values, tags=tags)
        self.info_var.set(self.driver.summary())

    def _selected(self) -> list[TvTunEntry]:
        found = []
        for key in self.tree.selection():
            entry = self.app.tvtun.get(key)
            if entry is not None:
                found.append(entry)
        return found

    def _popup_menu(self, event) -> None:
        row = self.tree.identify_row(event.y)
        if row:
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            self.menu.tk_popup(event.x_root, event.y_root)

    def _show_details(self) -> None:
        selected = self._selected()
        entry = selected[0] if len(selected) == 1 else None

        # Același canal (refresh de fundal: scanare pornită/terminată, verificare): păstrăm programele
        # alese de utilizator și poziția de derulare, altfel «Rezolvă streamurile selectate» ar
        # lucra pe o selecție care a dispărut între timp.
        keep_ids: tuple[str, ...] = ()
        scroll = 0.0
        if entry is not None and entry.key == self._details_key:
            keep_ids = tuple(self.items_tree.selection())
            scroll = self.items_tree.yview()[0]

        self.items_tree.delete(*self.items_tree.get_children())
        if entry is None:
            self._details_key = None
            self.detail_var.set("Selectează un canal." if not selected else f"{len(selected)} canale selectate.")
            return
        self._details_key = entry.key
        lines = [f"{entry.display_name}   ·   {entry.url}"]
        if entry.mode == MODE_LIVE:
            now = f"  ·  acum: {entry.now_time} {entry.now_title}".rstrip() if entry.now_title else ""
            lines.append("LIVE" + now)
            lines.append(f"Stream: {shorten(entry.live_url, 100) if entry.live_url else 'încă nedetectat'}")
        elif entry.mode == MODE_VOD:
            lines.append(f"VOD  ·  {len(entry.items)} programe (rezolvă automat primele {entry.resolve_first})")
        if entry.last_error:
            lines.append(f"Ultima eroare: {entry.last_error}")
        self.detail_var.set("\n".join(lines))

        shown: set[str] = set()
        for item in entry.items:
            if item.prog_id in shown:   # iid duplicat = TclError (posibil într-un tvtun.json editat de mână)
                continue
            self.items_tree.insert("", tk.END, iid=item.prog_id,
                                   values=(item.time_str, item.title, self._item_stream_text(entry, item)),
                                   tags=("odd" if len(shown) % 2 else "even",))
            shown.add(item.prog_id)

        keep = [iid for iid in keep_ids if self.items_tree.exists(iid)]
        if keep:
            self.items_tree.selection_set(keep)
        if scroll:
            self.items_tree.yview_moveto(scroll)

    def _item_stream_text(self, entry: TvTunEntry, item) -> str:
        """Starea streamului unui program VOD: rezolvat NU înseamnă că funcționează, deci arătăm verdictul verificării HTTP."""
        if not item.stream_url:
            return "—"
        if f"{entry.key}:{item.prog_id}" in self.driver.checking:
            return "… verific"
        if item.status == ST_OK:
            return f"✓ viu · {humanize_age(item.last_ok)}"
        if item.status == ST_UNKNOWN:
            return "? neverificat"
        label = {ST_DEAD: "✗ mort", ST_BLOCKED: "✗ blocat", ST_DECOY: "✗ momeală", ST_ERROR: "⚠ eroare rețea"}
        text = label.get(item.status, f"✗ {item.status}")
        return f"{text} ({shorten(item.detail, 26)})" if item.detail else text

    # --------------------------------------------------------
    # adăugare / ștergere
    # --------------------------------------------------------

    def open_add_dialog(self) -> None:
        _ChannelDialog(self, "Adaugă canale TvTun", with_links=True).show()

    def add_links(self, text: str, recheck_min: int = RECHECK_DEFAULT, resolve_first: int = 0,
                  scan_now: bool = True) -> dict:
        """Adaugă linkurile (unul pe linie). Întoarce {"added": [...], "duplicates": n, "invalid": [...]}."""
        added: list[TvTunEntry] = []
        duplicates = 0
        invalid: list[str] = []
        for line in text.splitlines():
            link = line.strip()
            if not link:
                continue
            if not is_http_url(link):
                invalid.append(link)
                continue
            entry = self.app.tvtun.add(link, recheck_min=recheck_min, resolve_first=resolve_first)
            if entry is None:
                duplicates += 1
            else:
                added.append(entry)
                if "tvtun" not in link.lower():
                    self.app.log_line(Kind.WARNING, f"{link}: nu pare un link tvtun.com; îl păstrez oricum.")

        if added:
            self.app.save_tvtun()
            self.refresh_tree()
            if scan_now:
                self.driver.scan_now([e.key for e in added])
        self.app.log_line(
            Kind.INFO,
            f"TvTun: {len(added)} canale adăugate"
            + (f", {duplicates} deja existente" if duplicates else "")
            + (f", {len(invalid)} linkuri invalide ignorate" if invalid else "") + ".",
        )
        return {"added": added, "duplicates": duplicates, "invalid": invalid}

    def remove_selected(self) -> None:
        entries = self._selected()
        if not entries:
            messagebox.showinfo("Șterge", "Selectează unul sau mai multe canale.")
            return
        names = ", ".join(e.display_name for e in entries[:4]) + ("…" if len(entries) > 4 else "")
        if not messagebox.askyesno("Șterge", f"Ștergi {len(entries)} canale ({names})?"):
            return
        for entry in entries:
            self.driver.forget(entry.key)
            self.app.tvtun.remove(entry.key)
        self.app.save_tvtun()
        self.refresh_tree()

    # --------------------------------------------------------
    # scanare
    # --------------------------------------------------------

    def scan_selected(self) -> None:
        entries = self._selected()
        if not entries:
            messagebox.showinfo("Scanare", "Selectează unul sau mai multe canale (sau folosește «Scanează toate»).")
            return
        self._queue(entries)

    def scan_all(self) -> None:
        self._queue([e for e in self.app.tvtun.entries if e.enabled])

    def _queue(self, entries: list[TvTunEntry]) -> None:
        added = self.driver.scan_now([e.key for e in entries])
        self.app.log_line(
            Kind.INFO,
            f"Scanări TvTun în coadă: {added} (câte un tab odată, cu pauză aleatorie între ele)."
            if added else "Nimic nou de scanat (sunt deja în coadă sau în lucru).",
        )

    def stop_scans(self) -> None:
        count = len(self.driver.slots) + len(self.driver.manual_queue)
        self.driver.cancel_all()
        self.refresh_tree()
        self.app.log_line(Kind.INFO, f"Scanări TvTun oprite ({count}).")

    def resolve_selected(self) -> None:
        entries = self._selected()
        ids = tuple(self.items_tree.selection())
        if len(entries) != 1 or not ids:
            messagebox.showinfo("Rezolvă", "Selectează un singur canal și, în lista de jos, programele dorite.")
            return
        if self.driver.scan_now([entries[0].key], resolve_ids=ids):
            self.app.log_line(Kind.INFO, f"{entries[0].display_name}: rezolv {len(ids)} programe (scanare în coadă).")
        else:
            self.app.log_line(Kind.WARNING, "Canalul e deja în coadă sau în scanare.")

    # --------------------------------------------------------
    # opțiuni
    # --------------------------------------------------------

    def toggle_monitor(self) -> None:
        self.driver.set_enabled(bool(self.monitor_var.get()))

    def _save_options(self, _event=None) -> None:
        settings = self.app.settings
        try:
            value = int(float(str(self.interval_var.get()).replace(",", ".").strip()))
        except (ValueError, tk.TclError):
            value = settings.tvtun_interval_min
        value = max(1, min(7 * 24 * 60, value))
        self.interval_var.set(str(value))
        if value != settings.tvtun_interval_min:
            settings.tvtun_interval_min = value
            self.app.save_settings()
            self.refresh_all_rows()

    def edit_options(self) -> None:
        entries = self._selected()
        if not entries:
            messagebox.showinfo("Opțiuni", "Selectează unul sau mai multe canale.")
            return
        _ChannelDialog(self, "Opțiuni canal", with_links=False, entries=entries).show()

    def apply_options(self, entries: list[TvTunEntry], recheck_min: int, resolve_first: int) -> None:
        for entry in entries:
            entry.recheck_min = recheck_min
            entry.resolve_first = max(0, min(MAX_RESOLVE_FIRST, resolve_first))
            self.driver.monitor.reschedule(entry, entry)   # reprogramare de la zero
        self.driver.dirty = True
        self.app.save_tvtun()
        self.refresh_tree()
        label = {RECHECK_DEFAULT: "implicit", RECHECK_OFF: "oprit"}.get(recheck_min, f"{recheck_min} min")
        self.app.log_line(Kind.INFO, f"Opțiuni TvTun aplicate ({len(entries)} canale): interval {label}, "
                                     f"rezolvare automată primele {resolve_first}.")

    def toggle_enabled(self) -> None:
        entries = self._selected()
        if not entries:
            return
        new_state = not any(e.enabled for e in entries)
        for entry in entries:
            entry.enabled = new_state
        self.app.save_tvtun()
        self.refresh_tree()

    # --------------------------------------------------------
    # copiere / export
    # --------------------------------------------------------

    def _selected_items(self):
        entries = self._selected()
        if len(entries) != 1:
            return None, []
        wanted = set(self.items_tree.selection())
        return entries[0], [i for i in entries[0].items if i.prog_id in wanted and i.stream_url]

    def copy_vlc(self) -> None:
        entry, items = self._selected_items()
        if entry is None or not items:
            self.app.log_line(Kind.WARNING, "Selectează programe cu stream rezolvat (✓) în lista de jos.")
            return
        item = items[0]
        command = (f'vlc --http-referrer="{item.referer}" "{item.stream_url}"'
                   if item.referer else f'vlc "{item.stream_url}"')
        self.app.to_clipboard(command)
        self.app.log_line(Kind.INFO, f"Comandă VLC copiată: {shorten(command, 110)}")

    def _tell(self, text: str) -> None:
        """Mesaj vizibil (nu doar în log, unde nu-l vede nimeni) când o acțiune nu are ce face."""
        self.app.log_line(Kind.WARNING, text)
        messagebox.showinfo("TvTun", text, parent=self.app.root)

    def copy_live(self) -> None:
        """Copiază URL-ul .m3u8: al canalului LIVE sau al programelor VOD selectate (cu stream rezolvat)."""
        entries = self._selected()
        if len(entries) != 1:
            self._tell("Selectează un singur canal.")
            return
        entry = entries[0]

        if entry.mode == MODE_VOD:
            _entry, items = self._selected_items()
            if not items:
                self._tell("Canalul e VOD: selectează în lista de jos unul sau mai multe programe cu stream "
                           "rezolvat. Dacă nu au, apasă întâi «Rezolvă streamurile selectate».")
                return
            self.app.to_clipboard("\n".join(i.stream_url for i in items))
            self.app.log_line(Kind.INFO, f"URL copiat pentru {len(items)} program(e) VOD.")
            return

        if not entry.live_url:
            reason = f" Ultima eroare: {entry.last_error}." if entry.last_error else ""
            self._tell(f"Streamul LIVE nu a fost detectat încă; nu am ce copia.{reason} "
                       "Rulează «Scanează selecția».")
            return
        self.app.to_clipboard(entry.live_url)
        self.app.log_line(Kind.INFO, "URL-ul LIVE a fost copiat.")

    def check_selected(self) -> None:
        """Verifică HTTP streamurile VOD selectate, fără să le rezolve din nou."""
        entry, items = self._selected_items()
        if entry is None or not items:
            self._tell("Selectează în lista de jos programe cu stream rezolvat, apoi apasă din nou.")
            return
        started = self.driver.check_items(entry, items)
        self.app.log_line(Kind.INFO, f"{entry.display_name}: verific {started} stream(uri) VOD…" if started
                          else f"{entry.display_name}: streamurile selectate sunt deja în verificare.")
        self.refresh_row(entry.key)

    def export_vod(self) -> None:
        entry, items = self._selected_items()
        if entry is None or not items:
            messagebox.showinfo("Export", "Selectează programe cu stream rezolvat (✓) în lista de jos.")
            return
        content = build_m3u_entries([
            (f"{i.time_str} {i.title}".strip(), entry.display_name, i.stream_url, i.referer) for i in items
        ])
        path = filedialog.asksaveasfilename(
            title="Salvează playlist VOD",
            initialdir=self.app.settings.last_dir or None,
            initialfile=f"vod_{slugify_filename(entry.display_name)}.m3u",
            defaultextension=".m3u",
            filetypes=[("Playlist M3U", "*.m3u"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            write_text(Path(path), content)
        except OSError as exc:
            messagebox.showerror("Export", f"Nu pot scrie fișierul: {exc}")
            return
        self.app.remember_dir(path)
        self.app.log_line(Kind.INFO, f"Exportat {len(items)} VOD în {path}.")


class _ChannelDialog:
    """Dialog comun: adăugare (cu linkuri) sau opțiuni pentru canale existente."""

    def __init__(self, tab: TvTunTab, title: str, with_links: bool,
                 entries: list[TvTunEntry] | None = None) -> None:
        self.tab = tab
        self.with_links = with_links
        self.entries = entries or []

        self.win = tk.Toplevel(tab.app.root)
        self.win.title(title)
        self.win.transient(tab.app.root)
        self.win.minsize(560, 0)
        style_toplevel(self.win, tab.app.palette)

        body = ttk.Frame(self.win, padding=16)
        body.pack(fill=tk.BOTH, expand=True)

        self.links: tk.Text | None = None
        if with_links:
            ttk.Label(body, text="Linkuri TvTun (unul pe linie):", style="Heading.TLabel").pack(anchor=tk.W)
            self.links = tk.Text(body, height=6, width=70, wrap=tk.NONE)
            style_text(self.links, tab.app.palette)
            self.links.pack(fill=tk.X, pady=(6, 12))
            self.links.focus_set()

        first = self.entries[0] if self.entries else None
        initial = "" if first is None or first.recheck_min == RECHECK_DEFAULT else (
            "0" if first.recheck_min == RECHECK_OFF else str(first.recheck_min))

        form = ttk.Frame(body)
        form.pack(fill=tk.X)
        ttk.Label(
            form,
            text=f"Interval de scanare (minute; gol = implicit {tab.app.settings.tvtun_interval_min}, "
                 "0 sau «off» = oprit):",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky=tk.W)
        self.interval_var = tk.StringVar(value=initial)
        ttk.Entry(form, textvariable=self.interval_var, width=8).grid(row=0, column=1, padx=8)
        ttk.Label(form, text="La fiecare scanare, rezolvă și streamul primelor N programe VOD (0 = doar lista):",
                  style="Muted.TLabel").grid(row=1, column=0, sticky=tk.W, pady=(10, 0))
        self.resolve_var = tk.StringVar(value=str(first.resolve_first if first else 0))
        ttk.Spinbox(form, from_=0, to=MAX_RESOLVE_FIRST, width=5, textvariable=self.resolve_var).grid(
            row=1, column=1, padx=8, pady=(10, 0))

        self.scan_now_var = tk.BooleanVar(value=True)
        if with_links:
            ttk.Checkbutton(body, text="Scanează imediat canalele adăugate", variable=self.scan_now_var,
                            **bs("round-toggle")).pack(anchor=tk.W, pady=(14, 0))

        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(18, 0))
        ttk.Button(buttons, text="Adaugă" if with_links else "Aplică", command=self.submit,
                   **bs("success")).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Anulează", command=self.win.destroy,
                   **bs("danger-outline")).pack(side=tk.RIGHT)
        self.win.bind("<Escape>", lambda _e: self.win.destroy())

    def show(self) -> None:
        self.win.grab_set()
        self.tab.app.root.wait_window(self.win)

    def parse(self) -> tuple[int, int] | None:
        """(recheck_min, resolve_first) sau None dacă ceva e invalid (a afișat deja eroarea)."""
        try:
            recheck = parse_interval_text(self.interval_var.get())
        except ValueError:
            messagebox.showerror("Interval", "Introdu un număr de minute (minim 1), «off» sau lasă gol.",
                                 parent=self.win)
            return None
        try:
            resolve = int(float(self.resolve_var.get().replace(",", ".")))
        except ValueError:
            messagebox.showerror("Rezolvare", "Numărul de programe trebuie să fie un întreg.", parent=self.win)
            return None
        return recheck, max(0, min(MAX_RESOLVE_FIRST, resolve))

    def submit(self) -> None:
        parsed = self.parse()
        if parsed is None:
            return
        recheck, resolve = parsed

        if self.with_links:
            text = self.links.get("1.0", tk.END) if self.links is not None else ""
            if not text.strip():
                messagebox.showinfo("Adaugă", "Lipește cel puțin un link.", parent=self.win)
                return
            report = self.tab.add_links(text, recheck, resolve, bool(self.scan_now_var.get()))
            if report["invalid"]:
                messagebox.showwarning(
                    "Linkuri invalide",
                    "Aceste linkuri nu au fost adăugate (trebuie să înceapă cu http:// sau https://):\n\n"
                    + "\n".join(report["invalid"][:8]),
                    parent=self.win,
                )
        else:
            self.tab.apply_options(self.entries, recheck, resolve)
        self.win.destroy()
