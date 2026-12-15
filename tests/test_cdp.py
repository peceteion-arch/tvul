"""Teste pentru CdpCorrelator: asociere ExtraInfo demonstrabilă și limite de memorie."""

from tvtester.engine.cdp import CdpCorrelator, CdpObserver


# ---------------------------------------------------------------- helpers

def sent(obs, rid, url, redirect_from=None, status=302, rhei=None):
    ev = {"requestId": rid, "request": {"url": url}}
    if redirect_from is not None:
        ev["redirectResponse"] = {"url": redirect_from, "status": status}
        if rhei is not None:
            ev["redirectHasExtraInfo"] = rhei
    obs.on_request_will_be_sent(ev)


def req_extra(obs, rid, referer):
    obs.on_request_extra_info({"requestId": rid, "headers": {"Referer": referer}})


def resp_extra(obs, rid, content_type=None, status=None):
    ev = {"requestId": rid, "headers": {}}
    if content_type:
        ev["headers"]["Content-Type"] = content_type
    if status:
        ev["statusCode"] = status
    obs.on_response_received_extra_info(ev)


def received(obs, rid, url, status=200, has_extra=None):
    ev = {"requestId": rid, "response": {"url": url, "status": status}}
    if has_extra is not None:
        ev["hasExtraInfo"] = has_extra
    obs.on_response_received(ev)


def slot(c, rid, kind, hop):
    found = [s for s in c._slots.get(rid, []) if s["kind"] == kind and s["hop"] == hop]
    assert len(found) == 1, f"{len(found)} sloturi {kind} pentru hop {hop}"
    return found[0]


def referers(c, rid):
    return [h["request"].get("referer", "") for h in c._hops[rid]]


def total_entries(c):
    return (sum(len(p) for p in c._pending_extra.values())
            + sum(len(q) for q in c._extra_request_queue.values())
            + sum(len(q) for q in c._extra_response_queue.values()))


def make():
    c = CdpCorrelator()
    return c, CdpObserver(c)


def two_hops(c, obs, rid="r1"):
    sent(obs, rid, "/a")
    sent(obs, rid, "/b", redirect_from="/a", rhei=True)


# ---------------------------------------------------------------- asociere

def test_request_extra_for_single_hop_is_associated():
    c, obs = make()
    sent(obs, "r1", "/a")
    req_extra(obs, "r1", "ref0")
    assert referers(c, "r1") == ["ref0"]
    assert slot(c, "r1", "request", 0)["event"] is not None


def test_request_extra_before_request_is_associated_to_first_hop():
    c, obs = make()
    req_extra(obs, "r1", "ref0")
    assert "r1" in c._pending_extra
    sent(obs, "r1", "/a")
    assert referers(c, "r1") == ["ref0"]
    assert "r1" not in c._pending_extra


def test_independent_request_ids():
    c, obs = make()
    req_extra(obs, "r1", "ref1")
    req_extra(obs, "r2", "ref2")
    sent(obs, "r2", "/u2")
    sent(obs, "r1", "/u1")
    assert referers(c, "r1") == ["ref1"]
    assert referers(c, "r2") == ["ref2"]


def test_request_extra_for_hop0_after_redirect_is_ambiguous():
    c, obs = make()
    two_hops(c, obs)
    req_extra(obs, "r1", "late")
    assert referers(c, "r1") == ["", ""]
    assert len(c._pending_extra["r1"]) == 1


def test_response_has_extra_info_false_does_not_attribute_late_request_extra():
    c, obs = make()
    two_hops(c, obs)
    req_extra(obs, "r1", "late")
    received(obs, "r1", "/b", has_extra=False)
    assert slot(c, "r1", "request", 0)["closed"] is False
    assert slot(c, "r1", "request", 1)["closed"] is False
    assert referers(c, "r1") == ["", ""]
    assert len(c._pending_extra["r1"]) == 1
    assert c._extra_request_queue["r1"] == [0]


def test_response_extra_for_hop0_after_redirect_waits_for_current_hop():
    c, obs = make()
    two_hops(c, obs)
    resp_extra(obs, "r1", content_type="text/html")
    assert c._hops["r1"][0]["response"]["content_type"] == ""
    assert len(c._pending_extra["r1"]) == 1
    received(obs, "r1", "/b", has_extra=False)
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"
    assert c._hops["r1"][1]["response"]["content_type"] == ""
    assert c.responses["r1"]["content_type"] == ""
    assert "r1" not in c._pending_extra


