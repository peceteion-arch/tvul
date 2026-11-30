"""Aspectul aplicației: teme (ttkbootstrap, opțional), paletă de culori, widgeturi Tk clasice.

Aplicația merge și fără ttkbootstrap (cade pe tkinter.ttk simplu, cu aspect standard).
Restul modulelor UI importă `ttk` de aici, nu din tkinter, ca să primească widgeturile
tematizate, și folosesc `bs("success")` pentru stiluri de buton (gol fără ttkbootstrap).
"""

from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk as _ttk

try:  # ttkbootstrap e opțional
    import ttkbootstrap as _tb

    HAVE_TTKBOOTSTRAP = True
except Exception:  # noqa: BLE001 - lipsă sau incompatibilă: continuăm fără
    _tb = None
    HAVE_TTKBOOTSTRAP = False

class _TtkNamespace:
    """`ttk.Widget`: din ttkbootstrap dacă îl are (acceptă `bootstyle`), altfel din tkinter.ttk.

    ttkbootstrap nu reexportă toate numele (ex. `PanedWindow` e acolo `Panedwindow`);
    widgeturile luate din tkinter.ttk sunt tematizate la fel, doar fără `bootstyle`.
    """

    def __getattr__(self, name: str):
        if HAVE_TTKBOOTSTRAP:
            found = getattr(_tb, name, None)
            if found is not None:
                return found
        return getattr(_ttk, name)


ttk = _TtkNamespace()

# Teme în ordinea preferinței. Numele diferă între versiunile ttkbootstrap, deci
# se păstrează doar cele pe care instalarea curentă chiar le are.
DARK_PREFERENCE = (
    "tokyo-night-dark", "catppuccin-dark", "nord-dark", "dracula-dark",
    "darkly", "superhero", "cyborg",
)
LIGHT_PREFERENCE = (
    "bootstrap-light", "catppuccin-light", "nord-light", "one-light",
    "flatly", "cosmo", "litera",
)
FALLBACK_THEME = "darkly"
UI_FONT = ("Segoe UI", 10)
UI_FONT_BOLD = ("Segoe UI", 10, "bold")


def bs(name: str) -> dict:
    """Argumente de constructor pentru un stil ttkbootstrap (gol dacă nu e instalat)."""
    return {"bootstyle": name} if HAVE_TTKBOOTSTRAP else {}


# ------------------------------------------------------------
# Culori
# ------------------------------------------------------------

def _rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    if len(color) == 3:
        color = "".join(ch * 2 for ch in color)
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(max(0, min(255, round(v))) for v in rgb))


def mix(a: str, b: str, t: float) -> str:
    """Amestec liniar: t=0 -> a, t=1 -> b."""
    ra, rb = _rgb(a), _rgb(b)
    return _hex(tuple(x + (y - x) * t for x, y in zip(ra, rb)))


