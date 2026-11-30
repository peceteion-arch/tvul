"""Import dintr-un playlist M3U existent: intrările devin canale în catalog + streamuri."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ..config import MAIN_URL
from ..util import is_http_url
from .entries import EPG_AUTO, CatalogEntry
from .epg import EpgGuide
from .store import Catalog, StreamStore, make_key

_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
_EXTINF_RE = re.compile(r"^#EXTINF:\s*-?\d+(?:\.\d+)?(.*)$")


@dataclass
class M3uItem:
    label: str
    attrs: dict[str, str] = field(default_factory=dict)
    referer: str = ""
    url: str = ""


def parse_m3u(text: str) -> list[M3uItem]:
    items: list[M3uItem] = []
    current: M3uItem | None = None

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue

        match = _EXTINF_RE.match(line)
        if match:
            rest = match.group(1)
            attrs = dict(_ATTR_RE.findall(rest))
            remainder = _ATTR_RE.sub("", rest)
            label = remainder.split(",", 1)[1].strip() if "," in remainder else ""
            current = M3uItem(label=label, attrs=attrs)
            continue

        if current is None:
            continue

        if line.startswith("#"):
            lowered = line.lower()
            if lowered.startswith("#extvlcopt:http-referrer="):
                current.referer = line.split("=", 1)[1].strip()
            continue

        if is_http_url(line):
            current.url = line
            items.append(current)
        current = None

    return items


@dataclass
class ImportStats:
    matched: int = 0
    added: int = 0
    skipped: int = 0
    streams: int = 0
    new_keys: list[str] = field(default_factory=list)


def import_live_m3u(
    text: str,
    catalog: Catalog,
    streams: StreamStore,
    guide: EpgGuide | None = None,
    site_url: str = MAIN_URL,
) -> ImportStats:
    """Importă intrările al căror referer e site-ul sursă (restul: VOD/filme, se ignoră)."""
    host = urlparse(site_url).hostname
    stats = ImportStats()

    for item in parse_m3u(text):
        if urlparse(item.referer).hostname != host:
            stats.skipped += 1
            continue

        tvg_name = item.attrs.get("tvg-name", "").strip()
        tvg_id = item.attrs.get("tvg-id", "").strip()
        entry = catalog.find("", tvg_name, item.label)

        if entry is None:
            label = item.label or tvg_name
            if not label:
                stats.skipped += 1
                continue
            entry = catalog.add(
                CatalogEntry(
                    key=make_key(tvg_name or label),
                    source_label=tvg_name or label,
                    label=label,
                    tvg_name=tvg_name or label,
                    tvg_id=tvg_id,
                    epg_mode=EPG_AUTO,
                    group=item.attrs.get("group-title", "").strip(),
                    referer=item.referer or MAIN_URL,
                )
            )
            if guide is not None and (not tvg_id or not guide.has(tvg_id)):
                entry.tvg_id = guide.auto_match(tvg_id, label, tvg_name) or entry.tvg_id
            stats.added += 1
            stats.new_keys.append(entry.key)
        else:
            stats.matched += 1

        if streams.set_found(entry.key, item.url, item.referer):
            stats.streams += 1

    return stats