def test_response_extra_before_redirect_is_kept_until_unambiguous():
    c, obs = make()
    sent(obs, "r1", "/a")
    resp_extra(obs, "r1", content_type="image/png")
    assert len(c._pending_extra["r1"]) == 1
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    assert c._hops["r1"][0]["response"]["content_type"] == ""
    assert len(c._pending_extra["r1"]) == 1
    received(obs, "r1", "/b", has_extra=False)
    assert c._hops["r1"][0]["response"]["content_type"] == "image/png"
    assert "r1" not in c._pending_extra


def test_request_and_response_extra_in_different_order():
    c, obs = make()
    two_hops(c, obs)
    resp_extra(obs, "r1", content_type="text/html")
    req_extra(obs, "r1", "ref0")
    assert referers(c, "r1") == ["", ""]
    received(obs, "r1", "/b", has_extra=False)
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"
    assert referers(c, "r1") == ["", ""]
    assert len(c._pending_extra["r1"]) == 1
    assert c._pending_extra["r1"][0]["kind"] == "request"


def test_no_duplicate_request_waiter_when_hop0_already_has_extra():
    c, obs = make()
    req_extra(obs, "r1", "ref0")
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    assert c._extra_request_queue.get("r1", []) == []
    req_extra(obs, "r1", "ref1")
    assert referers(c, "r1") == ["ref0", "ref1"]


def test_two_consecutive_redirects_are_not_assigned_by_arrival_order():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    sent(obs, "r1", "/c", redirect_from="/b", status=301, rhei=True)
    req_extra(obs, "r1", "ref0")
    req_extra(obs, "r1", "ref1")
    assert referers(c, "r1") == ["", "", ""]
    assert len(c._pending_extra["r1"]) == 2


def test_two_redirects_with_two_closed_hops_leave_one_candidate():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=False)
    sent(obs, "r1", "/c", redirect_from="/b", rhei=False)
    req_extra(obs, "r1", "ref2")
    assert referers(c, "r1") == ["", "", "ref2"]


def test_ambiguous_response_extra_does_not_touch_any_hop():
    c, obs = make()
    two_hops(c, obs)
    received(obs, "r1", "/b", status=200, has_extra=True)
    resp_extra(obs, "r1", content_type="text/plain", status=418)
    assert c._hops["r1"][0]["response"]["status"] == 302
    assert c._hops["r1"][1]["response"]["status"] == 200
    assert c._hops["r1"][0]["response"]["content_type"] == ""
    assert c._hops["r1"][1]["response"]["content_type"] == ""
    assert len(c._pending_extra["r1"]) == 1


def test_stale_waiter_does_not_transfer_event_to_other_slot():
    c, obs = make()
    two_hops(c, obs)
    slot(c, "r1", "request", 0)["closed"] = True
    req_extra(obs, "r1", "ref")
    assert c._extra_request_queue.get("r1", []) == []
    assert referers(c, "r1") == ["", ""]
    assert len(c._pending_extra["r1"]) == 1
    s0 = slot(c, "r1", "request", 0)
    assert s0["lost"] is True and s0["reason"] == "stale"
    assert [s["hop"] for s in c._open_slots("r1", "request")] == [1]

    sent(obs, "r1", "/c", redirect_from="/b", rhei=False)
    assert [s["hop"] for s in c._open_slots("r1", "request")] == [2]
    assert referers(c, "r1") == ["", "", ""]
    assert len(c._pending_extra["r1"]) == 1
    req_extra(obs, "r1", "ref2")
    assert referers(c, "r1") == ["", "", ""]
    assert len(c._pending_extra["r1"]) == 2


def _stale_waiter(kind, how):
    c, obs = make()
    two_hops(c, obs)
    s0 = slot(c, "r1", kind, 0)
    if how == "closed":
        s0["closed"] = True
    elif how == "event":
        s0["event"] = {"headers": {}}
    else:
        c._slots["r1"].remove(s0)
    if kind == "request":
        req_extra(obs, "r1", "late")
    else:
        resp_extra(obs, "r1", content_type="late/type")
    return c, obs


