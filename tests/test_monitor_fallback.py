"""Fallback în monitorizarea automată: browser și futures simulate, fără tkinter sau Chrome."""

import copy
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright.async_api")

from tvtester.catalog.entries import ST_BLOCKED, ST_DEAD, ST_DECOY, ST_ERROR, ST_OK, StreamRecord
from tvtester.catalog.monitor import _iso, _ts
from tvtester.catalog.store import StreamStore
from tvtester.recheck import CheckResult
from tvtester.settings import Settings
from tvtester.ui.monitor_driver import MonitorDriver

T0 = 1_800_000_000.0
OLD = "http://old/live.m3u8"
FOUND = {"url": "http://backup/live.m3u8", "referer": "http://backup/player"}
PAGES = ["http://f1/", "http://f2/"]
FLOW = {"schema_version": 1, "actions": [{"seq": 1, "type": "click"}]}


class Env:
    def __init__(self, tmp_path, fallbacks=PAGES, keys=("a",)):
        self.store = StreamStore(tmp_path / "streams.json")
        for key in keys:
            record = StreamRecord(url=OLD, status=ST_OK, fallback_urls=list(fallbacks))
            for source in record.fallback_sources[1:]:
                source.workflow, source.workflow_version = copy.deepcopy(FLOW), 1
            record.refresh_due = _iso(T0 - 1)
            self.store.records[key] = record
        entries = [SimpleNamespace(key=k, display_name=k, embed_url=f"http://p/{k}", referer="",
                                   enabled=True, recheck_min=0) for k in keys]
        self.captures, self.fallbacks, self.notified, self.saves = [], [], [], 0
        self.manual, self.now = False, T0

        def capture(url, timeout):
            self.captures.append(Future())
            return self.captures[-1]

        def test_fallbacks(key, sources, run_id):
            self.fallbacks.append((key, sources, run_id, Future()))
            return self.fallbacks[-1][3]

        def save():
            self.saves += 1
            self.store.save()

        settings = Settings()
        settings.monitor_enabled = True
        settings.monitor_gap_min_s = settings.monitor_gap_max_s = 30
        quiet = SimpleNamespace(is_quiet=lambda now: False, seconds_left=lambda now: 0, end_label="")
        self.app = SimpleNamespace(
            settings=settings, streams=self.store, browser_state="ready",
            catalog=SimpleNamespace(entries=entries,
                                    get=lambda k: next((e for e in entries if e.key == k), None)),
            browser=SimpleNamespace(capture_stream=capture, test_fallbacks=test_fallbacks),
            quiet_hours=lambda: quiet, safe=lambda fn, *a: fn(*a), save_streams=save,
            notify_stream_changed=lambda key, source=None: self.notified.append(key),
            log_line=lambda *a, **k: None,
            root=SimpleNamespace(after=lambda *a: 1, after_cancel=lambda i: None))
        tab = SimpleNamespace(app=self.app, fallback_dialog=None, refresh_row=lambda k: None,
                              manual_refresh_running=lambda: self.manual,
                              recheck_running=lambda: False)
        self.driver = MonitorDriver(tab)
        self.driver.monitor.clock = lambda: self.now
        self.driver._spawn_checks = self.driver.checking.update      # fără rețea

    record = property(lambda self: self.store.records["a"])
    monitor = property(lambda self: self.driver.monitor)

    def pump(self, advance=0.0):
        self.now += advance
        self.driver._harvest()
        self.driver._schedule_captures()

    def capture(self, url=""):
        self.pump()
        self.captures[-1].set_result({"url": url, "referer": "", "reason": "nimic"})
        self.pump()

    def check(self, status, key="a"):
        self.store.apply_check(key, status, status)     # ca în PlaylistTab._on_check_result
        self.driver.on_check_result(key, CheckResult(status, status, 1))

    def finish(self, found):
        self.fallbacks[-1][3].set_result(found)
        self.pump()


def workflows(env):
    return [(s.id, s.url, s.workflow, s.workflow_version) for s in env.record.fallback_sources]


def assert_recovered(env):
    record = env.record
    assert (record.url, record.referer, record.status) == (FOUND["url"], FOUND["referer"], ST_OK)
    assert (record.attempts, record.giveups, record.errors, record.refresh_due) == (0, 0, 0, "")
    assert _ts(record.next_check) > env.now
    assert not env.monitor.inflight and not env.driver.slots and not env.driver.verifying
    assert env.saves >= 1 and "a" in env.notified


def test_no_url_then_fallback_is_adopted(tmp_path):
    env = Env(tmp_path)
    before = workflows(env)
    env.capture()
    key, sources, _run, _future = env.fallbacks[0]
    assert key == "a" and [s.url for s in sources] == PAGES and sources[1].workflow == FLOW
    assert env.record.url == OLD and env.record.attempts == 1 and env.monitor.consecutive_failures == 0
    env.finish(FOUND)
    assert_recovered(env)
    assert workflows(env) == before


def test_all_fallbacks_fail_counts_one_attempt_and_retries(tmp_path):
    env = Env(tmp_path)
    before = workflows(env)
    env.capture()
    env.finish(None)
    assert env.record.url == OLD and workflows(env) == before
    assert env.record.attempts == 1 and env.monitor.consecutive_failures == 1
    assert 60 <= _ts(env.record.refresh_due) - env.now <= 121
    assert not env.monitor.inflight and len(env.fallbacks) == 1


