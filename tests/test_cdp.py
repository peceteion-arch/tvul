"""Teste pentru Pas 23B: corecție asociere ExtraInfo și limite memorie.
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

    # ExtraInfo pentru hopul 0 sosește după redirect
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

# ============================================================================
# 2. Cazuri de redirect complexe (așteptări duplicate, pending redirect)
# ============================================================================

def test_no_duplicate_request_waiter_at_redirect():
    """Dacă hopul 0 a primit deja ExtraInfo, redirectul nu îl mai adaugă în coadă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # 1. ExtraInfo vine înainte de request (pending hop 0)
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    assert c._hops["r1"][0]["request"]["referer"] == "ref0"

    # 2. Redirect cu rhei=True. Deoarece hop 0 are deja ExtraInfo, nu trebuie să fie în coadă.
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    assert len(c._extra_request_queue.get("r1", [])) == 0

    # 3. ExtraInfo pentru hopul 1. Trebuie să fie asociat hopului 1 direct.
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    assert c._hops["r1"][1]["request"]["referer"] == "ref1"

def test_response_extra_before_redirect_associated_to_hop0():
    """Response ExtraInfo sosit înainte de redirect (pending) asociat hopului 0 la redirect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    # ExtraInfo vine înainte de anunțul de redirect
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "image/png"}})
    assert len(c._pending_extra["r1"]) == 1

    # Redirect sosește. Slotul response hop 0 este creat și pending-ul consumat.
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    assert c._hops["r1"][0]["response"]["content_type"] == "image/png"
    assert "r1" not in c._pending_extra or len(c._pending_extra["r1"]) == 0

def test_redirect_has_extrainfo_false_clears_hop0_pending():
    """redirectHasExtraInfo=False trebuie să curețe pending-ul hopului anterior."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    # Pending pentru hop 0 (care nu a primit încă requestWillBeSent)
    c._add_pending("r1", "request", 0, {"headers": {"Referer": "late"}})

    # Redirect cu rhei=False -> șterge pending-ul hopului 0 (nu mai poate fi asociat demonstrabil)
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": False
    })
    assert "r1" not in c._pending_extra or len(c._pending_extra["r1"]) == 0

# ============================================================================
# 3. Limite Memorie
# ============================================================================

def test_global_limit_evicts_individual_entries():
    """Evacuare individuală, deterministă, când limita globală e depășită."""
    c = CdpCorrelator(max_global_pending=2)
    c._pending_extra["r1"] = [{"kind": "request", "hop": 0, "event": {}}]
    c._extra_request_queue["r1"] = [0]
    c._extra_response_queue["r1"] = [0]
    # Total inițial: 3. Limita e 2. _add_pending ar trebui să evicheze 1.
    c._add_pending("r2", "request", 0, {})

    # Ar trebui să avem maxim 3 elemente în total acum (limita + 1 inserat)
    total = sum(len(p) for p in c._pending_extra.values()) + \
            sum(len(q) for q in c._extra_request_queue.values()) + \
            sum(len(q) for q in c._extra_response_queue.values())
    assert total <= 3

def test_per_id_limits():
    c = CdpCorrelator(max_pending_per_rid=2)
    for i in range(5):
        c._add_pending("r1", "request", 0, {"i": i})
    assert len(c._pending_extra["r1"]) == 2
    assert c._pending_extra["r1"][-1]["event"]["i"] == 4

def test_evict_pending_only_id():
    """_evict() curăță ID-urile cu doar pending/cozi, fără cerere asociată."""
    c = CdpCorrelator(max_requests=1)
    obs = CdpObserver(c)

    # r1 are doar pending (nu are cerere asociată încă)
    c._add_pending("r1", "request", 0, {})
    assert "r1" in c._pending_extra
    assert "r1" not in c.requests

    # r2 primește request, devine în self.requests
    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/2"}})
    assert "r2" in c.requests

    # _evict() trebuie să curețe r1 (ID orfan, doar pending, nu e în requests)
    # La momentul apelului, r1 este orfan.
    c._evict()
    assert "r1" not in c._pending_extra

# ============================================================================
# 4. Alte teste obligatorii Pas 23B
# ============================================================================

def test_two_redirects_sequential_extra():
    """Două redirecturi consecutive și ExtraInfo pentru fiecare hop."""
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

    # ExtraInfo sosite în ordine pentru hop 0, 1, 2
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref2"}})

    assert c._hops["r1"][0]["request"]["referer"] == "ref0"
    assert c._hops["r1"][1]["request"]["referer"] == "ref1"
    assert c._hops["r1"][2]["request"]["referer"] == "ref2"

def test_forget_clears_pending_only_id():
    """forget() funcționează și pentru ID-uri care au doar pending/cozi."""
    c = CdpCorrelator()
    c._add_pending("r1", "request", 0, {})
    c._extra_request_queue["r1"] = [0]
    c.forget("r1")
    assert "r1" not in c._pending_extra
    assert "r1" not in c._extra_request_queue