def test_stale_request_waiter_blocks_later_resolution():
    for how in ("closed", "event", "missing"):
        c, obs = _stale_waiter("request", how)
        assert c._extra_request_queue.get("r1", []) == []
        assert len(c._pending_extra["r1"]) == 1
        s0 = slot(c, "r1", "request", 0)
        assert s0["lost"] is True and s0["reason"] == "stale" and s0["closed"] is True
        sent(obs, "r1", "/c", redirect_from="/b", rhei=False)
        assert referers(c, "r1") == ["", "", ""], how
        assert len(c._pending_extra["r1"]) == 1, how
        assert [h["response"]["content_type"] for h in c._hops["r1"]] == ["", "", ""]


def test_stale_response_waiter_blocks_later_resolution():
    for how in ("closed", "event", "missing"):
        c, obs = _stale_waiter("response", how)
        assert c._extra_response_queue.get("r1", []) == []
        assert len(c._pending_extra["r1"]) == 1
        s0 = slot(c, "r1", "response", 0)
        assert s0["lost"] is True and s0["reason"] == "stale" and s0["closed"] is True
        received(obs, "r1", "/b", has_extra=True)
        assert [h["response"]["content_type"] for h in c._hops["r1"]] == ["", ""], how
        assert len(c._pending_extra["r1"]) == 1, how
        resp_extra(obs, "r1", content_type="later/type")
        assert [h["response"]["content_type"] for h in c._hops["r1"]] == ["", ""], how
        assert len(c._pending_extra["r1"]) == 2, how


def test_stale_request_waiter_does_not_block_response_kind():
    c, obs = _stale_waiter("request", "closed")
    received(obs, "r1", "/b", has_extra=False)
    resp_extra(obs, "r1", content_type="text/html")
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"


def test_normal_closure_does_not_block_later_hop_request_extra():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=False)
    assert slot(c, "r1", "request", 0)["closed"] is True
    assert slot(c, "r1", "request", 0)["lost"] is False
    req_extra(obs, "r1", "ref1")
    assert referers(c, "r1") == ["", "ref1"]


def test_normal_response_closure_does_not_block_later_hop_response_extra():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=False)
    received(obs, "r1", "/b", has_extra=True)
    assert slot(c, "r1", "response", 0)["closed"] is True
    assert slot(c, "r1", "response", 0)["lost"] is False
    resp_extra(obs, "r1", content_type="video/mp4")
    assert c._hops["r1"][0]["response"]["content_type"] == ""
    assert c._hops["r1"][1]["response"]["content_type"] == "video/mp4"


def test_response_has_extra_info_false_on_earlier_hop_does_not_block_later_hop():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=False)
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    received(obs, "r1", "/b", has_extra=True)
    assert slot(c, "r1", "response", 0)["closed"] is True
    assert slot(c, "r1", "response", 0)["lost"] is False
    resp_extra(obs, "r1", content_type="video/mp4")
    assert c._hops["r1"][1]["response"]["content_type"] == "video/mp4"
    assert c._hops["r1"][0]["response"]["content_type"] == ""


def test_second_event_does_not_overwrite_associated_slot():
    c, obs = make()
    sent(obs, "r1", "/a")
    req_extra(obs, "r1", "first")
    req_extra(obs, "r1", "second")
    assert referers(c, "r1") == ["first"]
    assert slot(c, "r1", "request", 0)["event"]["headers"]["Referer"] == "first"
    assert len(c._pending_extra["r1"]) == 1


# ---------------------------------------------------------------- sloturi response

def test_response_slot_open_without_event_is_eligible():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=True)
    s = slot(c, "r1", "response", 0)
    assert s["event"] is None and not s["closed"]
    resp_extra(obs, "r1", content_type="video/mp4", status=200)
    assert slot(c, "r1", "response", 0)["event"] is not None
    assert c._hops["r1"][0]["response"]["content_type"] == "video/mp4"


def test_response_slot_with_event_is_not_reused():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=True)
    resp_extra(obs, "r1", content_type="video/mp4")
    resp_extra(obs, "r1", content_type="text/html")
    assert c._hops["r1"][0]["response"]["content_type"] == "video/mp4"
    assert len(c._pending_extra["r1"]) == 1


