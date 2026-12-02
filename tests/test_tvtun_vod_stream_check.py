"""VOD TvTun: un stream rezolvat e verificat HTTP (ca la LIVE), iar verdictul se păstrează corect."""

from __future__ import annotations

from test_tvtun_driver_lifecycle import (  # noqa: F401 - fixture-uri partajate
    WAIT, GatedCheck, clock, driver, instant_checks,
)

from tvtester.catalog.entries import ST_DEAD, ST_OK, ST_UNKNOWN
from tvtester.catalog.tvtun_store import TvTunEntry
from tvtester.models import Kind
from tvtester.recheck import CheckResult
from tvtester.ui import tvtun_driver as td

URL = "https://tvtun.com/canal/?url=filme"


def vod_result(**streams):
    """streams: prog_id -> url ('' = nerezolvat)."""
    return {
        "reason": "", "channel_name": "Filme", "mode": "VOD", "now_title": "", "now_time": "",
        "live_url": "", "live_referer": "",
        "vod": [{"prog_id": pid, "title": f"Film {pid}", "time_str": "20:00", "stream_url": url,
                 "referer": "R" if url else ""} for pid, url in streams.items()],
    }


def run_manual_scan(driver, result):
    entry = driver.store.add(URL)
    driver.scan_now([entry.key])
    driver._start_manual()
    driver.app.scans[-1].set_result(result)
    driver._harvest()
    return entry


def apply_results(driver, count):
    for _ in range(count):
        driver._check_finished(*driver._results.get(timeout=WAIT))


# ---------------- driver ----------------

def test_resolved_vod_stream_is_checked_right_after_the_scan(driver, instant_checks):
    entry = run_manual_scan(driver, vod_result(**{"1": "http://cdn/1.m3u8", "2": ""}))

    apply_results(driver, 1)

    assert instant_checks == ["http://cdn/1.m3u8"], "doar programul cu stream rezolvat se verifică"
    by_id = {i.prog_id: i for i in entry.items}
    assert by_id["1"].status == ST_OK and by_id["1"].last_ok
    assert by_id["2"].status == ST_UNKNOWN
    assert driver.checking == set()


def test_dead_vod_stream_is_reported_not_shown_as_working(driver, monkeypatch):
    monkeypatch.setattr(td, "check_stream", lambda u, r, t: CheckResult(ST_DEAD, "HTTP 404", 1))
    entry = run_manual_scan(driver, vod_result(**{"1": "http://cdn/1.m3u8"}))

    apply_results(driver, 1)

    item = entry.items[0]
    assert (item.status, item.detail) == (ST_DEAD, "HTTP 404")
    warnings = [c for c in driver.app.log_line.call_args_list
                if c.args[0] == Kind.WARNING and "nu merge" in c.args[1] and "HTTP 404" in c.args[1]]
    assert len(warnings) == 1


def test_stream_in_flight_is_tracked_and_not_checked_twice(driver, monkeypatch):
    gate = GatedCheck(monkeypatch)
    entry = run_manual_scan(driver, vod_result(**{"1": "http://cdn/1.m3u8"}))
    assert gate.started.wait(WAIT)
    item = entry.items[0]
    assert f"{entry.key}:1" in driver.checking

    assert driver.check_items(entry, [item]) == 0, "deja în verificare: nu pornește a doua"

    gate.release.set()
    apply_results(driver, 1)
    assert driver.check_items(entry, [item]) == 1, "după terminare se poate re-verifica la cerere"
    apply_results(driver, 1)


def test_check_items_skips_programs_without_stream(driver, instant_checks):
    entry = run_manual_scan(driver, vod_result(**{"1": "", "2": ""}))
    assert driver.check_items(entry, entry.items) == 0
    assert driver._results.empty() and instant_checks == []


# ---------------- store ----------------

def test_new_stream_url_resets_the_old_verdict_same_url_keeps_it():
    entry = TvTunEntry(key="k", url=URL)
    entry.apply_scan(vod_result(**{"1": "http://cdn/A.m3u8"}))
    entry.apply_item_check("1", ST_DEAD, "HTTP 410")

    entry.apply_scan(vod_result(**{"1": "http://cdn/B.m3u8"}))      # token nou = stream nou
    item = entry.items[0]
    assert (item.status, item.detail, item.last_check) == (ST_UNKNOWN, "", "")

    entry.apply_item_check("1", ST_OK, "ok")
    entry.apply_scan(vod_result(**{"1": "http://cdn/B.m3u8"}))      # același stream
    assert entry.items[0].status == ST_OK


def test_rescan_without_stream_keeps_old_stream_and_its_verdict():
    entry = TvTunEntry(key="k", url=URL)
    entry.apply_scan(vod_result(**{"1": "http://cdn/A.m3u8"}))
    entry.apply_item_check("1", ST_DEAD, "HTTP 410")

    entry.apply_scan(vod_result(**{"1": ""}))                        # listă nouă, fără rezolvare
    item = entry.items[0]
    assert item.stream_url == "http://cdn/A.m3u8" and item.status == ST_DEAD
