"""Teste pentru Pas 21: corectarea gestionării ExtraInfo pending și asocieri.

Semantica CDP implementată:
  - Asocierea ExtraInfo este demonstrabilă DOAR dacă există un singur slot eligibil.
  - pending-ul este limitat și curățat periodic.
  - hasExtraInfo=False închide asocierea pentru răspunsuri.
  - requestWillBeSentExtraInfo sosit înainte de requestWillBeSent este asociat corect.
  - Izolare strictă între hopuri la redirect.
"""

import pytest
from tvtester.engine.cdp import CdpCorrelator, CdpObserver

# ============================================================================
# 1. Asociere ExtraInfo înainte de evenimentul principal (Pending)
# ============================================================================

def test_request_extra_before_request():
    """requestWillBeSentExtraInfo sosit înaintea requestWillBeSent."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # 1. ExtraInfo sosește primul pentru un requestId nou (hop 0)
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref1"}})
    assert len(c._pending_extra["r1"]) == 1
    assert c._pending_extra["r1"][0]["hop"] == 0

    # 2. requestWillBeSent sosește
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u1"}})

    # Verificăm asocierea
    assert c._hops["r1"][0]["request"]["referer"] == "http://ref1"
    assert len(c._pending_extra["r1"]) == 0
    assert c._slots["r1"][0]["event"] is not None

def test_response_extra_before_response():
    """responseReceivedExtraInfo sosit înaintea responseReceived (cu hasExtraInfo=True)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # 1. Request
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u1"}})

    # 2. Response ExtraInfo sosește înainte de responseReceived (hop 0)
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "text/html"}, "statusCode": 201})
    assert len(c._pending_extra["r1"]) == 1
    assert c._pending_extra["r1"][0]["hop"] == 0

    # 3. responseReceived sosește
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://u1", "status": 200, "headers": {"Content-Type": "image/gif"}},
        "hasExtraInfo": True
    })

    # Verificăm asocierea: status de la ExtraInfo (201), CT de la responseReceived (image/gif)
    assert c._hops["r1"][0]["response"]["status"] == 201
    assert c._hops["r1"][0]["response"]["content_type"] == "image/gif"
    assert len(c._pending_extra["r1"]) == 0

# ============================================================================
# 2. Ambiguitate și hasExtraInfo=False
# ============================================================================

def test_ambiguous_no_association():
    """Dacă există mai multe sloturi eligibile, nu asociem."""
    c = CdpCorrelator()
    # Mock: două sloturi deschise pentru același tip
    c._slots["r1"] = [
        {"kind": "request", "hop": 0, "event": None, "closed": False},
        {"kind": "request", "hop": 1, "event": None, "closed": False}
    ]

    obs = CdpObserver(c)
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ambig"}})

    # Trebuie să rămână pending cu label de ambiguitate (-1)
    assert len(c._pending_extra["r1"]) == 1
    assert c._pending_extra["r1"][0]["hop"] == -1
    assert c._slots["r1"][0]["event"] is None
    assert c._slots["r1"][1]["event"] is None

def test_has_extrainfo_false_clears_pending():
    """hasExtraInfo=False trebuie să curețe pending response pentru acel hop."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u"}})
    # Adăugăm manual un pending de response
    c._add_pending("r1", "response", 0, {"statusCode": 200})

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://u", "status": 200},
        "hasExtraInfo": False
    })

    assert len(c._pending_extra["r1"]) == 0
    assert c._slots["r1"][-1]["closed"] is True

# ============================================================================
# 3. Redirect și Izolare
# ============================================================================

def test_redirect_isolation():
    """Metadatele ExtraInfo sunt izolate strict pe hopuri."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # 1. Hop 0
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-a"}})

    # 2. Hop 1 (Redirect)
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # Verificăm că hop 0 are metadatele, dar hop 1 (starea curentă) nu le-a moștenit încă
    assert c._hops["r1"][0]["request"]["referer"] == "http://ref-a"
    assert c.requests["r1"]["referer"] == ""

    # 3. ExtraInfo pentru hop 1
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-b"}})
    assert c._hops["r1"][1]["request"]["referer"] == "http://ref-b"
    assert c.requests["r1"]["referer"] == "http://ref-b"

def test_two_redirects():
    """Două redirecturi succesive: /a -> /b -> /c."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/b"},
        "redirectResponse": {"url": "/a", "status": 302},
        "redirectHasExtraInfo": False
    })
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "/c"},
        "redirectResponse": {"url": "/b", "status": 301},
        "redirectHasExtraInfo": True
    })

    assert len(c._hops["r1"]) == 3
    assert c._hops["r1"][0]["response"]["status"] == 302
    assert c._hops["r1"][1]["response"]["status"] == 301
    assert c._hops["r1"][2]["response"]["status"] == 0 # încă n-a primit responseReceived

# ============================================================================
# 4. Curățare și limite
# ============================================================================

def test_pending_limit():
    """Limitarea numărului de evenimente pending per requestId."""
    c = CdpCorrelator(max_pending_per_rid=3)
    for i in range(10):
        c._add_pending("r1", "request", 0, {"val": i})

    assert len(c._pending_extra["r1"]) == 3
    # FIFO: ultimele 3 rămân (7, 8, 9)
    assert c._pending_extra["r1"][-1]["event"]["val"] == 9

def test_forget_and_evict():
    """forget() și _evict() curăță și pending-ul."""
    c = CdpCorrelator(max_requests=1)
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/1"}})
    c._add_pending("r1", "request", 0, {})

    # Evict r1 prin r2
    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/2"}})
    assert "r1" not in c.requests
    assert "r1" not in c._pending_extra

    # Manual forget
    obs.on_request_will_be_sent({"requestId": "r3", "request": {"url": "/3"}})
    c._add_pending("r3", "request", 0, {})
    obs.forget("r3")
    assert "r3" not in c._pending_extra

# ============================================================================
# 5. Integritate Metadate
# ============================================================================

def test_content_type_source():
    """Content-Type trebuie să provină din răspuns, statusCode din ExtraInfo."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/u"}})
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "/u", "status": 200, "headers": {"Content-Type": "image/png"}},
        "hasExtraInfo": True
    })

    # ExtraInfo vine cu alt status și alt CT (poate fi cel de transport)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "binary/octet-stream"},
        "statusCode": 201
    })

    # status 201 de la ExtraInfo trebuie să suprascrie 200.
    # content_type de la ExtraInfo NU trebuie să fie aplicat (conform pas 21).
    assert c.responses["r1"]["status"] == 201
    assert c.responses["r1"]["content_type"] == "image/png"

def test_independent_request_ids():
    """Două requestId-uri diferite nu își amestecă evenimentele pending."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "ref1"}})
    obs.on_request_extra_info({"requestId": "r2", "headers": {"Referer": "ref2"}})

    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "/u2"}})
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/u1"}})

    assert c._hops["r1"][0]["request"]["referer"] == "ref1"
    assert c._hops["r2"][0]["request"]["referer"] == "ref2"
