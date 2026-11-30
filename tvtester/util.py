"""Funcții utilitare fără dependențe de UI sau de browser."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .config import ALLOWED_SCHEMES, CHROME_CANDIDATES


def is_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ALLOWED_SCHEMES and bool(parsed.hostname)


def shorten(text: str, limit: int = 110) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else repr(exc)


def find_chrome() -> str | None:
    for candidate in CHROME_CANDIDATES:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def slugify_filename(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_")
    return cleaned or "canal"


# ------------------------------------------------------------
# Normalizare nume (potrivire canal <-> EPG <-> pagina sursă)
# ------------------------------------------------------------

_COUNTRY_SUFFIX_RE = re.compile(r"\.[a-z]{2}$")


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def norm_key(text: str) -> str:
    """Formă comparabilă: fără diacritice, litere mici, doar [a-z0-9]."""
    return re.sub(r"[^a-z0-9]+", "", _strip_accents(text).lower())


def norm_name_variants(text: str) -> set[str]:
    """Variante de normalizare pentru potrivire de nume de canale.

    * `Digi 24.ro` și `Digi24` ajung la aceeași formă (sufixul de țară dispare);
    * site-ul scrie uneori `HB0` / `EUR0SP0RT` (zero în loc de O): generăm și
      varianta corectată (și 1 -> i în `F1lm`), fără a atinge numere reale
      (`TV 1000`, `A1`).
    """
    base = _strip_accents(text).lower().strip()
    base = _COUNTRY_SUFFIX_RE.sub("", base)
    plain = re.sub(r"[^a-z0-9]+", "", base)
    fixed = re.sub(r"(?<=[a-z])0(?=[a-z]|\b)|\b0(?=[a-z])", "o", base)
    fixed = re.sub(r"(?<=[a-z])1(?=[a-z])", "i", fixed)
    fixed = re.sub(r"[^a-z0-9]+", "", fixed)
    return {v for v in (plain, fixed) if v}


# ------------------------------------------------------------
# Timp
# ------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def age_hours(value: str) -> float | None:
    parsed = parse_iso(value)
    if parsed is None:
        return None
    return (datetime.now(timezone.utc) - parsed).total_seconds() / 3600.0


def humanize_age(value: str) -> str:
    hours = age_hours(value)
    if hours is None:
        return "—"
    if hours < 1 / 60:
        return "acum"
    if hours < 1:
        return f"{int(hours * 60)} min"
    if hours < 48:
        return f"{hours:.0f} h"
    return f"{hours / 24:.0f} zile"
