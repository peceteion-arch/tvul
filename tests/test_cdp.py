"""Teste pentru Pas 23: corectarea definitivă a corelării CDP ExtraInfo.

Semantica CDP implementată:
  - redirectHasExtraInfo=True păstrează sloturile de request/răspuns ale hopului anterior.
  - redirectHasExtraInfo=False sau indicatorul absent închide sloturile anterioare.
  - Content-Type provine din răspuns sau din ExtraInfo asociate răspunsului corect.
  - Cozi separate pentru request și response ExtraInfo (nu se consumă între ele).
  - pending limitat per rid și global, inclusiv cozile de asociere.
"""

import pytest
from tvtester.engine.cdp import CdpCorrelator, CdpObserver

# ============================================================================
# 1. Asociere ExtraInfo pentru hopuri anterioare (redirectHasExtraInfo=True)
# ============================================================================

def test_request_extra_for_hop0_after_redirect():
    """requestWillBeSentExtraInfo pentru hopul 0 sosește după redirect și este asociat hopului 0."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a-late"}})
    assert c._hops["r1"][0]["request"]["referer"] == "http://ref-a-late"

def test_response_extra_for_hop0_after_redirect():
    """responseReceivedExtraInfo pentru hopul 0 sosește după redirect și este asociat hopului 0."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "text/html"}})
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"
    assert c.responses["r1"]["content_type"] == ""

def test_request_and_response_extra_in_different_order():
    """Request și response ExtraInfo sosite în ordine diferită, asociate corect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # Response ExtraInfo înainte de Request ExtraInfo
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "image/png"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a"}})

    assert c._hops["r1"][0]["response"]["content_type"] == "image/png"
    assert c._hops["r1"][0]["request"]["referer"] == "http://ref-a"

# ============================================================================
# 2. Redirect hasExtraInfo=False / indicator absent
# ============================================================================

def test_redirect_has_extrainfo_false_closes_slots():
    """Redirect cu redirectHasExtraInfo=False -> sloturile anterior se închid."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    assert c._slots["r1"][0]["kind"] == "request" and c._slots["r1"][0]["closed"] is True

def test_missing_redirect_has_extrainfo_no_wrong_association():
    """Indicator redirectHasExtraInfo absent — fără asociere incorectă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302}
    })

    assert c._slots["r1"][0]["closed"] is True

def test_has_extrainfo_false_removes_response_pending():
    """hasExtraInfo=False elimină așteptarea de response pentru acel hop."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    c._add_pending("r1", "response", 0, {"statusCode": 200})

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "/a", "status": 200},
        "hasExtraInfo": False
    })

    assert "r1" not in c._pending_extra or all(p["kind"] != "response" for p in c._pending_extra.get("r1", []))

# ============================================================================
# 3. Două redirecturi consecutive
# ============================================================================

def test_two_redirects_with_delayed_extra():
    """Două redirecturi consecutive, cu ExtraInfo pentru hopurile anterioare."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/c"},
        "redirectResponse": {"url": "/b", "status": 301},
        "redirectHasExtraInfo": True
    })

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-b"}})

    assert c._hops["r1"][0]["request"]["referer"] == "http://ref-a"
    assert c._hops["r1"][1]["request"]["referer"] == "http://ref-b"

# ============================================================================
# 4. Separare cozi request/response
# ============================================================================

def test_request_extra_does_not_consume_response_waiter():
    """Request ExtraInfo nu poate consuma o așteptare de response și invers."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # Request ExtraInfo va consuma waiter-ul de request (hop 0)
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a"}})

    # Response ExtraInfo trebuie să rămâne pentru waiter-ul de response (hop 0)
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "text/html"}})
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"

# ============================================================================
# 5. Izolare între request ID-uri
# ============================================================================

def test_independent_request_ids():
    """Două requestId-uri diferite nu își amestecă evenimentele."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    obs.on_request_extra_info({"requestId": "r2", "headers": {"Referer": "ref2"}})

    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/u2"}})
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/u1"}})

    assert c._hops["r1"][0]["request"]["referer"] == "ref1"
    assert c._hops["r2"][0]["request"]["referer"] == "ref2"

# ============================================================================
# 6. Content-Type și status din response ExtraInfo
# ============================================================================

def test_content_type_and_status_from_response_extra():
    """Content-Type și status din response ExtraInfo aplicate numai răspunsului corect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/u"}})
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "/u", "status": 200, "headers": {"Content-Type": "image/png"}},
        "hasExtraInfo": True
    })

    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "binary/octet-stream"},
        "statusCode": 201
    })

    assert c.responses["r1"]["status"] == 201
    assert c.responses["r1"]["content_type"] == "binary/octet-stream"

# ============================================================================
# 7. Limite memorie
# ============================================================================

def test_pending_limit_per_rid():
    c = CdpCorrelator(max_pending_per_rid=3)
    for i in range(10):
        c._add_pending("r1", "request", 0, {"val": i})

    assert len(c._pending_extra["r1"]) == 3
    assert c._pending_extra["r1"][-1]["event"]["val"] == 9

def test_global_pending_limit_includes_queues():
    c = CdpCorrelator(max_global_pending=2)
    c._add_pending("r1", "request", 0, {})
    c._add_pending("r2", "request", 0, {})
    c._add_pending("r3", "request", 0, {}) # r1 ar trebui evacuat

    assert "r1" not in c._pending_extra
    assert "r2" in c._pending_extra
    assert "r3" in c._pending_extra

def test_global_pending_limit_includes_extra_queues():
    """Cozi de asociere contorizate în limita globală de memorie."""
    c = CdpCorrelator(max_global_pending=1)
    c._extra_request_queue["r1"] = [0] # un waiter de request
    c._add_pending("r2", "request", 0, {}) # ar trebui evacuat r1 din coadă

    assert "r1" not in c._extra_request_queue
    assert "r2" in c._pending_extra

# ============================================================================
# 8. forget și _evict curăță toate structurile
# ============================================================================

def test_forget_clears_all_structures():
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    c._pending_extra["r1"] = [{"kind": "request", "hop": 0, "event": {}}]
    c._extra_request_queue["r1"] = [0]
    c._extra_response_queue["r1"] = [0]

    obs.forget("r1")

    assert "r1" not in c.requests
    assert "r1" not in c.responses
    assert "r1" not in c._hops
    assert "r1" not in c._slots
    assert "r1" not in c._pending_extra
    assert "r1" not in c._extra_request_queue
    assert "r1" not in c._extra_response_queue

def test_evict_clears_all_structures():
    c = CdpCorrelator(max_requests=1)
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/1"}})
    c._pending_extra["r1"] = [{"kind": "request", "hop": 0, "event": {}}]
    c._extra_request_queue["r1"] = [0]

    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/2"}})

    assert "r1" not in c.requests
    assert "r1" not in c._pending_extra
    assert "r1" not in c._extra_request_queue
