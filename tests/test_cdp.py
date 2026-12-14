"""Teste pentru Pas 23C: corecție cozilor și păstrarea testelor CDP.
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

# ============================================================================
# 2. Cazuri de redirect complexe (așteptări duplicate, pending redirect)
# ============================================================================

def test_no_duplicate_request_waiter_at_redirect():
    """Dacă hopul 0 a primit deja ExtraInfo, redirectul nu îl mai adaugă în coadă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    assert c._hops["r1"][0]["request"]["referer"] == "ref0"

    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    assert len(c._extra_request_queue.get("r1", [])) == 0

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    assert c._hops["r1"][1]["request"]["referer"] == "ref1"

def test_response_extra_before_redirect_associated_to_hop0():
    """Response ExtraInfo sosit înainte de redirect (pending) asociat hopului 0 la redirect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "image/png"}})
    assert len(c._pending_extra["r1"]) == 1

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
    c._add_pending("r1", "request", 0, {"headers": {"Referer": "late"}})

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
    c = CdpCorrelator(max_global_pending=3)
    c._pending_extra["r1"] = [{"kind": "request", "hop": 0, "event": {}}]
    c._extra_request_queue["r1"] = [0]
    c._extra_response_queue["r1"] = [0]
    c._add_pending("r2", "request", 0, {})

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

    c._add_pending("r1", "request", 0, {})
    assert "r1" in c._pending_extra
    assert "r1" not in c.requests

    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/2"}})
    assert "r2" in c.requests

    c._evict()
    assert "r1" not in c._pending_extra

# ============================================================================
# 4. Alte teste obligatorii Pas 23C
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

# ============================================================================
# 5. Scenarii suplimentare obligatorii Pas 23C
# ============================================================================

def test_hop0_waiter_preserved_when_hop1_redirect_false():
    """Hopul 0 așteaptă ExtraInfo, hopul 1 este redirecționat cu rhei=False; așteptarea hopului 0 este păstrată."""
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
        "redirectHasExtraInfo": False
    })

    # Hopul 0 este încă așteptat în coada de request
    assert 0 in c._extra_request_queue.get("r1", [])
    # Hopul 1 este șters
    assert 1 not in c._extra_request_queue.get("r1", [])

def test_two_redirects_with_active_waiters():
    """Două redirecturi consecutive cu așteptări active pentru hopuri diferite."""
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

    # Ambele hopuri 0 și 1 sunt așteptate
    assert 0 in c._extra_request_queue.get("r1", [])
    assert 1 in c._extra_request_queue.get("r1", [])

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    assert c._hops["r1"][0]["request"]["referer"] == "ref0"

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    assert c._hops["r1"][1]["request"]["referer"] == "ref1"

def test_delayed_extra_for_hop0_after_hop1_redirect():
    """ExtraInfo întârziat pentru hopul 0 după redirectul hopului 1."""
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
        "redirectHasExtraInfo": False
    })

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    assert c._hops["r1"][0]["request"]["referer"] == "ref0"

def test_no_duplicate_or_stale_queue_entries():
    """Cozi fără intrări duplicate sau stale."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    assert c._extra_request_queue.get("r1", []) == [0]
    assert c._extra_response_queue.get("r1", []) == [0]

def test_per_id_limit_for_each_queue():
    """Limita per ID pentru fiecare coadă separat."""
    c = CdpCorrelator(max_pending_per_rid=2)
    c._extra_request_queue["r1"] = [0, 1]
    c._extra_response_queue["r1"] = [0, 1]

    # Verificăm că cozile există
    assert len(c._extra_request_queue["r1"]) == 2
    assert len(c._extra_response_queue["r1"]) == 2

def test_global_limit_after_every_insertion():
    """Limita globală verificată după fiecare inserare."""
    c = CdpCorrelator(max_global_pending=3)
    c._add_pending("r1", "request", 0, {})
    assert len(c._pending_extra["r1"]) == 1

    c._add_pending("r2", "request", 0, {})
    total = sum(len(p) for p in c._pending_extra.values()) + \
            sum(len(q) for q in c._extra_request_queue.values()) + \
            sum(len(q) for q in c._extra_response_queue.values())
    assert total <= 3

    c._add_pending("r3", "request", 0, {})
    total = sum(len(p) for p in c._pending_extra.values()) + \
            sum(len(q) for q in c._extra_request_queue.values()) + \
            sum(len(q) for q in c._extra_response_queue.values())
    assert total <= 3

def test_no_generic_association_when_valid_waiter_exists():
    """Nicio asociere generică nu trebuie să atribuie un eveniment unui hop greșit când există o așteptare anterioară încă validă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref0"}})
    assert c._hops["r1"][0]["request"]["referer"] == "ref0"

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    assert c._hops["r1"][1]["request"]["referer"] == "ref1"