def test_response_slot_already_closed_not_reopened():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=False)
    assert slot(c, "r1", "response", 0)["closed"] is True

    received(obs, "r1", "/a", has_extra=True)
    assert slot(c, "r1", "response", 0)["closed"] is True

    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    assert slot(c, "r1", "response", 0)["closed"] is True
    assert c._extra_response_queue.get("r1", []) == []


def test_response_has_extra_info_false_closes_only_response_slot():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=False)
    assert slot(c, "r1", "response", 0)["closed"] is True
    assert slot(c, "r1", "request", 0)["closed"] is False
    resp_extra(obs, "r1", content_type="text/html")
    assert c._hops["r1"][0]["response"]["content_type"] == ""
    assert len(c._pending_extra["r1"]) == 1
    req_extra(obs, "r1", "ref0")
    assert referers(c, "r1") == ["ref0"]
    assert slot(c, "r1", "request", 0)["event"] is not None


def test_response_has_extra_info_false_drops_only_response_waiter():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    sent(obs, "r1", "/c", redirect_from="/b", rhei=True)
    received(obs, "r1", "/c", has_extra=False)
    assert c._extra_response_queue["r1"] == [0, 1]
    assert c._extra_request_queue["r1"] == [0, 1]
    assert slot(c, "r1", "response", 2)["closed"] is True
    assert slot(c, "r1", "request", 2)["closed"] is False


def test_response_has_extra_info_false_keeps_associated_events():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=True)
    req_extra(obs, "r1", "ref0")
    resp_extra(obs, "r1", content_type="video/mp4", status=200)
    received(obs, "r1", "/a", has_extra=False)
    assert slot(c, "r1", "request", 0)["event"]["headers"]["Referer"] == "ref0"
    assert slot(c, "r1", "response", 0)["event"]["headers"]["Content-Type"] == "video/mp4"
    assert referers(c, "r1") == ["ref0"]
    assert c._hops["r1"][0]["response"]["content_type"] == "video/mp4"


def test_request_extra_after_response_has_extra_info_false_single_hop():
    c, obs = make()
    sent(obs, "r1", "/a")
    received(obs, "r1", "/a", has_extra=False)
    req_extra(obs, "r1", "ref0")
    assert referers(c, "r1") == ["ref0"]


def test_request_and_response_extra_are_handled_independently():
    c, obs = make()
    two_hops(c, obs)
    req_extra(obs, "r1", "ref")
    resp_extra(obs, "r1", content_type="text/html")
    assert len(c._pending_extra["r1"]) == 2
    received(obs, "r1", "/b", has_extra=False)
    kinds = sorted(p["kind"] for p in c._pending_extra["r1"])
    assert kinds == ["request"]
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"
    assert referers(c, "r1") == ["", ""]


def test_redirect_false_closes_hop_and_keeps_pending_request_extra_unassociated():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    req_extra(obs, "r1", "late")
    sent(obs, "r1", "/c", redirect_from="/b", rhei=False)
    assert slot(c, "r1", "request", 1)["closed"] is True
    assert slot(c, "r1", "response", 1)["closed"] is True
    assert referers(c, "r1") == ["", "", ""]
    assert len(c._pending_extra["r1"]) == 1


def test_redirect_true_keeps_both_slots_open_for_previous_hop():
    c, obs = make()
    two_hops(c, obs)
    assert slot(c, "r1", "request", 0)["closed"] is False
    assert slot(c, "r1", "response", 0)["closed"] is False


def test_ambiguous_pending_stays_unassociated_after_response_closure():
    c, obs = make()
    sent(obs, "r1", "/a")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    sent(obs, "r1", "/c", redirect_from="/b", rhei=True)
    resp_extra(obs, "r1", content_type="a/a")
    resp_extra(obs, "r1", content_type="b/b")
    received(obs, "r1", "/c", has_extra=False)
    assert len(c._pending_extra["r1"]) == 2
    assert [h["response"]["content_type"] for h in c._hops["r1"]] == ["", "", ""]


def test_redirect_with_extra_info_creates_one_slot_and_waiter_per_kind():
    c, obs = make()
    two_hops(c, obs)
    assert slot(c, "r1", "request", 0)["closed"] is False
    assert slot(c, "r1", "response", 0)["closed"] is False
    assert c._extra_request_queue["r1"] == [0]
    assert c._extra_response_queue["r1"] == [0]


