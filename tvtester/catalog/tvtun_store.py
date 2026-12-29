"""Canalele TvTun salvate (tvtun.json): link, interval de scanare, ultimul rezultat, planificare.

`TvTunEntry` are INTENȚIONAT aceleași câmpuri de planificare ca `StreamRecord`
(next_check, refresh_due, attempts, giveups, errors, status) și ca `CatalogEntry`
(key, enabled, recheck_min, embed_url): același obiect poate fi dat planificatorului
(`Monitor`) și ca «intrare», și ca «înregistrare», deci logica de reîncercări, pauze
și anti-bot e aceeași ca la canale-tv, fără cod duplicat.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..config import DATA_DIR
from ..util import now_iso
from .entries import (RECHECK_DEFAULT, ST_OK, ST_UNKNOWN, STREAM_STATUSES, _clamp_recheck, _int,
                      _source_channel_id, _str, ensure_source_channel_id, new_source_channel_id)
from .store import FORMAT_VERSION, read_json, write_json_atomic

TVTUN_FILE = DATA_DIR / "tvtun.json"
MAX_RESOLVE_FIRST = 30
MODE_LIVE = "LIVE"
MODE_VOD = "VOD"


def normalize_url(url: str) -> str:
    """Formă comparabilă: schemă/host cu litere mici, fără fragment și fără «/» final."""
    parsed = urlparse(url.strip())
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}{path}{query}"


def slug_from_url(url: str) -> str:
    """Un nume lizibil din link: parametrul `url=` (ca la tvtun.com/canal/?url=...) sau ultimul segment."""
    parsed = urlparse(url)
    values = parse_qs(parsed.query).get("url")
    if values and values[0].strip():
        return values[0].strip()
    return parsed.path.rstrip("/").split("/")[-1] or (parsed.hostname or "canal")


def make_key(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned or "canal"


@dataclass
class TvTunItem:
    """Un program rejucabil (VOD/catchup) al unui canal."""

    prog_id: str
    title: str
    time_str: str = ""
    stream_url: str = ""
    referer: str = ""
    resolved_at: str = ""   # când s-a obținut stream_url (tokenii expiră)

    # Monitoring state (individual stream)
    status: str = ST_UNKNOWN
    detail: str = ""
    last_check: str = ""
    last_ok: str = ""
    next_check: str = ""
    refresh_due: str = ""
    attempts: int = 0
    giveups: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, Any]:
        return vars(self).copy()

    @classmethod
    def from_dict(cls, raw: Any) -> "TvTunItem | None":
        if not isinstance(raw, dict) or not _str(raw.get("prog_id")) or not _str(raw.get("title")):
            return None

        # Construct fields dictionary from raw keys
        # Use _str to convert to string (handles None, empty, etc.)
        # Monitoring fields use _int for numeric fields
        fields = {
            "prog_id": _str(raw.get("prog_id")),
            "title": _str(raw.get("title")),
            "time_str": _str(raw.get("time_str")),
            "stream_url": _str(raw.get("stream_url")),
            "referer": _str(raw.get("referer")),
            "resolved_at": _str(raw.get("resolved_at")),
            "status": _str(raw.get("status"), ST_UNKNOWN),
            "detail": _str(raw.get("detail"), ""),
            "last_check": _str(raw.get("last_check"), ""),
            "last_ok": _str(raw.get("last_ok"), ""),
            "next_check": _str(raw.get("next_check"), ""),
            "refresh_due": _str(raw.get("refresh_due"), ""),
            "attempts": max(0, _int(raw.get("attempts"), 0)),
            "giveups": max(0, _int(raw.get("giveups"), 0)),
            "errors": max(0, _int(raw.get("errors"), 0)),
        }
        return cls(**fields)


@dataclass
class TvTunEntry:
    key: str
    url: str                          # pagina canalului pe tvtun.com
    name: str = ""                    # gol până la prima scanare (se citește de pe pagină)
    enabled: bool = True
    recheck_min: int = RECHECK_DEFAULT  # interval de scanare: 0 = implicit, -1 = oprit, >0 = minute
    resolve_first: int = 0            # câte VOD (primele din listă) își rezolvă streamul la fiecare scanare
    # --- ultimul rezultat ---
    mode: str = ""                    # "", "LIVE" sau "VOD"
    now_title: str = ""
    now_time: str = ""
    live_url: str = ""
    live_referer: str = ""
    items: list[TvTunItem] = field(default_factory=list)
    last_scan: str = ""
    last_error: str = ""
    # --- planificare / stare (aceleași nume ca StreamRecord) ---
    status: str = ST_UNKNOWN
    detail: str = ""
    last_check: str = ""
    last_ok: str = ""
    next_check: str = ""
    refresh_due: str = ""
    attempts: int = 0
    giveups: int = 0
    errors: int = 0
    source_channel_id: str = field(default_factory=new_source_channel_id)  # nu se schimbă niciodată

    # --- compatibilitate cu `Monitor` (care așteaptă o «intrare») ---

    @property
    def embed_url(self) -> str:
        return self.url

    @property
    def display_name(self) -> str:
        return self.name or slug_from_url(self.url)

    # --- operații ---

    def apply_check(self, status: str, detail: str = "") -> None:
        """Aplică rezultatul unei verificări HTTP pentru canalul LIVE."""
        stamp = now_iso()
        self.status, self.detail, self.last_check = status, detail, stamp
        if status == ST_OK:
            self.last_ok = stamp

    def apply_item_check(self, prog_id: str, status: str, detail: str = "") -> None:
        """Aplică rezultatul unei verificări HTTP pentru un item VOD."""
        for item in self.items:
            if item.prog_id == prog_id:
                stamp = now_iso()
                item.status, item.detail, item.last_check = status, detail, stamp
                if status == ST_OK:
                    item.last_ok = stamp
                break

    def apply_scan(self, result: dict, stamp: str | None = None) -> None:
        """Încorporează rezultatul unei scanări. Streamurile VOD rezolvate înainte se păstrează
        pentru programele care există și acum (tokenul poate fi vechi, dar utilizatorul îl poate reîmprospăta)."""
        stamp = stamp or now_iso()
        self.last_scan = stamp
        self.last_error = _str(result.get("reason"))
        if result.get("channel_name"):
            self.name = self.name or result["channel_name"]
        mode = _str(result.get("mode"))
        if mode in (MODE_LIVE, MODE_VOD):
            self.mode = mode
            self.now_title = _str(result.get("now_title"))
            self.now_time = _str(result.get("now_time"))

        if mode == MODE_LIVE and _str(result.get("live_url")):
            if result["live_url"] != self.live_url:
                self.status, self.detail = ST_UNKNOWN, ""
            self.live_url = result["live_url"]
            self.live_referer = _str(result.get("live_referer"))

        if mode == MODE_VOD:
            old = {item.prog_id: item for item in self.items}
            merged: list[TvTunItem] = []
            for raw in result.get("vod") or []:
                item = TvTunItem.from_dict(raw)
                if item is None:
                    continue
                if item.prog_id in old:
                    # prog_id survived the re-scan — keep monitoring state,
                    # update stream_url/referer/resolved_at from the new scan
                    old_item = old[item.prog_id]
                    fresh = bool(item.stream_url) and item.stream_url != old_item.stream_url
                    if item.stream_url:
                        item.resolved_at = stamp
                    elif old_item.stream_url:
                        item.stream_url = old_item.stream_url
                        item.referer = old_item.referer
                        item.resolved_at = old_item.resolved_at
                    if fresh:
                        # alt stream decât înainte: verdictul vechi (mort/viu) nu mai e valabil, se reverifică
                        merged.append(item)
                        continue
                    # copy monitoring state back from old
                    item.status = old_item.status
                    item.detail = old_item.detail
                    item.last_check = old_item.last_check
                    item.last_ok = old_item.last_ok
                    item.next_check = old_item.next_check
                    item.refresh_due = old_item.refresh_due
                    item.attempts = old_item.attempts
                    item.giveups = old_item.giveups
                    item.errors = old_item.errors
                elif item.stream_url:
                    # new prog_id with a resolved stream — fresh monitoring state
                    item.resolved_at = stamp
                merged.append(item)
            self.items = merged

    # --- serializare ---

    def to_dict(self) -> dict[str, Any]:
        data = {k: getattr(self, k) for k in self.__dataclass_fields__ if k != "items"}
        data["items"] = [item.to_dict() for item in self.items]
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> "TvTunEntry | None":
        if not isinstance(raw, dict) or not _str(raw.get("url")):
            return None
        url = _str(raw.get("url"))
        status = _str(raw.get("status"), ST_UNKNOWN)
        mode = _str(raw.get("mode"))
        entry = cls(
            key=_str(raw.get("key")) or make_key(slug_from_url(url)),
            url=url,
            name=_str(raw.get("name")),
            enabled=raw.get("enabled") is not False,
            recheck_min=_clamp_recheck(_int(raw.get("recheck_min"), RECHECK_DEFAULT)),
            resolve_first=max(0, min(MAX_RESOLVE_FIRST, _int(raw.get("resolve_first")))),
            mode=mode if mode in (MODE_LIVE, MODE_VOD) else "",
            now_title=_str(raw.get("now_title")),
            now_time=_str(raw.get("now_time")),
            live_url=_str(raw.get("live_url")),
            live_referer=_str(raw.get("live_referer")),
            last_scan=_str(raw.get("last_scan")),
            last_error=_str(raw.get("last_error")),
            status=status if status in STREAM_STATUSES else ST_UNKNOWN,
            detail=_str(raw.get("detail")),
            last_check=_str(raw.get("last_check")),
            last_ok=_str(raw.get("last_ok")),
            next_check=_str(raw.get("next_check")),
            refresh_due=_str(raw.get("refresh_due")),
            attempts=max(0, _int(raw.get("attempts"))),
            giveups=max(0, _int(raw.get("giveups"))),
            errors=max(0, _int(raw.get("errors"))),
            source_channel_id=_source_channel_id(raw.get("source_channel_id")),
        )
        raw_items = raw.get("items")
        for item in raw_items if isinstance(raw_items, list) else []:
            parsed = TvTunItem.from_dict(item)
            if parsed is not None:
                entry.items.append(parsed)
        return entry


class TvTunStore:
    """Lista canalelor TvTun. Folosită doar din thread-ul UI. `get(key)` întoarce intrarea,
    care servește și ca «înregistrare» pentru `Monitor`."""

    def __init__(self, path: Path = TVTUN_FILE) -> None:
        self.path = path
        self.entries: list[TvTunEntry] = []

    def load(self) -> None:
        raw = read_json(self.path)   # un JSON corupt se păstrează ca *.corrupt-<timp>
        rows = raw.get("channels") if isinstance(raw, dict) else None
        self.entries = []
        seen: set[str] = set()
        seen_ids: set[str] = set()
        migrated = False
        for item in rows if isinstance(rows, list) else []:
            entry = TvTunEntry.from_dict(item)
            if entry is None:
                continue
            entry.key = self._dedupe(entry.key, seen)
            seen.add(entry.key)
            migrated |= ensure_source_channel_id(entry, item, seen_ids)
            self.entries.append(entry)
        if migrated:
            write_json_atomic(self.path, raw)

    def save(self) -> None:
        write_json_atomic(self.path, {"version": FORMAT_VERSION,
                                      "channels": [e.to_dict() for e in self.entries]})

    # ---------- acces ----------

    def get(self, key: str) -> TvTunEntry | None:
        return next((e for e in self.entries if e.key == key), None)

    def find_url(self, url: str) -> TvTunEntry | None:
        wanted = normalize_url(url)
        return next((e for e in self.entries if normalize_url(e.url) == wanted), None)

    # ---------- modificări ----------

    @staticmethod
    def _dedupe(key: str, used: set[str]) -> str:
        candidate, n = key, 2
        while candidate in used:
            candidate, n = f"{key}-{n}", n + 1
        return candidate

    def add(self, url: str, name: str = "", recheck_min: int = RECHECK_DEFAULT,
            resolve_first: int = 0) -> TvTunEntry | None:
        """Adaugă un canal. None dacă linkul există deja (comparat normalizat)."""
        url = url.strip()
        if self.find_url(url) is not None:
            return None
        entry = TvTunEntry(
            key=self._dedupe(make_key(slug_from_url(url)), {e.key for e in self.entries}),
            url=url,
            name=name.strip(),
            recheck_min=_clamp_recheck(recheck_min),
            resolve_first=max(0, min(MAX_RESOLVE_FIRST, resolve_first)),
            next_check=now_iso(),   # scanare datorată imediat (cât permit ritmul și pauza orară)
        )
        self.entries.append(entry)
        return entry

    def remove(self, key: str) -> bool:
        before = len(self.entries)
        self.entries = [e for e in self.entries if e.key != key]
        return len(self.entries) != before
