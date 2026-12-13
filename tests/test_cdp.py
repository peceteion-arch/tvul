"""Teste pentru Pas 20: corectarea asocierii CDP ExtraInfo la redirecturi.

Semantica CDP implementată (conform pas20.txt):
  - Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează același
    `requestId`. `redirectResponse` aparține HOPULUI ANTERIOR.
  - Fiecare hop are propriul slot `request`, creat o singură dată.
  - `redirectHasExtraInfo` se referă la hopul anterior: `True` păstrează deschis
    slotul `request` anterior; `False`/lipsa îl închide.
  - Slotul `response` pentru redirect e asociat hopului anterior și e creat
    DOAR dacă `redirectHasExtraInfo=True`.
  - `hasExtraInfo` din `responseReceived` guvernează dacă răspunsul respectiv
    primește `responseReceivedExtraInfo`.
  - Un eveniment `pending` se consumă DOAR dacă există o asociere demonstrabilă.
  - ExtraInfo pentru un hop anterior NU modifică starea hopului curent.
  - Izolarea Referer, status și Content-Type.
"""

import asyncio
import functools
import pytest
from typing import Any

from tvtester.engine.cdp import CdpCorrelator, CdpObserver


def run_async(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        return asyncio.run(f(*args, **kwargs))
    return wrapper


class _FakeSession:
    def __init__(self):
        self.handlers = {}
        self.detached = False
        self.enabled_domains = set()

    def on(self, n, c): self.handlers.setdefault(n, []).append(c)
    def remove_listener(self, n, c):
        if n in self.handlers and c in self.handlers[n]:
            self.handlers[n].remove(c)
    async def send(self, m):
        if "enable" in m: self.enabled_domains.add(m.split(".")[0])
        if "disable" in m: self.enabled_domains.discard(m.split(".")[0])
        if m == "detach": self.detached = True
    async def detach(self): self.detached = True


class _FakeContext:
    def __init__(self, session=None): self.session = session
    async def new_cdp_session(self, page): return self.session


# ============================================================================
# 1. Cerere inițială fără redirect
# ============================================================================

def test_initial_request_no_redirect():
    """Cerere inițială: slot request creat, ExtraInfo asociat corect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. requestWillBeSent
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET", "headers": {"Referer": "http://ref/"}},
        "type": "Media"
    })
    # Slot request creat pentru hop 0
    assert len(c._slots["r1"]) == 1
    assert c._slots["r1"][0]["kind"] == "request"
    assert c._slots["r1"][0]["hop"] == 0

    # 2. requestWillBeSentExtraInfo
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://extra-ref/"}
    })
    assert c.requests["r1"]["referer"] == "http://extra-ref/"
    assert c._slots["r1"][0]["event"] is not None

    # 3. responseReceived
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {"Content-Type": "video/mp4"}},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"
    assert emitted[0]["referer"] == "http://extra-ref/"


# ============================================================================
# 2. Redirect cu redirectHasExtraInfo=True
# ============================================================================

def test_redirect_has_extrainfo_true():
    """Redirect cu indicator True: slot request anterior păstrat, slot response redirect creat."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Hop 0: /a
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET", "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })
    # Hop 1: redirect /a -> /b, rhei=True
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET", "headers": {"Referer": "http://ref-b/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # Verificăm sloturile
    # 0: request hop 0 (inițial)
    # 1: response hop 0 (pentru redirectResponse, creat pt că rhei=True)
    # 2: request hop 1 (pentru cererea nouă)
    assert len(c._slots["r1"]) == 3
    assert c._slots["r1"][0]["kind"] == "request" and c._slots["r1"][0]["hop"] == 0 and not c._slots["r1"][0]["closed"]
    assert c._slots["r1"][1]["kind"] == "response" and c._slots["r1"][1]["hop"] == 0 and not c._slots["r1"][1]["closed"]
    assert c._slots["r1"][2]["kind"] == "request" and c._slots["r1"][2]["hop"] == 1 and not c._slots["r1"][2]["closed"]

    # ExtraInfo pentru request hop 0 sosit tardiv
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref-a/"}
    })
    # Izolare: nu trebuie să modifice starea curentă (hop 1)
    assert c._hops["r1"][0]["request"]["referer"] == "http://late-ref-a/"
    assert c.requests["r1"]["referer"] == "http://ref-b/"

    # ExtraInfo pentru response redirect hop 0
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "text/html"},
        "statusCode": 302
    })
    assert c._hops["r1"][0]["response"]["content_type"] == "text/html"
    assert c.responses["r1"]["content_type"] == "" # starea curentă e încă redirectResponse inițial

    # Răspuns final /b
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200, "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://o/b"
    assert emitted[0]["content_type"] == "application/json"
    assert emitted[0]["referer"] == "http://ref-b/"


# ============================================================================
# 3. Redirect cu redirectHasExtraInfo=False sau lipsă
# ============================================================================

