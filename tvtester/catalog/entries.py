"""Modelele catalogului: intrările din șablon și înregistrările de stream."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any
from urllib.parse import urlparse

from ..config import MAIN_URL
from ..util import norm_name_variants

# Cum se alege tvg-id-ul unui canal:
EPG_AUTO = "auto"      # potrivit automat; "Auto-potrivește" îl poate schimba
EPG_MANUAL = "manual"  # ales de utilizator; nu se atinge niciodată automat
EPG_NONE = "none"      # fără EPG, intenționat (nu se scrie tvg-id)
EPG_MODES = (EPG_AUTO, EPG_MANUAL, EPG_NONE)

# Starea unui stream după verificare:
ST_UNKNOWN = "unknown"   # încă neverificat
ST_OK = "ok"             # manifest valid + segment accesibil
ST_DEAD = "dead"         # nu răspunde / nu e playlist / fără segmente
ST_DECOY = "decoy"       # manifest momeală (segmente tiktokcdn etc.)
ST_BLOCKED = "blocked"   # 401/403: răspunde, dar refuză (token, referer, IP)
ST_ERROR = "error"       # eroare de rețea (timeout, DNS, TLS)
STREAM_STATUSES = (ST_UNKNOWN, ST_OK, ST_DEAD, ST_DECOY, ST_BLOCKED, ST_ERROR)
NEEDS_REFRESH = frozenset({ST_DEAD, ST_DECOY, ST_BLOCKED, ST_ERROR})


def _str(value: Any, default: str = "") -> str:
    return value.strip() if isinstance(value, str) else default


def _int(value: Any, default: int = 0) -> int:
    """Întreg tolerant (JSON editat de mână): bool și text nenumeric -> `default`."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


# Interval de verificare per canal: 0 = cel implicit din setări, -1 = oprit, >0 = minute.
RECHECK_DEFAULT = 0
RECHECK_OFF = -1
RECHECK_MAX_MIN = 7 * 24 * 60


def _clamp_recheck(minutes: int) -> int:
    if minutes < 0:
        return RECHECK_OFF
    return min(minutes, RECHECK_MAX_MIN)


@dataclass
class CatalogEntry:
    """Un canal din șablon. Ordinea din listă = ordinea din playlist."""

    key: str                 # identificator stabil (nu se afișează)
    source_label: str        # numele pe site-ul sursă (folosit la potrivire)
    label: str               # numele afișat în playlist
    tvg_name: str = ""
    embed_url: str = ""      # pagina embed pe canale-tv.net (gol = încă necunoscută)
    tvg_id: str = ""         # ID-ul din EPG
    epg_mode: str = EPG_AUTO
    group: str = ""
    referer: str = MAIN_URL
    enabled: bool = True     # include în export
    recheck_min: int = RECHECK_DEFAULT  # minute între verificări (0 = implicit, -1 = oprit)

    @classmethod
    def from_dict(cls, raw: Any) -> "CatalogEntry | None":
        """Tolerant la câmpuri lipsă/greșite; întoarce None dacă nu are nici cheie, nici nume."""
        if not isinstance(raw, dict):
            return None

        label = _str(raw.get("label")) or _str(raw.get("source_label")) or _str(raw.get("tvg_name"))
        key = _str(raw.get("key"))
        if not key and not label:
            return None

        mode = _str(raw.get("epg_mode"), EPG_AUTO)
        entry = cls(
            key=key or label,
            source_label=_str(raw.get("source_label")) or label,
            label=label or key,
            tvg_name=_str(raw.get("tvg_name")),
            embed_url=_str(raw.get("embed_url")),
            tvg_id=_str(raw.get("tvg_id")),
            epg_mode=mode if mode in EPG_MODES else EPG_AUTO,
            group=_str(raw.get("group")),
            referer=_str(raw.get("referer")) or MAIN_URL,
            enabled=raw.get("enabled") is not False,
            recheck_min=_clamp_recheck(_int(raw.get("recheck_min"), RECHECK_DEFAULT)),
        )
        return entry

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def slug(self) -> str:
        """Ultimul segment din URL-ul embed (cheia de potrivire cu pagina)."""
        if not self.embed_url:
            return ""
        return urlparse(self.embed_url).path.rstrip("/").split("/")[-1].lower()

    @property
    def display_name(self) -> str:
        return self.label or self.tvg_name or self.source_label

    def name_keys(self) -> set[str]:
        keys: set[str] = set()
        for text in (self.source_label, self.tvg_name, self.label):
            if text:
                keys |= norm_name_variants(text)
        return keys

    def effective_tvg_id(self) -> str:
        return "" if self.epg_mode == EPG_NONE else self.tvg_id


@dataclass
class StreamRecord:
    """Ultimul stream cunoscut pentru un canal și rezultatul ultimei verificări."""

    url: str
    referer: str = ""
    status: str = ST_UNKNOWN
    detail: str = ""
    found_at: str = ""    # când a fost detectat/importat (ISO UTC)
    last_check: str = ""  # ultima verificare, indiferent de rezultat
    last_ok: str = ""     # ultima dată când verificarea a ieșit "ok"
    # --- planificarea monitorizării automate (vezi catalog/monitor.py) ---
    next_check: str = ""  # când e următoarea verificare programată (ISO UTC)
    refresh_due: str = "" # când e următoarea încercare de reîmprospătare (gol = niciuna în așteptare)
    attempts: int = 0     # reîmprospătări încercate în avaria curentă
    giveups: int = 0      # de câte ori s-a renunțat la rând (crește pauza dintre reîncercări)
    errors: int = 0       # erori de rețea consecutive (nu pornesc reîmprospătare)
    fallback_urls: list[str] = field(default_factory=list)  # surse fallback suplimentare

    _INT_FIELDS = ("attempts", "giveups", "errors")

    @classmethod
    def from_dict(cls, raw: Any) -> "StreamRecord | None":
        if not isinstance(raw, dict) or not _str(raw.get("url")):
            return None
        status = _str(raw.get("status"), ST_UNKNOWN)
        names = {f.name for f in fields(cls)}
        data: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in names:
                continue
            data[key] = max(0, _int(value)) if key in cls._INT_FIELDS else _str(value)
        data["status"] = status if status in STREAM_STATUSES else ST_UNKNOWN
        # Fallback URLs: listă de stringuri, tolerantă la JSON vechi fără câmp
        raw_fallbacks = raw.get("fallback_urls", [])
        if isinstance(raw_fallbacks, list):
            data["fallback_urls"] = [
                u.strip() for u in raw_fallbacks
                if isinstance(u, str) and u.strip()
            ]
        else:
            data["fallback_urls"] = []
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)