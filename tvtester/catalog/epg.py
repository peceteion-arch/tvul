"""EPG (XMLTV): descărcare, parsare, potrivire de canale, "acum rulează".

Nu depinde de UI. Lucrează cu orice XMLTV (inclusiv .gz), nu doar open-epg.com.
"""

from __future__ import annotations

import gzip
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

from ..models import Event, Kind
from ..util import is_http_url, norm_name_variants

MAX_EPG_BYTES = 120 * 1024 * 1024  # plafon de siguranță la descărcare
USER_AGENT = "Mozilla/5.0 (TVChannelTester)"
_TIME_RE = re.compile(r"^(\d{8,14})\s*([+-]\d{4})?$")


@dataclass(frozen=True)
class EpgChannel:
    id: str
    names: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return self.names[0] if self.names else self.id


@dataclass(frozen=True)
class Programme:
    start: datetime
    stop: datetime
    title: str


def parse_xmltv_time(value: str) -> datetime | None:
    """`20261125050000 +0000` -> datetime cu fus orar. Fără fus se presupune UTC."""
    match = _TIME_RE.match((value or "").strip())
    if not match:
        return None

    digits = match.group(1).ljust(14, "0")
    try:
        naive = datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None

    offset = match.group(2)
    if offset:
        sign = 1 if offset[0] == "+" else -1
        delta = timedelta(hours=int(offset[1:3]), minutes=int(offset[3:5]))
        tz = timezone(sign * delta)
    else:
        tz = timezone.utc
    return naive.replace(tzinfo=tz)


def _compact(text: str) -> str:
    return "".join(text.split()).casefold()


@dataclass
class EpgGuide:
    channels: dict[str, EpgChannel] = field(default_factory=dict)
    programmes: dict[str, list[Programme]] = field(default_factory=dict)
    source: str = ""
    file_mtime: float = 0.0

    def __post_init__(self) -> None:
        self._by_norm: dict[str, list[str]] = {}
        self._norms: dict[str, set[str]] = {}
        self._reindex()

    # ---------- construcție ----------

    @classmethod
    def from_file(cls, path: Path) -> "EpgGuide":
        guide = cls(source=str(path))
        guide.file_mtime = path.stat().st_mtime

        with open(path, "rb") as probe:
            gz = probe.read(2) == b"\x1f\x8b"
        opener = gzip.open if gz else open

        with opener(path, "rb") as handle:  # type: ignore[operator]
            for _event, elem in ET.iterparse(handle, events=("end",)):
                if elem.tag == "channel":
                    cid = (elem.get("id") or "").strip()
                    if cid:
                        names = tuple(
                            n.strip()
                            for n in (d.text or "" for d in elem.findall("display-name"))
                            if n and n.strip()
                        )
                        guide.channels.setdefault(cid, EpgChannel(cid, names))
                    elem.clear()
                elif elem.tag == "programme":
                    cid = (elem.get("channel") or "").strip()
                    start = parse_xmltv_time(elem.get("start", ""))
                    stop = parse_xmltv_time(elem.get("stop", ""))
                    title = (elem.findtext("title") or "").strip()
                    if cid and start and stop:
                        guide.programmes.setdefault(cid, []).append(
                            Programme(start, stop, title)
                        )
                    elem.clear()

        for cid, items in guide.programmes.items():
            items.sort(key=lambda p: (p.start, p.stop))
            unique: list[Programme] = []
            for prog in items:
                if not unique or prog != unique[-1]:
                    unique.append(prog)
            guide.programmes[cid] = unique

        guide._reindex()
        return guide

    def _reindex(self) -> None:
        self._by_compact = {}
        for cid in self.channels:
            self._by_compact.setdefault(_compact(cid), []).append(cid)
        self._by_norm = {}
        self._norms = {}
        for cid, channel in self.channels.items():
            variants: set[str] = set()
            for text in (cid, *channel.names):
                variants |= norm_name_variants(text)
            self._norms[cid] = variants
            for variant in variants:
                self._by_norm.setdefault(variant, []).append(cid)

    # ---------- interogări ----------

    def __len__(self) -> int:
        return len(self.channels)

    @property
    def programme_count(self) -> int:
        return sum(len(v) for v in self.programmes.values())

    def has(self, channel_id: str) -> bool:
        return channel_id in self.channels

    def resolve_id(self, channel_id: str) -> str:
        """ID-ul exact din ghid pentru `channel_id`, ignorând spațiile și majusculele.

        «Antena 1.ro» -> «Antena1.ro». Gol dacă nu există potrivire sau e ambiguă.
        """
        if channel_id in self.channels:
            return channel_id
        found = self._by_compact.get(_compact(channel_id), [])
        return found[0] if len(found) == 1 else ""

    def auto_match(self, *names: str) -> str:
        """ID-ul EPG dacă există o potrivire normalizată fără ambiguitate, altfel ''."""
        for name in names:
            if not name:
                continue
            if name in self.channels:
                return name
            found: list[str] = []
            for variant in norm_name_variants(name):
                for cid in self._by_norm.get(variant, ()):
                    if cid not in found:
                        found.append(cid)
            if len(found) == 1:
                return found[0]
        return ""

    def suggest(self, query: str, limit: int = 40) -> list[EpgChannel]:
        """Canale EPG ordonate după asemănarea cu `query` (gol = alfabetic)."""
        ordered = sorted(self.channels.values(), key=lambda c: c.title.lower())
        wanted = norm_name_variants(query)
        if not wanted:
            return ordered[:limit]

        scored: list[tuple[float, EpgChannel]] = []
        for channel in ordered:
            best = 0.0
            for q in wanted:
                for c in self._norms[channel.id]:
                    best = max(best, _similarity(q, c))
            if best >= 0.5:
                scored.append((best, channel))

        scored.sort(key=lambda item: -item[0])  # sortare stabilă: la egalitate rămâne alfabetic
        return [channel for _score, channel in scored[:limit]]

    def now_next(
        self, channel_id: str, when: datetime | None = None, count: int = 3
    ) -> tuple[Programme | None, list[Programme]]:
        """(emisiunea curentă sau None, următoarele `count` emisiuni)."""
        items = self.programmes.get(channel_id)
        if not items:
            return None, []

        moment = when or datetime.now(timezone.utc)
        current: Programme | None = None
        upcoming: list[Programme] = []

        for prog in items:
            # XMLTV de la open-epg termină emisiunile la hh:59:59: toleranță 1 s.
            if prog.start <= moment < prog.stop + timedelta(seconds=1):
                current = prog
            elif prog.start > moment:
                upcoming.append(prog)
                if len(upcoming) >= count:
                    break
        return current, upcoming