@pytest.mark.parametrize("status", [ST_DEAD, ST_BLOCKED, ST_DECOY])
def test_captured_url_that_fails_verification_uses_fallback(tmp_path, status):
    env = Env(tmp_path)
    env.capture("http://new/dead.m3u8")
    assert not env.fallbacks
    env.check(status)
    assert len(env.fallbacks) == 1 and env.record.attempts == 1 and env.record.refresh_due == ""
    env.finish(FOUND)
    assert_recovered(env)


def test_failed_fallback_after_verification_applies_normal_retry(tmp_path):
    env = Env(tmp_path)
    env.capture("http://new/dead.m3u8")
    env.check(ST_DEAD)
    env.finish(None)
    assert env.record.url == "http://new/dead.m3u8" and env.record.status == ST_DEAD
    assert env.record.attempts == 1 and env.record.refresh_due
    assert len(env.fallbacks) == 1 and len(env.captures) == 1


def test_network_error_does_not_start_fallback(tmp_path):
    env = Env(tmp_path)
    env.capture("http://new/x.m3u8")
    env.check(ST_ERROR)
    assert not env.fallbacks and env.record.errors == 1


def test_manual_check_result_does_not_start_fallback(tmp_path):
    env = Env(tmp_path)
    env.capture("http://new/x.m3u8")
    env.driver.checking.clear()                 # rezultatul nu vine din verificarea monitorului
    env.check(ST_DEAD)
    assert not env.fallbacks and env.record.refresh_due


def test_without_fallbacks_nothing_changes(tmp_path):
    env = Env(tmp_path, fallbacks=[])
    env.capture()
    assert not env.fallbacks and env.record.attempts == 1 and env.record.refresh_due
    env.pump(200)
    env.captures[-1].set_result({"url": "http://new/x.m3u8", "referer": "", "reason": ""})
    env.pump()
    assert not env.driver.verifying
    env.check(ST_DEAD)
    assert not env.fallbacks


def test_running_fallback_holds_the_only_chrome_slot(tmp_path):
    env = Env(tmp_path, keys=("a", "b"))
    env.capture()
    env.pump(500)
    env.check(ST_DEAD)                          # o verificare întârziată nu schimbă nimic
    assert len(env.captures) == 1 and len(env.fallbacks) == 1 and env.record.attempts == 1
    assert "a" not in env.monitor.due_checks(env.app.catalog.entries, env.store)
    env.finish(None)
    assert len(env.captures) == 1               # pauza dintre capturi curge de la final
    env.pump(31)
    assert len(env.captures) == 2


def test_no_capture_starts_while_a_fallback_channel_is_being_verified(tmp_path):
    env = Env(tmp_path, keys=("a", "b"))
    env.capture("http://new/x.m3u8")
    env.pump(500)
    assert len(env.captures) == 1
    env.check(ST_OK)
    env.pump(31)
    assert len(env.captures) == 2 and not env.fallbacks


@pytest.mark.parametrize("stop", ["stop", "cancel_captures"])
def test_stopping_cancels_the_fallback_and_frees_the_channel(tmp_path, stop):
    env = Env(tmp_path)
    before = workflows(env)
    env.capture()
    getattr(env.driver, stop)()
    assert env.fallbacks[0][3].cancelled()
    assert not env.driver.slots and not env.monitor.inflight and not env.driver.verifying
    assert env.record.attempts == 0 and env.record.refresh_due and workflows(env) == before


def test_manual_test_takes_over_from_the_automatic_one(tmp_path):
    env = Env(tmp_path)
    env.capture()
    run_id = env.fallbacks[0][2]
    assert env.driver.fallback_key(run_id) == "a"
    env.driver.cancel_fallback("a")
    assert env.fallbacks[0][3].cancelled() and env.driver.fallback_key(run_id) is None
    assert not env.monitor.inflight and env.record.attempts == 0


@pytest.mark.parametrize("found", [FOUND, None])
def test_late_result_is_ignored_if_the_stream_changed(tmp_path, found):
    env = Env(tmp_path)
    env.capture()
    env.store.set_found("a", "http://altul/x.m3u8")
    env.finish(found)
    assert env.record.url == "http://altul/x.m3u8" and env.record.attempts == 0
    assert not env.record.refresh_due and not env.monitor.inflight


def test_long_fallback_is_kept_and_a_stuck_one_counts_as_failure(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.capture()
    slot = env.driver.slots["a"]
    slot.started -= 2 * 660                     # în limita pentru 2 surse
    env.pump()
    assert "a" in env.driver.slots and not env.fallbacks[0][3].done()
    slot.started -= 100
    env.pump()
    assert env.fallbacks[0][3].cancelled() and not env.driver.slots and not env.monitor.inflight
    assert env.record.attempts == 1 and env.record.refresh_due      # nu se restituie


@pytest.mark.parametrize("block", ["antibot", "manual", "quiet"])
def test_protections_prevent_the_fallback(tmp_path, block):
    env = Env(tmp_path)
    env.pump()
    reason = "nimic"
    if block == "antibot":
        reason = "anti-bot: challenge"
    elif block == "manual":
        env.manual = True
    else:
        env.monitor._quiet_fn().is_quiet = lambda now: True
    env.captures[0].set_result({"url": "", "reason": reason})
    env.driver._harvest()
    assert not env.fallbacks and env.record.attempts == 1 and env.record.refresh_due
