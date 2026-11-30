"""Punct de intrare: `python -m tvtester`."""

from __future__ import annotations

from .settings import Settings
from .ui.app import App
from .ui.theme import create_root


def main() -> None:
    # Evită interfața "blurată" pe ecrane cu scalare DPI (Windows).
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass

    root = create_root(Settings.load().theme)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
