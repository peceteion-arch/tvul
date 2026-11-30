"""Contractul unui tab. Un tab nou = o clasă care îl implementează + o linie în `tabs/__init__.py`."""

from __future__ import annotations

from ..theme import ttk
from typing import TYPE_CHECKING

from ...models import Event

if TYPE_CHECKING:
    from ..app import App


class BaseTab:
    title = "Tab"
    padding = 0

    def __init__(self, app: "App") -> None:
        self.app = app

    def build(self, parent: ttk.Frame) -> None:
        raise NotImplementedError

    # Toate hook-urile sunt opționale.

    def handle_event(self, event: Event) -> bool:
        """Întoarce True dacă evenimentul a fost consumat complet (nu mai ajunge în log)."""
        return False

    def on_browser_state(self, state: str) -> None:
        """state: 'starting' | 'ready' | 'stopped'."""

    def on_epg_changed(self) -> None:
        """EPG-ul s-a (re)încărcat."""

    def on_catalog_changed(self) -> None:
        """Catalogul a fost modificat de alt tab."""

    def on_stream_changed(self, key: str) -> None:
        """Streamul canalului `key` s-a schimbat sau a fost verificat."""

    def on_close(self) -> None:
        """Aplicația se închide: salvează ce a rămas necomis (câmpuri tastate fără Enter)."""

    def on_theme_changed(self) -> None:
        """Tema s-a schimbat: recolorează widgeturile Tk clasice (Listbox, Text, Menu)."""