def test_redirect_without_extra_info_closes_previous_hop():
    for rhei in (False, None):
        c, obs = make()
        sent(obs, "r1", "/a")
        sent(obs, "r1", "/b", redirect_from="/a", rhei=rhei)
        assert slot(c, "r1", "request", 0)["closed"] is True
        assert slot(c, "r1", "request", 1)["closed"] is False
        assert c._extra_request_queue.get("r1", []) == []
        assert c._extra_response_queue.get("r1", []) == []


def test_redirect_false_keeps_event_already_associated_to_hop0():
    c, obs = make()
    sent(obs, "r1", "/a")
    req_extra(obs, "r1", "ref0")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=False)
    assert referers(c, "r1") == ["ref0", ""]
    assert slot(c, "r1", "request", 0)["event"] is not None


def test_status_and_content_type_applied_to_correct_hop():
    c, obs = make()
    two_hops(c, obs)
    resp_extra(obs, "r1", content_type="text/redirect", status=303)
    received(obs, "r1", "/b", status=200, has_extra=False)
    assert c._hops["r1"][0]["response"]["status"] == 303
    assert c._hops["r1"][0]["response"]["content_type"] == "text/redirect"
    assert c._hops["r1"][1]["response"]["status"] == 200
    assert c._hops["r1"][1]["response"]["content_type"] == ""


def test_final_response_uses_mime_type_field():
    c, obs = make()
    sent(obs, "r1", "/a")
    obs.on_response_received({"requestId": "r1", "hasExtraInfo": False,
                              "response": {"url": "/a", "status": 200,
                                           "mimeType": "application/vnd.apple.mpegurl"}})
    assert c.build_meta("r1")["content_type"] == "application/vnd.apple.mpegurl"


# ---------------------------------------------------------------- limite

def test_per_id_limit_pending():
    c, obs = make()
    c.max_pending_per_rid = 2
    two_hops(c, obs)
    for i in range(5):
        req_extra(obs, "r1", f"ref{i}")
        assert c._rid_total("r1") <= 2
    kept = [p["event"]["headers"]["Referer"] for p in c._pending_extra["r1"]]
    assert kept == ["ref3", "ref4"]
    assert referers(c, "r1") == ["", ""]


def test_per_id_limit_request_and_response_queues():
    c = CdpCorrelator(max_pending_per_rid=2)
    obs = CdpObserver(c)
    sent(obs, "r1", "/0")
    for i in range(1, 5):
        sent(obs, "r1", f"/{i}", redirect_from=f"/{i - 1}", rhei=True)
        assert len(c._extra_request_queue.get("r1", [])) <= 2
        assert len(c._extra_response_queue.get("r1", [])) <= 2
        assert c._rid_total("r1") <= 2
        assert len(c._global_order) == total_entries(c)


def test_per_id_eviction_removes_oldest_across_structures():
    c = CdpCorrelator(max_pending_per_rid=2)
    obs = CdpObserver(c)
    two_hops(c, obs)
    assert c._extra_request_queue["r1"] == [0]
    assert c._extra_response_queue["r1"] == [0]
    sent(obs, "r1", "/c", redirect_from="/b", rhei=True)
    assert c._extra_request_queue.get("r1", []) == [1]
    assert c._extra_response_queue.get("r1", []) == [1]
    assert slot(c, "r1", "request", 0)["closed"] is True
    assert slot(c, "r1", "response", 0)["closed"] is True


def test_evicted_waiter_closes_slot_and_blocks_generic_association():
    c = CdpCorrelator(max_pending_per_rid=1)
    obs = CdpObserver(c)
    two_hops(c, obs)
    s0 = slot(c, "r1", "request", 0)
    assert s0["closed"] is True and s0["lost"] is True
    assert s0["event"] is None
    assert [s["hop"] for s in c._open_slots("r1", "request")] == [1]
    req_extra(obs, "r1", "who-knows")
    assert referers(c, "r1") == ["", ""]
    assert len(c._pending_extra["r1"]) == 1