def luminance(color: str) -> float:
    def channel(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def ensure_contrast(color: str, bg: str, fg: str, minimum: float = 3.6) -> str:
    """Trage `color` spre `fg` până e lizibil pe `bg` (verde închis pe fundal închis etc.)."""
    result = color
    for step in range(1, 11):
        if contrast_ratio(result, bg) >= minimum:
            break
        result = mix(color, fg, step / 10)
    return result


@dataclass(frozen=True)
class Palette:
    bg: str
    fg: str
    muted: str
    input_bg: str
    input_fg: str
    select_bg: str
    select_fg: str
    border: str
    primary: str      # umpluturi (selecție, accente)
    link: str         # text accentuat
    ok: str
    bad: str
    warn: str
    stripe: str       # fundal rânduri alternante
    console_bg: str   # fundalul logului
    is_dark: bool


def _fallback_palette() -> Palette:
    return Palette(
        bg="#f0f0f0", fg="#1f2328", muted="#6e7781", input_bg="#ffffff", input_fg="#1f2328",
        select_bg="#0a64c8", select_fg="#ffffff", border="#c8c8c8", primary="#0a64c8",
        link="#0a64c8", ok="#1a7f37", bad="#cf222e", warn="#9a6700", stripe="#f6f6f6",
        console_bg="#101820", is_dark=False,
    )


def current_palette() -> Palette:
    if not HAVE_TTKBOOTSTRAP:
        return _fallback_palette()

    colors = _tb.Style().colors
    bg, fg = str(colors.bg), str(colors.fg)
    dark = luminance(bg) < 0.4
    input_bg = str(colors.inputbg)

    return Palette(
        bg=bg,
        fg=fg,
        muted=mix(fg, bg, 0.45),
        input_bg=input_bg,
        input_fg=str(colors.inputfg),
        select_bg=str(colors.primary),
        select_fg=str(colors.selectfg) if contrast_ratio(str(colors.primary), str(colors.selectfg)) >= 3 else "#ffffff",
        border=str(colors.border),
        primary=str(colors.primary),
        link=ensure_contrast(str(colors.info), bg, fg),
        ok=ensure_contrast(str(colors.success), bg, fg),
        bad=ensure_contrast(str(colors.danger), bg, fg),
        warn=ensure_contrast(str(colors.warning), bg, fg),
        stripe=mix(input_bg, fg, 0.05),
        console_bg=mix(bg, "#000000", 0.45) if dark else "#161b22",
        is_dark=dark,
    )


# ------------------------------------------------------------
# Teme
# ------------------------------------------------------------

def available_themes() -> list[str]:
    """Temele preferate pe care le are instalarea curentă (întâi cele închise, apoi cele deschise)."""
    if not HAVE_TTKBOOTSTRAP:
        return []
    names = set(_tb.Style().theme_names())
    return [n for n in DARK_PREFERENCE + LIGHT_PREFERENCE if n in names]


def create_root(theme: str = "") -> tk.Tk:
    """Fereastra principală, tematizată dacă se poate; altfel Tk simplu."""
    if HAVE_TTKBOOTSTRAP:
        for name in (theme or DARK_PREFERENCE[0], FALLBACK_THEME):
            try:
                return _tb.Window(themename=name)
            except Exception:  # noqa: BLE001 - temă necunoscută în această versiune
                continue
    return tk.Tk()


def apply_theme(name: str) -> bool:
    """Schimbă tema la rulare. Întoarce False dacă nu există/nu se poate."""
    if not HAVE_TTKBOOTSTRAP or name not in available_themes():
        return False
    _tb.Style().theme_use(name)
    return True


def current_theme_name() -> str:
    return _tb.Style().theme_use() if HAVE_TTKBOOTSTRAP else ""


def customize_styles(pal: Palette) -> None:
    """Retușuri comune (se reaplică după fiecare schimbare de temă)."""
    # Obligatoriu ttkbootstrap.Style: stilurile configurate prin tkinter.ttk.Style() sunt ignorate
    # (widgetul revine la "TLabel" etc.) și rowheight/padding-ul nu se aplică.
    style = _tb.Style() if HAVE_TTKBOOTSTRAP else _ttk.Style()
    style.configure("Treeview", rowheight=30, font=UI_FONT, borderwidth=0,
                    background=pal.input_bg, fieldbackground=pal.input_bg, foreground=pal.input_fg)
    style.configure("Title.TLabel", font=("Segoe UI", 17, "bold"))
    style.configure("Muted.TLabel", foreground=pal.muted)
    style.configure("Heading.TLabel", font=("Segoe UI", 11, "bold"))
    style.configure("Treeview.Heading", font=UI_FONT_BOLD, padding=(8, 7))
    style.configure("TNotebook.Tab", padding=(22, 10), font=UI_FONT_BOLD)
    style.configure("TButton", padding=(12, 6), font=UI_FONT)
    style.map("Treeview", background=[("selected", pal.select_bg)],
              foreground=[("selected", pal.select_fg)])


# ------------------------------------------------------------
# Widgeturi Tk clasice (nu sunt tematizate de ttk)
# ------------------------------------------------------------

def style_toplevel(widget: tk.Misc, pal: Palette) -> None:
    widget.configure(background=pal.bg)


def style_listbox(widget: tk.Listbox, pal: Palette) -> None:
    widget.configure(
        background=pal.input_bg, foreground=pal.input_fg,
        selectbackground=pal.select_bg, selectforeground=pal.select_fg,
        highlightthickness=1, highlightbackground=pal.border, highlightcolor=pal.primary,
        relief="flat", borderwidth=0, activestyle="none", font=UI_FONT,
    )


def style_text(widget: tk.Text, pal: Palette) -> None:
    widget.configure(
        background=pal.input_bg, foreground=pal.input_fg, insertbackground=pal.input_fg,
        selectbackground=pal.select_bg, selectforeground=pal.select_fg,
        highlightthickness=1, highlightbackground=pal.border, highlightcolor=pal.border,
        relief="flat", borderwidth=0, padx=8, pady=6,
    )


def style_menu(menu: tk.Menu, pal: Palette) -> None:
    menu.configure(
        background=pal.input_bg, foreground=pal.input_fg,
        activebackground=pal.select_bg, activeforeground=pal.select_fg,
        borderwidth=0, relief="flat",
    )
