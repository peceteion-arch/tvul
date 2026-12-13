"""Teste pentru Pas 22: corectarea gestionării ExtraInfo pending și asocieri.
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

def test_extra_for_hop1_stays_hop1():
    """ExtraInfo pentru hopul 1 rămâne asociat hopului 1 (redirectHasExtraInfo=False)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-b"}})
    assert c._hops["r1"][1]["request"]["referer"] == "http://ref-b"

# ============================================================================
# 2. Redirect hasExtraInfo=False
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

    # Slotul request hop 0 închis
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

    # Slotul request hop 0 închis
    assert c._slots["r1"][0]["closed"] is True

# ============================================================================
# 3. Două redirecturi consecutive
# ============================================================================

def test_two_redirects_with_delayed_extra():
    """Două redirecturi consecutive, cu ExtraInfo întârziat pentru hopurile anterioare."""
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

    # ExtraInfo întârziat pentru hopul 0
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a"}})
    assert c._hops["r1"][0]["request"]["referer"] == "http://ref-a"

# ============================================================================
# 4. Limite Memorie
# ============================================================================

def test_global_pending_limit():
    c = CdpCorrelator(max_global_pending=2)
    c._add_pending("r1", "request", 0, {})
    c._add_pending("r2", "request", 0, {})
    c._add_pending("r3", "request", 0, {}) # Aici r1 ar trebui evacuat

    assert "r1" not in c._pending_extra
    assert "r2" in c._pending_extra
    assert "r3" in c._pending_extra
