import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tvtester.catalog.entries import (EPG_AUTO, EPG_MANUAL, EPG_NONE, ST_DECOY, ST_OK,
                                      CatalogEntry, StreamRecord)
from tvtester.catalog.epg import EpgGuide, parse_xmltv_time
from tvtester.catalog.m3u_import import import_live_m3u, parse_m3u
from tvtester.catalog.store import Catalog, StreamStore, make_key
from tvtester.export.m3u import (ExportItem, build_live_playlist, build_m3u_entries, clean_text,
                                 select_export_items)
from tvtester.util import norm_name_variants

XML = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
<channel id="Digi 24.ro"><display-name>Digi 24</display-name></channel>
<channel id="Kanal D.ro"><display-name>Kanal D</display-name></channel>
<channel id="HBO.ro"><display-name>HBO</display-name></channel>
<channel id="HBO 2.ro"><display-name>HBO 2</display-name></channel>
<channel id="Digi Sport 1.ro"><display-name>Digi Sport 1</display-name></channel>
<channel id="Digi Sport 1 HD.ro"><display-name>Digi Sport 1 HD</display-name></channel>
<programme start="20261125120000 +0000" stop="20261125125959 +0000" channel="Digi 24.ro"><title>Stiri</title></programme>
<programme start="20261125130000 +0000" stop="20261125135959 +0000" channel="Digi 24.ro"><title>Interviu</title></programme>
<programme start="20261125130000 +0000" stop="20261125135959 +0000" channel="Digi 24.ro"><title>Interviu</title></programme>
<programme start="garbage" stop="x" channel="Digi 24.ro"><title>Rau</title></programme>
</tv>
"""


@pytest.fixture
def guide(tmp_path):
    path = tmp_path / "epg.xml"
    path.write_text(XML, encoding="utf-8")
    return EpgGuide.from_file(path)


# ---------- normalizare ----------

@pytest.mark.parametrize("a,b", [("Digi 24.ro", "Digi24"), ("HB0 2", "HBO 2.ro"),
                                 ("F1lm B0X", "Film Box"), ("EUR0SP0RT 1", "Eurosport 1")])
def test_name_variants_overlap(a, b):
    assert norm_name_variants(a) & norm_name_variants(b)


def test_real_numbers_untouched():
    assert norm_name_variants("TV 1000") == {"tv1000"}
    assert not (norm_name_variants("A1 HD") & norm_name_variants("Al HD"))


# ---------- EPG ----------

def test_time_parsing():
    assert parse_xmltv_time("20261125050000 +0200").utcoffset().total_seconds() == 7200
    assert parse_xmltv_time("20261125") .hour == 0
    assert parse_xmltv_time("nu e data") is None


def test_epg_load_dedupe_and_bad_rows(guide):
    assert len(guide) == 6
    assert guide.programme_count == 2  # duplicatul și rândul stricat dispar


def test_auto_match_rules(guide):
    assert guide.auto_match("Digi24.ro") == "Digi 24.ro"
    assert guide.auto_match("HB0 2") == "HBO 2.ro"
    assert guide.auto_match("NEWS24") == ""             # fără potrivire inventată
    assert guide.auto_match("Digi Sport 1") == "Digi Sport 1.ro"  # id exact bate varianta HD


def test_suggest_and_now_next(guide):
    assert guide.suggest("kanal d2")[0].id == "Kanal D.ro"
    assert len(guide.suggest("")) == 6
    current, upcoming = guide.now_next("Digi 24.ro", datetime(2026, 11, 25, 12, 30, tzinfo=timezone.utc))
    assert current.title == "Stiri" and upcoming[0].title == "Interviu"
    # în golul de 1 secundă dintre emisiuni nu raportăm "nimic"
    current, _ = guide.now_next("Digi 24.ro", datetime(2026, 11, 25, 12, 59, 59, 500000, tzinfo=timezone.utc))
    assert current is not None and current.title == "Stiri"
    assert guide.now_next("necunoscut") == (None, [])


# ---------- catalog ----------

def test_default_seed_loads_and_roundtrips(tmp_path):
    cat = Catalog(tmp_path / "c.json")
    cat.load()
    assert len(cat.entries) >= 90
    assert (tmp_path / "c.json").exists()        # seed copiat la prima pornire
    keys = [e.key for e in cat.entries]
    assert len(keys) == len(set(keys))
    cat2 = Catalog(tmp_path / "c.json")
    cat2.load()
    assert [e.to_dict() for e in cat2.entries] == [e.to_dict() for e in cat.entries]


def test_find_by_slug_and_name(tmp_path):
    cat = Catalog(tmp_path / "c.json")
    cat.load()
    assert cat.find("https://canale-tv.net/channel/hb.html", "ceva").label == "HBO"
    assert cat.find("", "HB0 2").label == "HBO 2"
    assert cat.find("", "Canal Inexistent") is None


def test_move_and_set_epg(tmp_path):
    cat = Catalog(tmp_path / "c.json")
    cat.load()
    first, second = cat.entries[0].key, cat.entries[1].key
    assert cat.move(first, 1) and cat.entries[1].key == first and cat.entries[0].key == second
    assert not cat.move(second, -1)               # deja primul
    cat.set_epg(first, "X.ro", EPG_MANUAL)
    assert cat.get(first).tvg_id == "X.ro"
    cat.set_epg(first, "X.ro", EPG_NONE)
    assert cat.get(first).tvg_id == ""


def test_corrupt_json_is_preserved_and_seed_used(tmp_path):
    bad = tmp_path / "c.json"
    bad.write_text("{nu e json", encoding="utf-8")
    cat = Catalog(bad)
    cat.load()
    assert len(cat.entries) >= 90
    assert list(tmp_path.glob("c.json.corrupt-*"))


def test_tolerant_entry_parsing():
    assert CatalogEntry.from_dict("x") is None
    assert CatalogEntry.from_dict({}) is None
    e = CatalogEntry.from_dict({"label": "A", "epg_mode": "???", "enabled": False})
    assert e.epg_mode == EPG_AUTO and e.enabled is False and e.key == "A"


def test_stream_store_semantics(tmp_path):
    st = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    st.load()
    assert st.set_found("a", "http://h/x/y/stream1.m3u8", "R")
    st.apply_check("a", ST_OK, "bun")
    assert st.get("a").last_ok
    assert not st.set_found("a", "http://h/x/y/stream1.m3u8", "R")   # același URL: starea rămâne
    assert st.get("a").status == ST_OK
    assert st.set_found("a", "http://h/x/y/stream2.m3u8", "R")       # URL nou: resetare
    assert st.get("a").status == "unknown" and st.get("a").last_ok == ""
    st.set_found("b", "http://alt-host/x/y/stream2.m3u8")
    assert st.duplicates() == [["a", "b"]]
    st.save()
    st2 = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    st2.load()
    assert st2.get("a").url.endswith("stream2.m3u8")


# ---------- M3U import ----------

M3U = '''#EXTM3U
#EXTINF:-1 tvg-id="HBO.ro" tvg-name="HB0", HBO
#EXTVLCOPT:http-referrer=https://canale-tv.net/
https://cdn.example/hbo/index.m3u8

#EXTINF:-1 tvg-name="Film Din Alt Site" group-title="Filme",Film
#EXTVLCOPT:http-referrer=https://tvtun.com/
https://cdn.example/vod.m3u8

#EXTINF:-1 tvg-id="Nou.ro" tvg-name="CANAL NOU", CANAL NOU
#EXTVLCOPT:http-referrer=https://canale-tv.net/
https://cdn.example/nou/index.m3u8
'''


def test_m3u_parse_and_import(tmp_path):
    items = parse_m3u(M3U)
    assert [i.label for i in items] == ["HBO", "Film", "CANAL NOU"]
    cat = Catalog(tmp_path / "c.json")
    cat.load()
    st = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    st.load()
    before = len(cat.entries)
    stats = import_live_m3u(M3U, cat, st)
    assert (stats.matched, stats.added, stats.skipped) == (1, 1, 1)
    assert len(cat.entries) == before + 1
    assert st.url_for(cat.find("", "HB0").key) == "https://cdn.example/hbo/index.m3u8"


# ---------- export ----------

def _env(tmp_path):
    cat = Catalog(tmp_path / "c.json", tmp_path / "none.json")
    cat.entries = [
        CatalogEntry(key="a", source_label="A", label="A", tvg_id="Digi 24.ro", group="Stiri"),
        CatalogEntry(key="b", source_label="B", label="B"),
        CatalogEntry(key="c", source_label="C", label="C", enabled=False),
        CatalogEntry(key="d", source_label="D", label="D", tvg_id="Lipsa.ro", epg_mode=EPG_MANUAL),
        CatalogEntry(key="e", source_label="E", label="E", tvg_id="Digi 24.ro", epg_mode=EPG_NONE),
    ]
    st = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    for k in "acde":
        st.set_found(k, f"http://h/{k}/index.m3u8", "http://r/")
    st.apply_check("a", ST_OK)
    st.apply_check("d", ST_DECOY)
    return cat, st


def test_selection_rules(tmp_path, guide):
    cat, st = _env(tmp_path)
    sel = select_export_items(cat.entries, st, guide)
    assert [i.label for i in sel.items] == ["A", "E"]       # b fără stream, c dezactivat, d decoy
    assert sel.items[1].tvg_id == ""                         # mod "fără EPG" nu scrie tvg-id
    reasons = dict(sel.skipped)
    assert reasons["B"] == "fără stream" and reasons["C"] == "dezactivat" and "decoy" in reasons["D"]
    only_ok = select_export_items(cat.entries, st, guide, only_ok=True)
    assert [i.label for i in only_ok.items] == ["A"]


def test_epg_warning_for_unknown_id(tmp_path, guide):
    cat, st = _env(tmp_path)
    st.apply_check("d", ST_OK)
    sel = select_export_items(cat.entries, st, guide)
    assert any("Lipsa.ro" in w for w in sel.warnings)


def test_playlist_format_and_header():
    text = build_live_playlist(
        [ExportItem("Digi 24.ro", "DIGI24", "DIGI24", "Stiri", "https://canale-tv.net/", "http://h/s.m3u8")],
        ["https://www.open-epg.com/files/romania1.xml"])
    lines = text.splitlines()
    assert lines[0].startswith('#EXTM3U url-tvg="https://www.open-epg.com/files/romania1.xml"')
    assert 'x-tvg-url="https://www.open-epg.com' in lines[0]
    assert lines[2] == '#EXTINF:-1 tvg-id="Digi 24.ro" tvg-name="DIGI24" group-title="Stiri", DIGI24'
    assert lines[3] == "#EXTVLCOPT:http-referrer=https://canale-tv.net/"
    assert lines[4] == "http://h/s.m3u8"
    no_group = build_live_playlist([ExportItem("", "N", "N", "G", "", "http://h/s.m3u8")], [], include_groups=False)
    assert "group-title" not in no_group and "tvg-id" not in no_group
    assert no_group.startswith("#EXTM3U\n")


def test_playlist_injection_is_neutralised():
    evil = ExportItem('x"\n#EXTINF:-1,HACK', "n\r\nm", "l\nabel", "g\n", "http://r/\n#EXTM3U", "http://h/s.m3u8")
    lines = build_live_playlist([evil]).splitlines()
    # exact o intrare: antet, rând gol, EXTINF, EXTVLCOPT, URL; nicio directivă injectată
    assert len([l for l in lines if l]) == 4
    assert sum(l.startswith("#EXTINF") for l in lines) == 1
    assert sum(l.startswith("#EXTM3U") for l in lines) == 1
    assert sum(l.startswith("#EXTVLCOPT") for l in lines) == 1
    assert lines[-1] == "http://h/s.m3u8"
    assert clean_text('a"b\nc') == "ab c"


def test_selection_rejects_bad_urls(tmp_path, guide):
    cat, st = _env(tmp_path)
    st.records["a"] = StreamRecord(url="http://h/a b.m3u8", status=ST_OK)
    sel = select_export_items(cat.entries, st, guide)
    assert dict(sel.skipped)["A"] == "URL invalid"


def test_vod_playlist():
    text = build_m3u_entries([("Film \"X\"", "Canal", "http://h/v.m3u8", ""), ("gol", "g", "  ", "")])
    assert text.count("#EXTINF") == 1 and "http-referrer=https://tvtun.com/" in text


def test_seed_json_is_valid_and_consistent():
    base = Path(__file__).resolve().parent.parent / "tvtester" / "data"
    cats = json.loads((base / "channels.default.json").read_text(encoding="utf-8"))["entries"]
    streams = json.loads((base / "streams.seed.json").read_text(encoding="utf-8"))["streams"]
    keys = {c["key"] for c in cats}
    assert len(keys) == len(cats)
    assert set(streams) <= keys                      # niciun stream orfan
    assert make_key("HBO 2") == "hbo-2"


# ---------- culori / contrast (ui/theme.py nu depinde de display) ----------

def test_color_helpers():
    from tvtester.ui.theme import contrast_ratio, ensure_contrast, mix, luminance
    assert mix("#000000", "#ffffff", 0.5) == "#808080"
    assert luminance("#ffffff") > luminance("#000000")
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21, rel=0.01)
    # verde închis pe fundal închis nu e lizibil -> se corectează spre prim-plan
    fixed = ensure_contrast("#1a7f37", "#1a1b26", "#c0caf5")
    assert contrast_ratio(fixed, "#1a1b26") >= 3.6 > contrast_ratio("#1a7f37", "#1a1b26")
    # culoare deja lizibilă: neschimbată
    assert ensure_contrast("#00ff88", "#101010", "#ffffff") == "#00ff88"


# ---------- setări editate de mână ----------

def test_settings_load_clamps_and_ignores_bad_types(tmp_path):
    import json
    from tvtester.settings import REFRESH_PARALLEL_MAX, Settings
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"refresh_parallel": 500, "refresh_timeout_s": 1,
                                "export_only_ok": "da", "epg_url": 5, "theme": "nord-dark"}), encoding="utf-8")
    st = Settings.load(path)
    assert st.refresh_parallel == REFRESH_PARALLEL_MAX and st.refresh_timeout_s == 15.0
    assert st.export_only_ok is False and st.epg_url.startswith("https://")   # tip greșit: rămâne implicitul
    assert st.theme == "nord-dark"
    path.write_text("nu e json", encoding="utf-8")
    assert Settings.load(path).refresh_parallel == 2                           # fișier stricat: implicite
    st.refresh_parallel = 3
    st.save(path)
    assert Settings.load(path).refresh_parallel == 3


def test_epg_url_default_is_open_epg_and_legacy_default_migrates(tmp_path):
    from tvtester.config import DEFAULT_EPG_URL, LEGACY_EPG_URLS
    from tvtester.settings import Settings

    assert DEFAULT_EPG_URL == "https://www.open-epg.com/files/romania.xml"
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"epg_url": LEGACY_EPG_URLS[0]}), encoding="utf-8")
    assert Settings.load(path).epg_url == DEFAULT_EPG_URL
    path.write_text(json.dumps({"epg_url": "https://my.example/guide.xml"}), encoding="utf-8")
    assert Settings.load(path).epg_url == "https://my.example/guide.xml"   # alegerea proprie rămâne


def test_playlist_header_lists_the_epg_url():
    from tvtester.export.m3u import build_live_playlist

    header = build_live_playlist([], ["https://www.open-epg.com/files/romania.xml"]).splitlines()[0]
    assert header.startswith("#EXTM3U") and 'url-tvg="https://www.open-epg.com/files/romania.xml"' in header


OPEN_EPG_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<tv><channel id="Antena1.ro"><display-name>Antena 1.ro</display-name></channel>
<channel id="HBO2.ro"><display-name>HBO 2.ro</display-name></channel>
<channel id="HBO.ro"><display-name>HBO.ro</display-name></channel>
<channel id="Acasa TV.ro"><display-name>Acasa TV</display-name></channel>
<channel id="AcasaTV.ro"><display-name>Acasa TV 2</display-name></channel></tv>
"""