def _similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 3 and shorter in longer:
        return 0.8 + 0.15 * len(shorter) / len(longer)
    return 0.75 * SequenceMatcher(None, a, b).ratio()


# ------------------------------------------------------------
# Descărcare
# ------------------------------------------------------------

def download_epg(url: str, dest: Path, timeout: float = 30.0) -> Path:
    """Descarcă EPG-ul în `dest` (scriere atomică). Ridică OSError la eșec."""
    if not is_http_url(url):
        raise OSError(f"URL EPG invalid: {url}")

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, open(tmp, "wb") as out:
            total = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_EPG_BYTES:
                    raise OSError("EPG prea mare (peste 120 MB); descărcare oprită.")
                out.write(chunk)
        if total == 0:
            raise OSError("Răspuns gol de la serverul EPG.")
        os.replace(tmp, dest)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise OSError(f"Nu am putut descărca EPG-ul: {exc}") from exc
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return dest


# ------------------------------------------------------------
# Încărcare în fundal (nu blochează interfața)
# ------------------------------------------------------------

def start_epg_refresh(
    url: str,
    path: Path,
    max_age_h: float,
    force: bool,
    events: "queue.Queue[Event]",
) -> threading.Thread:
    """Încarcă EPG-ul din cache (rapid) și îl descarcă din nou dacă e vechi sau `force`.

    Raportează prin evenimente: Kind.EPG_LOADED (data = EpgGuide, message = sursa),
    Kind.INFO / Kind.WARNING pentru progres și erori.
    """

    def say(kind: str, message: str, data: object = None) -> None:
        events.put(Event(kind, message, data))

    def worker() -> None:
        exists = path.exists()
        age_h = (time.time() - path.stat().st_mtime) / 3600 if exists else None
        stale = age_h is None or age_h > max_age_h

        if exists and not force:
            try:
                say(Kind.EPG_LOADED, "din cache", EpgGuide.from_file(path))
            except (OSError, ET.ParseError, EOFError) as exc:
                say(Kind.WARNING, f"EPG din cache nu poate fi citit ({exc}); îl descarc din nou.")
                stale = True

        if not (force or stale):
            return

        try:
            say(Kind.INFO, f"Descarc EPG: {url}")
            download_epg(url, path)
            say(Kind.EPG_LOADED, "descărcat acum", EpgGuide.from_file(path))
        except (OSError, ET.ParseError, EOFError) as exc:
            say(Kind.WARNING, f"EPG: {exc}")

    thread = threading.Thread(target=worker, name="epg-refresh", daemon=True)
    thread.start()
    return thread
