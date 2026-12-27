"""Generarea playlisturilor M3U (live cu EPG și VOD) + selecția canalelor de exportat."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..catalog.entries import ST_DECOY, ST_OK, CatalogEntry
from ..catalog.epg import EpgGuide
from ..catalog.store import StreamStore
from ..config import MAIN_URL, TVTUN_BASE_URL, MANIFEST_RE, SEGMENT_RE
from ..util import age_hours, is_http_url

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean_text(text: str) -> str:
    """Scoate caracterele de control (rupere de linie = injecție de rânduri în M3U) și ghilimelele."""
    return _CONTROL_RE.sub(" ", text).replace('"', "").strip()


@dataclass
class ExportItem:
    tvg_id: str
    tvg_name: str
    label: str
    group: str
    referer: str
    url: str
    fallback_urls: list[str] = field(default_factory=list)


@dataclass
class ExportSelection:
    items: list[ExportItem] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (nume canal, motiv)
    warnings: list[str] = field(default_factory=list)
    fixed_ids: list[tuple[str, str]] = field(default_factory=list)   # (id din catalog, id din EPG)


def select_export_items(
    entries: list[CatalogEntry],
    streams: StreamStore,
    guide: EpgGuide | None = None,
    *,
    only_ok: bool = False,
    max_age_h: float = 0.0,
) -> ExportSelection:
    """Alege ce intră în playlist, în ordinea din catalog."""
    result = ExportSelection()

    for entry in entries:
        name = entry.display_name

        if not entry.enabled:
            result.skipped.append((name, "dezactivat"))
            continue

        record = streams.get(entry.key)
        if record is None or not record.url:
            result.skipped.append((name, "fără stream"))
            continue

        url = record.url.strip()
        if not is_http_url(url) or _CONTROL_RE.search(url) or " " in url:
            result.skipped.append((name, "URL invalid"))
            continue

        if record.status == ST_DECOY:
            result.skipped.append((name, "stream momeală (decoy)"))
            continue

        if only_ok:
            if record.status != ST_OK:
                result.skipped.append((name, f"neverificat ok ({record.status})"))
                continue
            if max_age_h > 0:
                age = age_hours(record.last_ok)
                if age is None or age > max_age_h:
                    result.skipped.append((name, f"verificare mai veche de {max_age_h:g} h"))
                    continue

        tvg_id = entry.effective_tvg_id().strip()
        if tvg_id and guide is not None and not guide.has(tvg_id):
            # ID-ul din catalog poate avea spații («Antena 1.ro»), cel din EPG nu («Antena1.ro»).
            fixed = guide.resolve_id(tvg_id)
            if fixed:
                result.fixed_ids.append((tvg_id, fixed))
                tvg_id = fixed
        if tvg_id and guide is not None and not guide.has(tvg_id):
            result.warnings.append(f"{name}: tvg-id «{tvg_id}» nu există în EPG")

        result.items.append(
            ExportItem(
                tvg_id=tvg_id,
                tvg_name=entry.tvg_name or entry.source_label or name,
                label=entry.label or name,
                group=entry.group,
                referer=record.referer or entry.referer or MAIN_URL,
                url=url,
                fallback_urls=list(record.fallback_urls),
            )
        )

    return result


def build_live_playlist(
    items: list[ExportItem],
    epg_urls: list[str] | None = None,
    include_groups: bool = True,
) -> str:
    """Playlist live cu EPG atașat în antet.

    Antetul scrie adresa EPG sub toate numele folosite de playere
    (`url-tvg`, `x-tvg-url`, `epg-url`); cele necunoscute sunt ignorate.
    """
    urls = [u.strip() for u in (epg_urls or []) if u and u.strip()]
    if urls:
        joined = ",".join(urls)
        header = f'#EXTM3U url-tvg="{joined}" x-tvg-url="{joined}" epg-url="{joined}"'
    else:
        header = "#EXTM3U"

    lines = [header, ""]
    for item in items:
        name = clean_text(item.tvg_name)
        label = clean_text(item.label) or name
        attrs = f' tvg-id="{clean_text(item.tvg_id)}"' if item.tvg_id.strip() else ""
        attrs += f' tvg-name="{name}"'
        if include_groups and item.group.strip():
            attrs += f' group-title="{clean_text(item.group)}"'

        lines.append(f"#EXTINF:-1{attrs}, {label}")
        lines.append(f"#EXTVLCOPT:http-referrer={clean_text(item.referer) or MAIN_URL}")
        lines.append(item.url.strip())
        # Scrie și sursele fallback ca rânduri M3U separate (aceeași etichetă, alt URL)
        for fallback_url in getattr(item, "fallback_urls", []):
            # Paginile web fallback nu sunt streamuri: în playlist intră doar adresele media.
            path = fallback_url.strip().split("?", 1)[0]
            if MANIFEST_RE.search(path) or SEGMENT_RE.search(path):
                lines.append(f"#EXTINF:-1{attrs}, {label} (fallback)")
                lines.append(f"#EXTVLCOPT:http-referrer={clean_text(item.referer) or MAIN_URL}")
                lines.append(fallback_url.strip())
        lines.append("")

    return "\n".join(lines).rstrip() + "\n" if items else header + "\n"


def build_m3u_entries(items: list[tuple[str, str, str, str]]) -> str:
    """Playlist VOD. items: listă de (titlu, group_title, stream_url, referer)."""
    lines = ["#EXTM3U"]
    for title, group, url, referer in items:
        if not url.strip():
            continue
        safe_title = clean_text(title)
        safe_group = clean_text(group)
        lines.append(f'#EXTINF:-1 tvg-name="{safe_title}" group-title="{safe_group}",{safe_title}')
        lines.append(f"#EXTVLCOPT:http-referrer={clean_text(referer) or TVTUN_BASE_URL}")
        lines.append(url.strip())
    return "\n".join(lines) + ("\n" if len(lines) > 1 else "")


def write_text(path: Path, content: str) -> None:
    """Scriere atomică (nu lasă un playlist trunchiat dacă procesul se oprește)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)