def test_redirect_has_extrainfo_false_closes_slots():
    """Redirect cu indicator False: slot request anterior închis, slot response redirect NU se creează."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # Hop 0
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET"},
        "type": "Document"
    })
    # Hop 1: redirect, rhei=False
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET"},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # Verificăm sloturile
    # 0: request hop 0 - trebuie să fie CLOSED
    # 1: request hop 1 - deschis
    # Slot response hop 0 - NU trebuie să existe
    assert len(c._slots["r1"]) == 2
    assert c._slots["r1"][0]["kind"] == "request" and c._slots["r1"][0]["hop"] == 0 and c._slots["r1"][0]["closed"]
    assert c._slots["r1"][1]["kind"] == "request" and c._slots["r1"][1]["hop"] == 1 and not c._slots["r1"][1]["closed"]

    # Un ExtraInfo neprevăzut sosit nu trebuie să se asocieze
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://unexpected/"}
    })
    # Se asociază hopului 1 (primul slot deschis)
    assert c.requests["r1"]["referer"] == "http://unexpected/"


def test_redirect_missing_indicator_closes_slots():
    """Lipsa indicatorului redirectHasExtraInfo: tratat ca False."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://o/a"}})
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b"},
        "redirectResponse": {"url": "http://o/a", "status": 302}
        # redirectHasExtraInfo lipsește
    })
    assert c._slots["r1"][0]["closed"] is True
    assert len(c._slots["r1"]) == 2


# ============================================================================
# 4. hasExtraInfo=True / False în responseReceived
# ============================================================================

def test_has_extrainfo_true_false():
    """hasExtraInfo=False închide slotul response; True îl lasă deschis."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u"}})

    # Răspuns cu hasExtraInfo=False
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://u", "status": 200},
        "hasExtraInfo": False
    })
    assert c._slots["r1"][1]["kind"] == "response" and c._slots["r1"][1]["closed"] is True

    # Testăm hasExtraInfo=True
    c = CdpCorrelator()
    obs = CdpObserver(c)
    obs.on_request_will_be_sent({"requestId": "r2", "request": {"url": "http://u"}})
    obs.on_response_received({
        "requestId": "r2",
        "response": {"url": "http://u", "status": 200},
        "hasExtraInfo": True
    })
    assert c._slots["r2"][1]["kind"] == "response" and c._slots["r2"][1]["closed"] is False


# ============================================================================
# 5. ExtraInfo sosit înaintea evenimentului principal
# ============================================================================

def test_extrainfo_before_main_event():
    """ExtraInfo sosit înainte: stocat pending, consumat la alocarea slotului."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    # ExtraInfo de request înainte de requestWillBeSent
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://early-ref/"}
    })
    assert len(c._pending_extra["r1"]) == 1
    assert c._pending_extra["r1"][0]["kind"] == "request"

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://u", "method": "GET"}
    })
    # Consumat
    assert len(c._pending_extra["r1"]) == 0
    assert c.requests["r1"]["referer"] == "http://early-ref/"


# ============================================================================
# 6. Două redirecturi succesive
# ============================================================================

def test_two_successive_redirects():
    """Lanț /a -> /b -> /c: metadate izolate pe fiecare hop."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # /a
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://o/a", "headers": {"Referer": "ref-a"}}})
    # /b (rhei=True)
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "http://o/b", "headers": {"Referer": "ref-b"}},
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    # Extra info pt /a request și response sosesc acum
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "extra-ref-a"}})
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "text/a"}, "statusCode": 302})

    # /c (rhei=False)
    obs.on_request_will_be_sent({
        "requestId": "r1", "request": {"url": "http://o/c", "headers": {"Referer": "ref-c"}},
        "redirectResponse": {"url": "http://o/b", "status": 301},
        "redirectHasExtraInfo": False
    })

    # Verificăm izolarea hop 0 (/a)
    assert c._hops["r1"][0]["request"]["referer"] == "extra-ref-a"
    assert c._hops["r1"][0]["response"]["content_type"] == "text/a"

    # Final /c
    obs.on_response_received({"requestId": "r1", "response": {"url": "http://o/c", "status": 200, "headers": {"Content-Type": "text/c"}}, "hasExtraInfo": False})

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://o/c"
    assert emitted[0]["referer"] == "ref-c"
    assert emitted[0]["content_type"] == "text/c"


# ============================================================================
# 7. Izolare și Pending neatribuit
# ============================================================================

def test_isolation_and_unassociated_pending():
    """Doi requestId diferiți nu se contaminează; pending neatribuit nu se aplică."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

    obs.on_request_will_be_sent({"requestId": "rA", "request": {"url": "urlA"}})
    obs.on_request_will_be_sent({"requestId": "rB", "request": {"url": "urlB"}})

    obs.on_request_extra_info({"requestId": "rA", "headers": {"Referer": "refA"}})
    obs.on_request_extra_info({"requestId": "rB", "headers": {"Referer": "refB"}})

    assert c.requests["rA"]["referer"] == "refA"
    assert c.requests["rB"]["referer"] == "refB"

    # ExtraInfo sosit pentru un requestId inexistent - rămâne pending
    obs.on_request_extra_info({"requestId": "rX", "headers": {"Referer": "refX"}})
    assert len(c._pending_extra.get("rX", [])) == 1

    # ExtraInfo întârziat după apariția unui hop ulterior
    c = CdpCorrelator()
    obs = CdpObserver(c)
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/a"}})
    obs.on_response_received({"requestId": "r1", "response": {"url": "/a", "status": 200}, "hasExtraInfo": True})
    # Apare hop 1
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "/b"}})

    # ExtraInfo pt hop 0 sosit acum (slot deschis)
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "video/mp4"}})
    # Trebuie să se aplice lui /a (hop 0), nu lui /b (hop 1)
    assert c._hops["r1"][0]["response"]["content_type"] == "video/mp4"
    assert c.responses["r1"]["content_type"] == "" # /b nu e modificat