def test_eviction_does_not_modify_associated_events():
    c = CdpCorrelator(max_pending_per_rid=1)
    obs = CdpObserver(c)
    sent(obs, "r1", "/a")
    req_extra(obs, "r1", "ref0")
    sent(obs, "r1", "/b", redirect_from="/a", rhei=True)
    sent(obs, "r1", "/c", redirect_from="/b", rhei=True)
    assert slot(c, "r1", "request", 0)["event"]["headers"]["Referer"] == "ref0"
    assert referers(c, "r1")[0] == "ref0"
    assert c._rid_total("r1") <= 1


def test_global_limit_after_every_insertion():
    c = CdpCorrelator(max_global_pending=3)
    obs = CdpObserver(c)
    for i in range(6):
        rid = f"r{i}"
        sent(obs, rid, f"/{i}")
        sent(obs, rid, f"/{i}b", redirect_from=f"/{i}", rhei=True)
        assert total_entries(c) <= 3
        assert len(c._global_order) == total_entries(c)
        req_extra(obs, rid, "late")
        assert total_entries(c) <= 3
        assert len(c._global_order) == total_entries(c)
        resp_extra(obs, rid, content_type="x/y")
        assert total_entries(c) <= 3
        assert len(c._global_order) == total_entries(c)


def test_global_eviction_follows_real_insertion_order():
    c = CdpCorrelator(max_global_pending=3)
    obs = CdpObserver(c)
    two_hops(c, obs, "r1")
    sent(obs, "r2", "/x")
    sent(obs, "r2", "/y", redirect_from="/x", rhei=True)
    assert total_entries(c) == 3
    assert c._extra_request_queue.get("r1", []) == []
    assert c._extra_response_queue["r1"] == [0]
    assert c._extra_request_queue["r2"] == [0]
    assert slot(c, "r1", "request", 0)["lost"] is True
    assert slot(c, "r1", "response", 0)["lost"] is False


def test_global_eviction_of_pending_keeps_rest():
    c = CdpCorrelator(max_global_pending=2)
    obs = CdpObserver(c)
    for rid in ("r1", "r2", "r3"):
        resp_extra(obs, rid, content_type="a/b")
    assert total_entries(c) == 2
    assert "r1" not in c._pending_extra
    assert "r2" in c._pending_extra and "r3" in c._pending_extra


# ---------------------------------------------------------------- forget / evict

def test_forget_clears_all_structures():
    c, obs = make()
    two_hops(c, obs)
    req_extra(obs, "r1", "x")
    req_extra(obs, "r1", "y")
    assert c._pending_extra and c._extra_request_queue and c._extra_response_queue
    obs.forget("r1")
    for d in (c.requests, c.responses, c._hops, c._slots, c._pending_extra,
              c._extra_request_queue, c._extra_response_queue, c._seen):
        assert "r1" not in d
    assert c._global_order == []


def test_forget_only_removes_target_rid():
    c, obs = make()
    two_hops(c, obs, "r1")
    two_hops(c, obs, "r2")
    obs.forget("r1")
    assert c._extra_request_queue == {"r2": [0]}
    assert all(e[0] == "r2" for e in c._global_order)
    assert len(c._global_order) == total_entries(c)


def test_evict_forgets_oldest_rid_with_all_structures():
    c = CdpCorrelator(max_requests=2)
    obs = CdpObserver(c)
    two_hops(c, obs, "r1")
    sent(obs, "r2", "/2")
    sent(obs, "r3", "/3")
    assert "r1" not in c.requests
    assert "r1" not in c._slots and "r1" not in c._hops
    assert "r1" not in c._extra_request_queue and "r1" not in c._extra_response_queue
    assert set(c.requests) == {"r2", "r3"}
    assert len(c._global_order) == total_entries(c) == 0


def test_evict_forgets_oldest_pending_only_rid():
    c = CdpCorrelator(max_requests=1)
    obs = CdpObserver(c)
    req_extra(obs, "r1", "x")
    assert "r1" not in c.requests and "r1" in c._pending_extra
    sent(obs, "r2", "/2")
    assert "r1" not in c._pending_extra
    assert "r2" in c.requests
    assert c._global_order == []


def test_early_extra_survives_other_requests_below_limit():
    c, obs = make()
    req_extra(obs, "r1", "ref1")
    sent(obs, "r2", "/2")
    sent(obs, "r1", "/1")
    assert referers(c, "r1") == ["ref1"]
