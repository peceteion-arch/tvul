"""Workflow-uri deteriorate sau incompatibile, URL schimbat, navigări și iframe-uri confundabile."""

import asyncio

import pytest

pytest.importorskip("playwright.async_api")

from test_workflow_replay import (PAGES, chromium, click, flow, loc, replay, site, media,  # noqa: F401
                                  step)

from tvtester.catalog.entries import FallbackSource, StreamRecord
from tvtester.catalog.store import StreamStore
from tvtester.catalog.workflow import click_count
from tvtester.engine import recorder, workflow_replayer as wr

URL = "http://site.test/pagina?id=7&token=abc"


def good(url=URL):
    return {**flow(click(1, [loc("id", "play")])), "initial_url": recorder.sanitize_url(url)}


def saved(tmp_path, raw):
    record = StreamRecord.from_dict({"url": "u", "fallback_sources": [raw]})
    store = StreamStore(tmp_path / "streams.json", seed_path=tmp_path / "none.json")
    store.records["a"] = record
    store.save()
    loaded = StreamStore(tmp_path / "streams.json", seed_path=tmp_path / "none.json")
    loaded.load()
    return record.fallback_sources[0], loaded.records["a"].fallback_sources[0]


@pytest.mark.parametrize("extra", [{}, {"workflow": None}])
def test_absent_or_null_workflow_means_generic_flow(tmp_path, extra):
    first, again = saved(tmp_path, {"url": URL, **extra})
    assert first.workflow is None and again == first


@pytest.mark.parametrize("broken", ["stricat", [], [1], 0, False, "", {}, {"actions": 5}])
def test_broken_workflow_is_kept_and_reported(tmp_path, broken):
    first, again = saved(tmp_path, {"url": URL, "id": "6f1c1f0e-1111-4222-8333-944455556666",
                                    "workflow": broken, "workflow_version": 2})
    assert again == first and again.workflow == broken and type(again.workflow) is type(broken)
    assert again.id == "6f1c1f0e-1111-4222-8333-944455556666" and again.url == URL
    assert wr.source_problem(again)
    assert click_count(again.workflow) == 0


@pytest.mark.parametrize("version", [None, 0, -1, "x", True])
def test_missing_or_invalid_workflow_version(tmp_path, version):
    source, _ = saved(tmp_path, {"url": URL, "workflow": good(), "workflow_version": version})
    assert "workflow_version" in wr.source_problem(source)


@pytest.mark.parametrize("version", [None, "1", 1.0, True, 0, 2])
def test_missing_invalid_or_unsupported_schema_version(version):
    source = FallbackSource(url=URL, workflow={**good(), "schema_version": version},
                            workflow_version=1)
    assert "schema_version" in wr.source_problem(source)


def test_rerecorded_source_stays_compatible(tmp_path):
    """`workflow_version` numără înregistrările: 2 sau 9 nu înseamnă altă schemă."""
    assert wr.source_problem(FallbackSource(url=URL, workflow=good(), workflow_version=9)) == ""


@pytest.mark.parametrize("new", [URL.replace("abc", "def"), URL.replace("id=7", "id=8"),
                                 "http://altul.test/"])
def test_changed_url_blocks_the_old_workflow(new):
    source = FallbackSource(url=URL, workflow=good(), workflow_version=1)
    identity = source.id
    assert wr.change_url(source, new)
    assert source.id == identity and source.workflow == good() and "URL" in wr.source_problem(source)
    again = FallbackSource.from_dict(vars(source))
    assert "URL" in wr.source_problem(again)                  # rămâne blocat după salvare
    assert not wr.change_url(again, URL)                      # revenirea la URL-ul înregistrat


def test_unchanged_url_keeps_the_workflow_usable():
    source = FallbackSource(url=URL, workflow=good(), workflow_version=1)
    assert not wr.change_url(source, URL) and wr.source_problem(source) == ""


def test_old_record_whose_url_was_already_edited_is_detected():
    source = FallbackSource(url="http://altul.test/", workflow=good(), workflow_version=1)
    assert "URL" in wr.source_problem(source)
    assert wr.change_url(source, "http://al-treilea.test/")


def test_new_recording_binds_the_current_url(tmp_path):
    store = StreamStore(tmp_path / "streams.json")
    store.records["a"] = StreamRecord(url="u", fallback_urls=[URL])
    source = store.records["a"].fallback_sources[0]
    assert store.set_workflow("a", source.id, good())
    assert source.workflow_url == URL and wr.source_problem(source) == ""


def nav(seq, kind, url, after, chain=None):
    return {"seq": seq, "type": kind, "after_seq": after, "frame": {"url": url, "chain": chain}}


