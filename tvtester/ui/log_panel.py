"""Panoul de log comun tuturor taburilor."""

from __future__ import annotations

import time
import tkinter as tk
from typing import Any

from ..config import MAX_LOG_LINES
from ..models import Kind
from .theme import Palette, bs, ttk

LOG_STYLES = {
    Kind.STATUS: {"foreground": "#e6edf3"},
    Kind.INFO: {"foreground": "#e6edf3"},
    Kind.WARNING: {"foreground": "#e3b341"},
    Kind.ERROR: {"foreground": "#ff7b72"},
    Kind.PLAYER: {"foreground": "#7ee787"},
    Kind.CONSOLE: {"foreground": "#8b949e"},
    Kind.NETWORK: {"foreground": "#8b949e"},
    Kind.FRAME: {"foreground": "#79c0ff"},
    Kind.STREAM: {"foreground": "#56d4dd", "font": ("Consolas", 9, "bold")},
    "VERDICT_OK": {"foreground": "#3fb950", "font": ("Consolas", 10, "bold")},
    "VERDICT_FAIL": {"foreground": "#f85149", "font": ("Consolas", 10, "bold")},
}


class LogPanel(ttk.LabelFrame):
    def __init__(self, parent: tk.Misc, pal: Palette) -> None:
        super().__init__(parent, text="  Log  ", padding=8)

        header = ttk.Frame(self)
        header.pack(fill=tk.X)
        ttk.Button(header, text="Curăță log", command=self.clear, **bs("secondary-outline")).pack(
            side=tk.RIGHT
        )

        body = ttk.Frame(self)
        body.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        self.text = tk.Text(
            body,
            font=("Consolas", 9),
            wrap=tk.WORD,
            height=8,
            relief=tk.FLAT,
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
        )
        self.text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scroll = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self.text.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.text.configure(yscrollcommand=scroll.set)

        for tag, style in LOG_STYLES.items():
            self.text.tag_configure(tag, **style)

        # Log doar-citire, dar selectabil/copiabil.
        self.text.bind("<Key>", self._block_edit)
        self.restyle(pal)

    def restyle(self, pal: Palette) -> None:
        """Consolă mereu închisă (ca un terminal), indiferent de temă."""
        self.text.configure(
            background=pal.console_bg,
            foreground="#e6edf3",
            insertbackground="#e6edf3",
            selectbackground=pal.primary,
        )

    @staticmethod
    def _block_edit(event):
        if event.state & 0x4 and event.keysym.lower() in ("c", "a"):
            return None
        if event.keysym in ("Left", "Right", "Up", "Down", "Prior", "Next", "Home", "End"):
            return None
        return "break"

    def line(self, tag: str, message: Any, label: str | None = None) -> None:
        stamp = time.strftime("%H:%M:%S")
        at_bottom = self.text.yview()[1] >= 0.999

        self.text.insert(tk.END, f"{stamp} [{label or tag}] {message}\n", tag)

        lines = int(self.text.index("end-1c").split(".")[0])
        if lines > MAX_LOG_LINES:
            self.text.delete("1.0", f"{lines - MAX_LOG_LINES}.0")

        if at_bottom:
            self.text.see(tk.END)

    def clear(self) -> None:
        self.text.delete("1.0", tk.END)
