"""Fereastra surselor fallback: adăugare, editare, ordine, testare și stare pe sursă."""

from __future__ import annotations

import copy
import itertools
import tkinter as tk
from tkinter import messagebox, simpledialog

from ..catalog.entries import ST_OK, FallbackSource
from ..engine.candidates import mask_url
from ..models import Kind
from ..util import is_http_url
from .theme import ttk

_RUN_IDS = itertools.count(1)


def next_run_id() -> int:
    """ID unic de testare, comun ferestrei și reîmprospătării automate."""
    return next(_RUN_IDS)


class FallbackDialog:
    def __init__(self, tab, key: str, name: str) -> None:
        self.tab, self.app, self.key, self.name = tab, tab.app, key, name
        self.run_id = 0
        self.future = None
        self.results: dict[int, dict] = {}

        self.win = tk.Toplevel(self.app.root)
        self.win.title(f"Surse fallback — {name}")
        self.win.geometry("900x380")
        self.win.transient(self.app.root)
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        self.tree = ttk.Treeview(self.win, columns=("nr", "url", "status", "info"),
                                 show="headings", selectmode="browse")
        for column, title, width in (("nr", "#", 40), ("url", "Pagină web", 380),
                                     ("status", "Stare", 160), ("info", "Rezultat", 300)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column in ("url", "info"))
        self.tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=(10, 6))
        self.tree.bind("<Double-Button-1>", lambda _e: self.edit())

        row = ttk.Frame(self.win)
        row.pack(fill=tk.X, padx=10, pady=(0, 10))
        self.edit_buttons = []
        for text, command in (("Adaugă…", self.add), ("Editează…", self.edit),
                              ("Șterge", self.remove), ("▲", lambda: self.move(-1)),
                              ("▼", lambda: self.move(1)), ("Testează", self.test)):
            button = ttk.Button(row, text=text, command=command)
            button.pack(side=tk.LEFT, padx=(0, 4))
            self.edit_buttons.append(button)
        ttk.Button(row, text="Oprește", command=self.stop).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(row, text="Închide", command=self.close).pack(side=tk.RIGHT)
        ttk.Button(row, text="Folosește ca stream principal",
                   command=self.use_stream).pack(side=tk.RIGHT, padx=(0, 4))
        self.refresh()

    # ---------- date ----------

    def sources(self) -> list[str]:
        record = self.app.streams.get(self.key)
        return record.fallback_urls if record else []

    def _records(self) -> list[FallbackSource]:
        """Copie de lucru a surselor, cu ID și workflow."""
        record = self.app.streams.get(self.key)
        return copy.deepcopy(record.fallback_sources) if record else []

    def _save(self, items: list[FallbackSource], select: int | None = None) -> None:
        record = self.app.streams.get(self.key)
        if record is None:
            return
        record.fallback_sources = items
        self.results.clear()  # rezultatele vechi nu mai corespund listei
        self.app.save_streams()
        self.tab._update_row(self.key)
        self.refresh(select)

    def refresh(self, select: int | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, url in enumerate(self.sources()):
            data = self.results.get(index, {})
            info = data.get("url") or data.get("detail", "")
            self.tree.insert("", tk.END, iid=str(index),
                             values=(index + 1, url, data.get("status", ""), info))
        if select is not None and self.tree.exists(str(select)):
            self.tree.selection_set(str(select))

    def _index(self) -> int | None:
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def _busy(self) -> bool:
        return self.future is not None and not self.future.done()

    def _ask(self, initial: str = "", skip: int | None = None) -> str:
        url = simpledialog.askstring("Sursă fallback", "Adresa paginii web (http/https):",
                                     initialvalue=initial, parent=self.win)
        url = (url or "").strip()
        if not url:
            return ""
        if not is_http_url(url):
            messagebox.showerror("Fallback", "URL-ul trebuie să înceapă cu http:// sau https://",
                                 parent=self.win)
            return ""
        if any(u == url for i, u in enumerate(self.sources()) if i != skip):
            messagebox.showinfo("Fallback", "Acest URL e deja adăugat.", parent=self.win)
            return ""
        return url

    # ---------- acțiuni ----------

    def add(self) -> None:
        if self._busy():
            return
        url = self._ask()
        if url:
            items = self._records() + [FallbackSource(url=url)]
            self._save(items, len(items) - 1)

    def edit(self) -> None:
        index = self._index()
        if index is None or self._busy():
            return
        items = self._records()
        url = self._ask(items[index].url, skip=index)
        if url:
            items[index].url = url  # ID-ul și workflow-ul rămân
            self._save(items, index)

    def remove(self) -> None:
        index = self._index()
        if index is None or self._busy():
            return
        items = self._records()
        del items[index]
        self._save(items)

    def move(self, step: int) -> None:
        index = self._index()
        items = self._records()
        if index is None or self._busy() or not 0 <= index + step < len(items):
            return
        items[index], items[index + step] = items[index + step], items[index]
        self._save(items, index + step)

    def test(self) -> None:
        urls = self.sources()
        if not urls or self._busy():
            return
        self.results.clear()
        self.refresh()
        self.run_id = next_run_id()
        self.future = self.app.safe(self.app.browser.test_fallbacks, self.key, urls, self.run_id)

    def stop(self) -> None:
        if not self._busy():
            return
        self.future.cancel()
        self.run_id = 0  # evenimentele întârziate se ignoră
        for data in self.results.values():
            if data["status"] not in ("GOOD", "FAILED"):
                data.update(status="FAILED", detail="oprit de utilizator")
        self.refresh()

    def on_event(self, data: dict) -> None:
        if data["key"] != self.key or data["run_id"] != self.run_id:
            return
        self.results[data["index"]] = data
        self.refresh(self._index())

    def use_stream(self) -> None:
        data = self.results.get(self._index(), {})
        if data.get("status") != "GOOD":
            data = next((d for d in self.results.values() if d["status"] == "GOOD"), None)
        if not data:
            messagebox.showinfo("Fallback", "Nu există încă un stream validat.", parent=self.win)
            return
        self.app.streams.set_found(self.key, data["url"], data["referer"])
        self.app.streams.apply_check(self.key, ST_OK, "decodat cu FFmpeg")
        self.app.save_streams()
        self.tab._update_row(self.key)
        self.app.notify_stream_changed(self.key, self.tab)
        self.app.log_line(Kind.INFO, f"{self.name}: stream principal nou: {mask_url(data['url'])}")

    def close(self) -> None:
        self.stop()
        self.tab.fallback_dialog = None
        self.win.destroy()