def test_export_aligns_spaced_ids_with_the_guide(tmp_path):
    path = tmp_path / "romania.xml"
    path.write_text(OPEN_EPG_XML, encoding="utf-8")
    guide = EpgGuide.from_file(path)
    cat = Catalog(tmp_path / "c.json", tmp_path / "none.json")
    ids = {"a": "Antena 1.ro", "b": " hbo 2.ro ", "c": "HBO.ro", "d": "Necunoscut 1.ro", "e": "Acasa TV.ro"}
    cat.entries = [CatalogEntry(key=k, source_label=k, label=k, tvg_id=v, epg_mode=EPG_MANUAL)
                   for k, v in ids.items()]
    st = StreamStore(tmp_path / "s.json", tmp_path / "none.json")
    for k in ids:
        st.set_found(k, f"http://h/{k}/index.m3u8", "http://r/")

    sel = select_export_items(cat.entries, st, guide)
    got = {i.label: i.tvg_id for i in sel.items}
    assert got == {"a": "Antena1.ro", "b": "HBO2.ro",        # spații / majuscule corectate
                   "c": "HBO.ro",                            # deja exact: neatins
                   "d": "Necunoscut 1.ro",                   # fără potrivire: neschimbat
                   "e": "Acasa TV.ro"}                       # exact are prioritate (există și AcasaTV.ro)
    assert [pair for pair in sel.fixed_ids] == [("Antena 1.ro", "Antena1.ro"), ("hbo 2.ro", "HBO2.ro")]
    assert len(sel.warnings) == 1 and "Necunoscut 1.ro" in sel.warnings[0]
    assert 'tvg-id="Antena1.ro"' in build_live_playlist(sel.items, ["https://www.open-epg.com/files/romania.xml"])
    assert cat.entries[0].tvg_id == "Antena 1.ro"            # catalogul nu se modifică


def test_ambiguous_compact_ids_are_not_guessed(tmp_path):
    path = tmp_path / "g.xml"
    path.write_text('<tv><channel id="A B.ro"/><channel id="AB.ro"/><channel id="a b.ro"/></tv>', encoding="utf-8")
    guide = EpgGuide.from_file(path)
    assert guide.resolve_id("A  B.ro") == ""                 # trei variante: nu alegem
    assert guide.resolve_id("AB.ro") == "AB.ro"


def test_default_catalog_ids_have_no_spaces():
    import json
    from pathlib import Path

    data = json.loads(Path("tvtester/data/channels.default.json").read_text(encoding="utf-8"))
    spaced = [e["tvg_id"] for e in data["entries"] if " " in e["tvg_id"] or e["tvg_id"] != e["tvg_id"].strip()]
    assert spaced == []
    ids = {e["label"]: e["tvg_id"] for e in data["entries"]}
    assert ids["CARTOONITO"] == "Cartoonito.ro" and ids["A1 HD"] == "Antena1.ro"
