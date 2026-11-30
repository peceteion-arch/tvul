import pytest
import time
from tvtester.catalog.monitor import Monitor, MonitorPolicy, _iso
from tvtester.catalog.tvtun_store import TvTunEntry, TvTunItem
from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_UNKNOWN

def test_vod_items_checked_independently():
    """Două VOD-uri din același canal pot avea rezultate diferite."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    i2 = TvTunItem(prog_id="2", title="Film 2", stream_url="http://cdn/2.m3u8")
    e.items = [i1, i2]

    # Simulate different results
    e.apply_item_check("1", ST_OK, "bun")
    e.apply_item_check("2", ST_DEAD, "eroare")

    assert i1.status == ST_OK
    assert i2.status == ST_DEAD

def test_vod_check_does_not_affect_entry_status():
    """Verificarea unui VOD nu modifică starea TvTunEntry."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a")
    e.status = "LIVE_OK"
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    e.items = [i1]

    e.apply_item_check("1", ST_OK, "bun")
    assert e.status == "LIVE_OK", "Entry status should not be changed by VOD check"

def test_vod_scheduling_logic():
    """Verifică programarea `next_check` pentru itemele VOD."""
    e = TvTunEntry(key="a", url="https://tvtun.com/canal/?url=a", recheck_min=60, mode="VOD")
    i1 = TvTunItem(prog_id="1", title="Film 1", stream_url="http://cdn/1.m3u8")
    e.items = [i1]

    mon = Monitor(lambda: MonitorPolicy(interval_min=60))
    now = mon.clock()

    # Trigger first check for item — ensure next_check is set so it *becomes* due
    # Since next_check defaults to "", mon.due_vod_items will set it to now + jitter
    # and not return it immediately in the *same* tick.
    # To test immediate due, we set next_check to now.
    i1.next_check = _iso(now)
    due = mon.due_vod_items([e], None)
    assert len(due) == 1
    assert due[0][1].prog_id == "1"

    # After check applied, next_check should be updated
    e.apply_item_check("1", ST_OK, "ok")
    assert i1.next_check != ""
