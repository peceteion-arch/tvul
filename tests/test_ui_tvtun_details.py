"""Tabul TvTun: lista de programe de jos nu pierde selecția utilizatorului la refresh-uri de fundal."""

from test_ui_smoke import _helpers, app, tab  # noqa: F401
from test_ui_smoke import _wait  # noqa: F401
from test_ui_tvtun import LINK, VOD_OK, add_entry, step, tv  # noqa: F401

from tvtester.catalog.tvtun_store import TvTunItem


def _vod_channel(app, tv_tab, fake):
    entry = add_entry(tv_tab, LINK)
    tv_tab.driver.scan_now([entry.key])
    step(app, tv_tab)
    fake.finish(**VOD_OK)
    step(app, tv_tab)
    tv_tab.tree.selection_set(entry.key)
    app._pump()
    return entry


def test_program_selection_survives_background_refresh(app, tv):
    tv_tab, clock, fake, check = tv
    entry = _vod_channel(app, tv_tab, fake)
    tv_tab.items_tree.selection_set(("1", "2"))

    tv_tab.refresh_row(entry.key)      # ce face driverul la pornirea/terminarea oricărei scanări
    tv_tab.refresh_tree()

    assert set(tv_tab.items_tree.selection()) == {"1", "2"}


def test_resolve_uses_programs_chosen_before_a_refresh(app, tv):
    tv_tab, clock, fake, check = tv
    entry = _vod_channel(app, tv_tab, fake)
    tv_tab.items_tree.selection_set(("2",))
    tv_tab.refresh_row(entry.key)

    tv_tab.resolve_selected()
    step(app, tv_tab)

    assert fake.calls[-1]["ids"] == ("2",)


def test_selecting_another_channel_resets_program_selection(app, tv):
    tv_tab, clock, fake, check = tv
    entry = _vod_channel(app, tv_tab, fake)
    other = add_entry(tv_tab, "https://tvtun.com/canal/?url=altul")
    tv_tab.items_tree.selection_set(("1",))

    tv_tab.tree.selection_set(other.key)
    app._pump()
    assert tv_tab.items_tree.selection() == ()
    tv_tab.tree.selection_set(entry.key)
    app._pump()
    assert tv_tab.items_tree.selection() == ()


def test_duplicate_program_ids_do_not_break_the_details_panel(app, tv):
    tv_tab, clock, fake, check = tv
    entry = _vod_channel(app, tv_tab, fake)
    entry.items.append(TvTunItem(prog_id="1", title="Duplicat"))   # ex. tvtun.json editat de mână

    tv_tab.refresh_row(entry.key)                                  # înainte: TclError «Item 1 already exists»

    assert list(tv_tab.items_tree.get_children()) == ["1", "2"]


# ---------- starea streamului VOD + butoanele de copiere / verificare ----------

from tvtester.catalog.entries import ST_DEAD, ST_OK  # noqa: E402
from tvtester.ui.tabs import tvtun as tab_mod  # noqa: E402


def _resolved_channel(app, tv_tab, fake):
    entry = _vod_channel(app, tv_tab, fake)
    resolved = [dict(v, stream_url="https://cdn/vod/2.m3u8", referer="R") if v["prog_id"] == "2" else v
                for v in VOD_OK["vod"]]
    tv_tab.items_tree.selection_set(("2",))
    tv_tab.resolve_selected()
    step(app, tv_tab)
    fake.finish(**dict(VOD_OK, vod=resolved))
    return entry


def _stream_col(tv_tab, prog_id):
    return tv_tab.items_tree.set(prog_id, "stream")


def test_stream_column_shows_verdict_not_just_resolved(app, tv):
    tv_tab, clock, fake, check = tv
    check.update(status=ST_DEAD, detail="HTTP 404")
    entry = _resolved_channel(app, tv_tab, fake)
    step(app, tv_tab)                                    # aplică scanarea, pornește verificarea
    assert tv_tab.driver.checking or entry.items[1].status != "unknown"
    assert _wait(app, lambda: (tv_tab.driver._drain_checks() or True) and entry.items[1].status == ST_DEAD)
    tv_tab.refresh_row(entry.key)

    assert _stream_col(tv_tab, "2") == "✗ mort (HTTP 404)"
    assert _stream_col(tv_tab, "1") == "—"               # nerezolvat


def test_working_stream_shows_alive(app, tv):
    tv_tab, clock, fake, check = tv
    entry = _resolved_channel(app, tv_tab, fake)
    step(app, tv_tab)
    assert _wait(app, lambda: (tv_tab.driver._drain_checks() or True) and entry.items[1].status == ST_OK)
    tv_tab.refresh_row(entry.key)

    assert _stream_col(tv_tab, "2").startswith("✓ viu")


def test_copy_button_copies_selected_vod_stream_url(app, tv, monkeypatch):
    tv_tab, clock, fake, check = tv
    entry = _resolved_channel(app, tv_tab, fake)
    step(app, tv_tab)
    tv_tab.refresh_row(entry.key)
    copied = []
    monkeypatch.setattr(app, "to_clipboard", copied.append)

    tv_tab.items_tree.selection_set(("2",))
    tv_tab.copy_live()

    assert copied == ["https://cdn/vod/2.m3u8"]


def test_copy_button_tells_the_user_when_there_is_nothing_to_copy(app, tv, monkeypatch):
    tv_tab, clock, fake, check = tv
    entry = _vod_channel(app, tv_tab, fake)              # VOD, niciun stream rezolvat
    shown, copied = [], []
    monkeypatch.setattr(tab_mod.messagebox, "showinfo", lambda *a, **k: shown.append(a[1]))
    monkeypatch.setattr(app, "to_clipboard", copied.append)

    tv_tab.items_tree.selection_set(("1",))
    tv_tab.copy_live()
    assert copied == [] and len(shown) == 1 and "VOD" in shown[0]

    live = add_entry(tv_tab, "https://tvtun.com/canal/?url=live1")   # LIVE fără stream detectat
    tv_tab.tree.selection_set(live.key)
    app._pump()
    tv_tab.copy_live()
    assert copied == [] and len(shown) == 2 and "LIVE" in shown[1]


def test_check_selected_streams_on_demand(app, tv, monkeypatch):
    tv_tab, clock, fake, check = tv
    entry = _resolved_channel(app, tv_tab, fake)
    step(app, tv_tab)
    assert _wait(app, lambda: (tv_tab.driver._drain_checks() or True) and entry.items[1].status == ST_OK)
    check.update(status=ST_DEAD, detail="HTTP 403")      # între timp a căzut

    tv_tab.items_tree.selection_set(("2",))
    tv_tab.check_selected()
    assert _wait(app, lambda: (tv_tab.driver._drain_checks() or True) and entry.items[1].status == ST_DEAD)
    assert entry.items[1].detail == "HTTP 403"
