"""Generează data/channels.default.json și data/streams.seed.json.

Surse: lista M3U existentă (ordinea, tvg-id, streamurile), tabelul DEFAULT_EPG_SPECS
din scriptul vechi (paginile embed) și un XMLTV (pentru potrivirea ID-urilor EPG).

Utilizare:
    python tools/build_seed.py --script antena_inspect2.py --m3u lista.m3u --epg romania1.xml
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tvtester.catalog.entries import EPG_AUTO, EPG_NONE, CatalogEntry  # noqa: E402
from tvtester.catalog.epg import EpgGuide  # noqa: E402
from tvtester.catalog.m3u_import import parse_m3u  # noqa: E402
from tvtester.catalog.store import FORMAT_VERSION, make_key, write_json_atomic  # noqa: E402
from tvtester.config import MAIN_URL  # noqa: E402
from tvtester.util import norm_name_variants, now_iso  # noqa: E402

# (grup, cuvinte-cheie în numele normalizat). Prima potrivire câștigă.
GROUP_RULES = [
    ("PPV", ("ppv",)),
    ("Sport", ("sport", "arena")),
    ("Știri", ("a3cnn", "antena3cnn", "national24", "romaniatv", "realitatea", "b1tv",
               "euronews", "cnn", "bbcnews", "primanews", "news24", "digi24")),
    ("Copii", ("minimax", "cartoon", "disney", "nick", "jimjam", "duck", "boomerang")),
    ("Documentare", ("discovery", "natgeo", "nationalgeographic", "investigation", "crime",
                     "tlc", "bbcearth", "viasat", "travel", "paprika", "hgtv", "cbsreality")),
    ("Muzică", ("taraf", "favorit", "etno", "hitmusic", "utv", "kisstv", "musicchannel", "zutv")),
    ("Filme și seriale", ("film", "hbo", "showtime", "cinema", "tv1000", "epicdrama", "amc",
                          "axn", "bollywood", "comedycentral", "warner")),
]
NO_EPG_KEYWORDS = ("ppv", "showtime")


def pick_group(*names: str) -> str:
    keys = set()
    for name in names:
        keys |= norm_name_variants(name)
    for group, words in GROUP_RULES:
        if any(word in key for key in keys for word in words):
            return group
    return "Generale"


def has_no_epg(label: str) -> bool:
    """Canale fără EPG prin natura lor (PPV, Showtime). Verifică TOATE variantele normalizate."""
    return any(w in v for v in norm_name_variants(label) for w in NO_EPG_KEYWORDS)


def load_specs(script: Path) -> list[tuple[str, ...]]:
    src = script.read_text(encoding="utf-8")
    start = src.index("DEFAULT_EPG_SPECS")
    start = src.index("= [", start) + 2
    end = src.index("\n]\n", start) + 2
    return ast.literal_eval(src[start:end])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", required=True, type=Path)
    parser.add_argument("--m3u", required=True, type=Path)
    parser.add_argument("--epg", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "tvtester" / "data")
    args = parser.parse_args()

    specs = load_specs(args.script)
    guide = EpgGuide.from_file(args.epg)
    items = [i for i in parse_m3u(args.m3u.read_text(encoding="utf-8"))
             if i.referer.rstrip("/") == MAIN_URL.rstrip("/")]

    def find_spec(*names: str):
        wanted = set().union(*(norm_name_variants(n) for n in names if n))
        for spec in specs:
            have = set().union(*(norm_name_variants(s) for s in (spec[0], spec[2], spec[3]) if s))
            if have & wanted:
                return spec
        return None

    entries: list[CatalogEntry] = []
    streams: dict[str, dict[str, str]] = {}
    used_specs: set[int] = set()
    used_keys: set[str] = set()
    stamp = now_iso()

    def new_key(label: str) -> str:
        base, key, n = make_key(label), make_key(label), 2
        while key in used_keys:
            key, n = f"{base}-{n}", n + 1
        used_keys.add(key)
        return key

    def resolve_epg(*candidates: str) -> str:
        for cand in candidates:
            if cand and guide.has(cand):
                return cand
        for cand in candidates:
            fixed = guide.resolve_id(cand) if cand else ""   # «Antena 1.ro» -> «Antena1.ro»
            if fixed:
                return fixed
        matched = guide.auto_match(*candidates)
        if matched:
            return matched
        # Fără potrivire în ghid: ID-ul rămâne fără spații, ca în ghidurile open-epg.
        return "".join(candidates[0].split()) if candidates and candidates[0] else ""

    for item in items:
        tvg_name = item.attrs.get("tvg-name", "").strip() or item.label
        tvg_id = item.attrs.get("tvg-id", "").strip()
        spec = find_spec(tvg_name, item.label)
        if spec:
            used_specs.add(specs.index(spec))
        label = item.label or tvg_name
        no_epg = has_no_epg(label)
        entry = CatalogEntry(
            key=new_key(label),
            source_label=spec[0] if spec else tvg_name,
            label=label,
            tvg_name=tvg_name,
            embed_url=f"{MAIN_URL.rstrip('/')}/channel/{spec[4]}" if spec and spec[4] else "",
            tvg_id="" if no_epg else resolve_epg(tvg_id, label, tvg_name),
            epg_mode=EPG_NONE if no_epg else EPG_AUTO,
            group=pick_group(label, tvg_name),
            referer=item.referer or MAIN_URL,
        )
        entries.append(entry)
        streams[entry.key] = {"url": item.url, "referer": item.referer, "status": "unknown",
                              "detail": "", "found_at": stamp, "last_check": "", "last_ok": ""}

    # Canale cunoscute din script, dar absente din listă: la sfârșit, fără stream (sau cu cel din script).
    for index, spec in enumerate(specs):
        if index in used_specs:
            continue
        src_label, tvg_id, tvg_name, disp, slug, ref, m3u8 = spec
        label = disp or tvg_name or src_label
        no_epg = has_no_epg(label)
        entry = CatalogEntry(
            key=new_key(label), source_label=src_label, label=label, tvg_name=tvg_name or src_label,
            embed_url=f"{MAIN_URL.rstrip('/')}/channel/{slug}" if slug else "",
            tvg_id="" if no_epg else resolve_epg(tvg_id, label, tvg_name),
            epg_mode=EPG_NONE if no_epg else EPG_AUTO,
            group=pick_group(label, tvg_name), referer=ref or MAIN_URL,
        )
        entries.append(entry)
        if m3u8:
            streams[entry.key] = {"url": m3u8, "referer": ref or MAIN_URL, "status": "unknown",
                                  "detail": "", "found_at": stamp, "last_check": "", "last_ok": ""}

    args.out.mkdir(parents=True, exist_ok=True)
    write_json_atomic(args.out / "channels.default.json",
                      {"version": FORMAT_VERSION, "entries": [e.to_dict() for e in entries]})
    write_json_atomic(args.out / "streams.seed.json", {"version": FORMAT_VERSION, "streams": streams})

    # ---- raport ----
    print(f"{len(entries)} canale, {len(streams)} streamuri")
    print(f"fără embed_url (se învață la «Citește canalele»): {sum(1 for e in entries if not e.embed_url)}")
    missing = [(e.label, e.tvg_id) for e in entries if e.epg_mode != EPG_NONE and not (e.tvg_id and guide.has(e.tvg_id))]
    print("fără EPG valid:", missing)
    groups: dict[str, list[str]] = {}
    for e in entries:
        groups.setdefault(e.group, []).append(e.label)
    for g, names in groups.items():
        print(f"  [{g}] ({len(names)}): {', '.join(names)}")


if __name__ == "__main__":
    main()
