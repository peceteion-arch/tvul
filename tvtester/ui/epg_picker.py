"""Dialog: alege canalul din EPG pentru o intrare din catalog."""

from __future__ import annotations

import tkinter as tk
from typing import TYPE_CHECKING

from ..catalog.entries import EPG_AUTO, EPG_MANUAL, EPG_NONE, CatalogEntry
from ..catalog.epg import EpgChannel, EpgGuide
from .theme import bs, style_listbox, style_text, style_toplevel, ttk

if TYPE_CHECKING:
    from .app import App


class EpgPicker:
    """Modal. După `show()`, `result` e (mod, tvg_id) sau None dacă s-a anulat."""

    def __init__(self, app: "App", entry: CatalogEntry, guide: EpgGuide) -> None:
        self.app = app
        self.entry = entry
        self.guide = guide
        self.result: tuple[str, str] | None = None
        self._shown: list[EpgChannel] = []

        self.win = tk.Toplevel(app.root)
        self.win.title(f"Alege EPG pentru: {entry.display_name}")
        self.win.geometry("760x520")
        self.win.minsize(600, 380)
        self.win.transient(app.root)
        style_toplevel(self.win, app.palette)

        top = ttk.Frame(self.win, padding=10)
        top.pack(fill=tk.X)
        ttk.Label(top, text="Caută în EPG:").pack(side=tk.LEFT)

        self.query_var = tk.StringVar(value=entry.label or entry.source_label)
        search = ttk.Entry(top, textvariable=self.query_var)
        search.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        search.bind("<Return>", lambda _e: self._choose())
        search.bind("<Down>", lambda _e: self.listbox.focus_set())

        body = ttk.PanedWindow(self.win, orient=tk.HORIZONTAL)
        body.pack(fill=tk.BOTH, expand=True, padx=10)

        left = ttk.Frame(body)
        body.add(left, weight=1)
        self.listbox = tk.Listbox(left, exportselection=False, width=34)
        style_listbox(self.listbox, app.palette)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.listbox.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._show_preview())
        self.listbox.bind("<Double-Button-1>", lambda _e: self._choose())
        self.listbox.bind("<Return>", lambda _e: self._choose())

        right = ttk.LabelFrame(body, text="Verificare: ce rulează", padding=8)
        body.add(right, weight=1)
        self.preview = tk.Text(right, wrap=tk.WORD, height=10, state=tk.DISABLED,
                               font=("Segoe UI", 10))
        style_text(self.preview, app.palette)
        self.preview.pack(fill=tk.BOTH, expand=True)

        self.note_var = tk.StringVar()
        ttk.Label(self.win, textvariable=self.note_var, padding=(10, 4)).pack(fill=tk.X)

        buttons = ttk.Frame(self.win, padding=10)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="Alege", command=self._choose, **bs("success")).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Fără EPG", command=self._none,
                   **bs("secondary-outline")).pack(side=tk.LEFT, padx=6)
        ttk.Button(buttons, text="Automat", command=self._auto,
                   **bs("secondary-outline")).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Anulează", command=self.win.destroy,
                   **bs("danger-outline")).pack(side=tk.RIGHT)

        self.query_var.trace_add("write", lambda *_: self._refresh_list())
        self.win.bind("<Escape>", lambda _e: self.win.destroy())
        self._refresh_list(preselect=entry.tvg_id)
        search.focus_set()
        search.select_range(0, tk.END)

    def show(self) -> tuple[str, str] | None:
        self.win.grab_set()
        self.app.root.wait_window(self.win)
        return self.result

    # ---------- listă ----------

    def _refresh_list(self, preselect: str = "") -> None:
        query = self.query_var.get().strip()
        found = self.guide.suggest(query, 80)
        note = f"{len(found)} potriviri pentru «{query}»." if query else "Toate canalele din EPG."

        if query and not found:
            found = self.guide.suggest("", 400)
            note = f"Nicio potrivire pentru «{query}»; arăt toate canalele ({len(self.guide)})."

        self._shown = found
        self.note_var.set(note + f"   ID curent: {self.entry.tvg_id or '—'}")

        self.listbox.delete(0, tk.END)
        for channel in found:
            extra = f"   ({channel.id})" if channel.id != channel.title else ""
            self.listbox.insert(tk.END, f"{channel.title}{extra}")

        target = 0
        for index, channel in enumerate(found):
            if preselect and channel.id == preselect:
                target = index
                break
        if found:
            self.listbox.selection_set(target)
            self.listbox.see(target)
        self._show_preview()

    def _selected(self) -> EpgChannel | None:
        selection = self.listbox.curselection()
        return self._shown[selection[0]] if selection else None

    def _show_preview(self) -> None:
        channel = self._selected()
        lines: list[str] = []
        if channel is not None:
            current, upcoming = self.guide.now_next(channel.id, count=4)
            lines.append(f"{channel.title}\nID: {channel.id}\n")
            lines.append("ACUM:  " + (_fmt(current) if current else "(nimic în program acum)"))
            if upcoming:
                lines.append("\nURMEAZĂ:")
                lines.extend("  " + _fmt(p) for p in upcoming)
            if current is None and not upcoming:
                lines.append("\nAcest canal nu are emisiuni în fișierul EPG curent.")

        self.preview.configure(state=tk.NORMAL)
        self.preview.delete("1.0", tk.END)
        self.preview.insert("1.0", "\n".join(lines))
        self.preview.configure(state=tk.DISABLED)

    # ---------- rezultate ----------

    def _choose(self) -> None:
        channel = self._selected()
        if channel is None:
            return
        self.result = (EPG_MANUAL, channel.id)
        self.win.destroy()

    def _none(self) -> None:
        self.result = (EPG_NONE, "")
        self.win.destroy()

    def _auto(self) -> None:
        match = self.guide.auto_match(
            self.entry.tvg_id, self.entry.label, self.entry.tvg_name, self.entry.source_label
        )
        self.result = (EPG_AUTO, match)
        self.win.destroy()


def _fmt(programme) -> str:
    start = programme.start.astimezone()
    stop = programme.stop.astimezone()
    return f"{start:%d.%m %H:%M}–{stop:%H:%M}  {programme.title}"