@pytest.mark.parametrize("after", [None, "1", 0, 2, 7, -1])
def test_after_seq_must_point_to_the_preceding_click(after):
    workflow = flow(click(1, [loc("id", "a")]), nav(2, "frame_navigate", "http://x/f", after,
                                                    [step("http://x/f")]))
    assert "after_seq" in wr.check_workflow(workflow)


def test_load_navigation_without_click_is_allowed():
    workflow = flow(nav(1, "navigate", "http://x/", 0), click(2, [loc("id", "a")]))
    assert wr.check_workflow(workflow) == ""


def two_boxes(site, clicked):
    """Butonul navighează iframe-ul `clicked`; workflow-ul așteaptă navigarea în `#a`."""
    PAGES["boxes"] = ("""<button id=go onclick="document.getElementById('%s').src='/second'">x
</button><iframe id=a src="/blank"></iframe><iframe id=b src="/dead"></iframe>""" % clicked)
    chain = [step(f"{site.base}/second", loc("id", "a"))]
    return flow(click(1, [loc("id", "go")]),
                nav(2, "frame_navigate", f"{site.base}/second", 1, chain))


def test_frame_navigation_in_the_recorded_iframe_succeeds(site):
    assert replay(site, "boxes", two_boxes(site, "a")).ok


def test_frame_navigation_in_another_iframe_does_not_count(site):
    result = replay(site, "boxes", two_boxes(site, "b"))
    assert result.status == wr.TIMEOUT and "iframe" in result.detail


def test_missing_frame_navigation_fails_even_as_last_action(site):
    workflow = flow(click(1, [loc("id", "a")]),
                    nav(2, "frame_navigate", f"{site.base}/second", 1,
                        [step(f"{site.base}/second")]))
    assert replay(site, "order", workflow).status == wr.TIMEOUT


def test_page_navigation_is_not_confirmed_by_an_iframe(site):
    PAGES["boxes"] = two_boxes_page = ("""<button id=go onclick="a.src='/second'">x</button>
<iframe id=a src="/blank"></iframe>""")
    workflow = flow(click(1, [loc("id", "go")]), nav(2, "navigate", f"{site.base}/second", 1))
    assert two_boxes_page and replay(site, "boxes", workflow).status == wr.TIMEOUT


def frames(site, html, name, recorded):
    PAGES[name] = html
    return replay(site, name, flow(click(1, [loc("id", "play")], [recorded])))


BOXES = '<iframe id=one src="/leaf?n=1"></iframe><iframe id=two src="/leaf?n=2"></iframe>'


def test_similar_urls_the_exact_one_is_chosen(site):
    assert frames(site, BOXES, "similar", step(f"{site.base}/leaf?n=2")).ok
    assert site.hits == ["leaf"]


def test_similar_url_alone_is_not_enough(site):
    html = '<div><iframe src="/leaf?n=2"></iframe></div>'
    result = frames(site, html, "lonely", step(f"{site.base}/leaf?n=1",
                                                loc("css", "div > iframe", structural=True)))
    assert not result.ok and "neconfirmat" in result.detail and site.hits == []


@pytest.mark.parametrize("locator", [loc("id", "box"),
                                     loc("css", "#wrap > iframe", structural=True)])
def test_changed_url_is_accepted_with_a_stable_locator(site, locator):
    html = '<div id=wrap><iframe id=box src="/leaf?n=2"></iframe></div>'
    assert frames(site, html, "changed", step(f"{site.base}/leaf?n=1", locator)).ok


def test_same_url_twice_is_resolved_by_locator(site):
    html = '<iframe src="/leaf"></iframe><iframe id=box src="/leaf"></iframe>'
    assert frames(site, html, "bylocator", step(f"{site.base}/leaf", loc("id", "box"))).ok
    assert site.hits == ["leaf"]


def test_frame_that_no_longer_exists(site):
    result = frames(site, "<p>gol</p>", "gone", step(f"{site.base}/leaf", loc("id", "box")))
    assert result.status == wr.TIMEOUT and "frame negăsit" in result.detail


class _Page:
    def __init__(self, failures):
        self.failures, self.calls = failures, 0

    async def goto(self, url):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("is interrupted by another navigation")


@pytest.mark.parametrize("failures,warnings", [(3, 0), (99, 1)])
def test_leaving_the_error_page_waits_between_attempts(monkeypatch, failures, warnings):
    pauses, emitted = [], []

    async def sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(recorder.asyncio, "sleep", sleep)
    mixin, page = recorder.RecorderMixin(), _Page(failures)
    mixin._emit = lambda kind, message: emitted.append(message)
    asyncio.run(mixin._leave_error_page(page))
    assert page.calls == min(failures + 1, recorder._LEAVE_ATTEMPTS)
    assert len(pauses) == min(failures, recorder._LEAVE_ATTEMPTS) and len(emitted) == warnings
