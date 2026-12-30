"""Modelele catalogului: intrările din șablon și înregistrările de stream."""

from __future__ import annotations

import copy
import uuid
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


def new_source_channel_id() -> str:
    """Identificator persistent de canal (UUID v4), independent de cheia locală `key`."""
    return str(uuid.uuid4())


def _source_channel_id(value: Any) -> str:
    """Păstrează un UUID v4 valid (forma cu cratime); altfel generează unul nou."""
    text = _str(value)
    try:
        parsed = uuid.UUID(text)
    except ValueError:
        return new_source_channel_id()
    if parsed.version != 4 or str(parsed) != text.lower():
        return new_source_channel_id()
    return text


def ensure_source_channel_id(entry: Any, raw: dict, used: set[str]) -> bool:
    """La încărcare: face UUID-ul intrării unic și îl trece în rândul JSON `raw`.

    `used` adună ID-urile deja văzute în fișier (un rând copiat de mână primește altul).
    True dacă `raw` s-a schimbat, deci fișierul trebuie rescris.
    """
    if entry.source_channel_id.lower() in used:
        entry.source_channel_id = new_source_channel_id()
    used.add(entry.source_channel_id.lower())
    if _str(raw.get("source_channel_id")) == entry.source_channel_id:
        return False
    raw["source_channel_id"] = entry.source_channel_id
    return True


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
    source_channel_id: str = field(default_factory=new_source_channel_id)  # nu se schimbă niciodată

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
            source_channel_id=_source_channel_id(raw.get("source_channel_id")),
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


def _workflow_version(value: Any) -> int | None:
    version = _int(value)
    return version if version > 0 else None


@dataclass
class FallbackSource:
    """O sursă fallback: pagina web și, opțional, workflow-ul înregistrat pentru ea."""

    url: str
    id: str = field(default_factory=new_source_channel_id)  # UUID v4, nu se schimbă niciodată
    workflow: Any = None                    # None = fără; altceva se păstrează chiar dacă e stricat
    workflow_version: int | None = None     # numărul înregistrării; are sens doar cu `workflow`
    workflow_url: str = ""                  # URL-ul sursei pentru care s-a înregistrat

    @classmethod
    def from_dict(cls, raw: Any) -> "FallbackSource | None":
        """Acceptă și formatul vechi (doar URL-ul). None dacă nu are URL."""
        if isinstance(raw, str):
            raw = {"url": raw}
        if not isinstance(raw, dict) or not _str(raw.get("url")):
            return None
        workflow = raw.get("workflow")
        # Un workflow deteriorat NU devine „fără workflow”: ar intra pe fluxul generic.
        return cls(
            url=_str(raw.get("url")),
            id=_source_channel_id(raw.get("id")),
            workflow=copy.deepcopy(workflow),
            workflow_version=None if workflow is None else _workflow_version(raw.get("workflow_version")),
            workflow_url="" if workflow is None else _str(raw.get("workflow_url")),
        )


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
    fallback_sources: list[FallbackSource] = field(default_factory=list)  # în ordinea testării

    _INT_FIELDS = ("attempts", "giveups", "errors")

    @classmethod
    def from_dict(cls, raw: Any) -> "StreamRecord | None":
        if not isinstance(raw, dict) or not _str(raw.get("url")):
            return None
        status = _str(raw.get("status"), ST_UNKNOWN)
        names = {f.name for f in fields(cls)}
        data: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in names or key == "fallback_sources":
                continue
            data[key] = max(0, _int(value)) if key in cls._INT_FIELDS else _str(value)
        data["status"] = status if status in STREAM_STATUSES else ST_UNKNOWN
        # Formatul vechi (`fallback_urls`) se citește doar dacă lipsește lista structurată.
        rows = raw.get("fallback_sources")
        if not isinstance(rows, list):
            rows = raw.get("fallback_urls")
        parsed = (FallbackSource.from_dict(r) for r in (rows if isinstance(rows, list) else []))
        data["fallback_sources"] = [source for source in parsed if source is not None]
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def fallback_urls(self) -> list[str]:
        """Doar citire (o copie): sursele se modifică prin `fallback_sources`."""
        return [source.url for source in self.fallback_sources]


_stream_record_init = StreamRecord.__init__


def _init_stream_record(self, *args: Any, fallback_urls: list[str] | None = None, **kwargs: Any) -> None:
    """Păstrează `StreamRecord(..., fallback_urls=[...])`: fiecare URL devine o sursă nouă."""
    if fallback_urls is not None:
        if "fallback_sources" in kwargs:
            raise TypeError("fallback_urls și fallback_sources nu se pot da împreună")
        kwargs["fallback_sources"] = [FallbackSource(url=url) for url in fallback_urls]
    _stream_record_init(self, *args, **kwargs)


StreamRecord.__init__ = _init_stream_record
