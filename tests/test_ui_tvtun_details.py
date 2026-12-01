"""Tabul TvTun: lista de programe de jos nu pierde selecția utilizatorului la refresh-uri de fundal."""

from test_ui_smoke import _helpers, app, tab  # noqa: F401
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
