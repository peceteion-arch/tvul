"""Teste pentru Pas 7: corelarea CDP reală pentru redirecturi.

Verifică:
- redirect fără ExtraInfo;
- redirect cu ExtraInfo (folosind redirectHasExtraInfo);
- ExtraInfo înainte și după requestWillBeSent/responseReceived;
- răspunsul final după redirect;
- evitarea contaminării Referer-ului de la generația anterioară;
- deduplicarea re-emiterilor identice prin _emitted_meta.
"""

import asyncio
import pytest

from tvtester.engine.cdp import CdpCorrelator, CdpObserver
from tvtester.models import StreamCandidate, Kind


# ============================================================================
# 1) Redirect-uri (Pas 7)
# ============================================================================

def test_redirect_without_extrainfo():
    """Simulează un redirect 302 fără ExtraInfo pentru niciuna din cereri."""
    c = CdpCorrelator()
    emitted = []
    obs = CdpObserver(c)
    obs.set_on_meta(emitted.append)

    # 1. Cererea inițială (generația 0)
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "http://p.js"},
    })

    # 2. Redirect (r1 re-emis)
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://redir/b", "method": "GET", "headers": {}},
        "type": "XHR",
        "redirectResponse": {
            "url": "http://orig/a",
            "status": 302,
            "headers": {"Location": "http://redir/b"}
        }
    })

    # Verificăm starea intermediară a corelatorului
    assert c.requests["r1"]["url"] == "http://redir/b"
    assert c.requests["r1"]["redirected_from"] == "http://orig/a"
    assert c.responses["r1"]["status"] == 302
    assert c.responses["r1"]["is_redirect"] is True

    # 3. Răspunsul final
    obs._on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://redir/b", "status": 200, "headers": {"content-type": "video/mp4"}}
    })

    assert len(emitted) == 1
    meta = emitted[0]
    assert meta["url"] == "http://redir/b"
    assert meta["status"] == 200
    assert meta["initiator_url"] == "http://p.js"


def test_redirect_with_extrainfo_contamination_prevention():
    """Verifică cerința 17: Referer-ul cererii vechi nu contaminează cererea nouă după redirect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. Request 1 + ExtraInfo (Referer specific)
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/1", "method": "GET", "headers": {}},
        "type": "XHR"
    })
    c.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://referer-1/"}
    })

    # 2. Redirect către URL 2 (fără ExtraInfo nou încă)
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/2", "method": "GET", "headers": {}},
        "type": "XHR",
        "redirectResponse": {"url": "http://orig/1", "status": 302}
    })

    # Cerința 17: entry-ul nou pentru r1 nu trebuie să aibă Referer-ul vechi automat
    assert c.requests["r1"]["referer"] == ""

    # 3. Response final
    obs._on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://target/2", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://target/2"
    assert emitted[0]["referer"] == ""  # n-a venit ExtraInfo pentru noua cerere


def test_extrainfo_before_and_after_request_will_be_sent():
    """Gestionează ordinea nedeterministă a ExtraInfo."""
    c = CdpCorrelator()

    # Secvența: ExtraInfo -> requestWillBeSent
    c.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-1/"}})
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://url/1", "method": "GET", "headers": {}}
    })
    assert c.requests["r1"]["referer"] == "http://ref-1/"
    assert c.requests["r1"]["url"] == "http://url/1"

    # Secvența: requestWillBeSent -> ExtraInfo (completare)
    c.on_request_will_be_sent({
        "requestId": "r2",
        "request": {"url": "http://url/2", "method": "GET", "headers": {}}
    })
    c.on_request_extra_info({"requestId": "r2", "headers": {"Referer": "http://ref-2/"}})
    assert c.requests["r2"]["referer"] == "http://ref-2/"


def test_reemit_only_on_new_info():
    """Verifică deduplicarea re-emiterilor (cerința 34-36)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. Request + Response (fără Referer)
    obs._on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "method": "GET"}})
    obs._on_response_received({"requestId": "r1", "type": "XHR", "response": {"url": "http://h/x", "status": 200}})

    assert len(emitted) == 1
    assert emitted[0]["referer"] == ""

    # 2. ExtraInfo aduce Referer nou -> RE-EMITE
    obs._on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref/"}})
    assert len(emitted) == 2
    assert emitted[1]["referer"] == "http://ref/"

    # 3. Alt ExtraInfo identic (sau duplicat) -> NU MAI EMITE
    obs._on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref/"}})
    assert len(emitted) == 2


def test_multiple_responses_same_request_id():
    """Dacă un requestId este refolosit (non-redirect), metadatele sunt izolate."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Request 1
    obs._on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://url/1"}})
    obs._on_response_received({"requestId": "r1", "type": "XHR", "response": {"url": "http://url/1", "status": 200}})

    # Request 2 (același ID, alt URL, fără redirectResponse în requestWillBeSent)
    obs._on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://url/2"}})

    # Verificăm că responses["r1"] a fost curățat la noul requestWillBeSent (non-redirect)
    assert "r1" not in c.responses

    obs._on_response_received({"requestId": "r1", "type": "XHR", "response": {"url": "http://url/2", "status": 404}})

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://url/1"
    # A doua emisie n-a apărut (status 404 >= 400)


# ============================================================================
# 2) Fixe din Pasul 5 & 6 (păstrate/stabilizate)
# ============================================================================

def test_no_candidate_before_response_received():
    """Nu se emite nimic doar la ExtraInfo."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs._on_request_will_be_sent({"requestId": "r", "request": {"url": "http://h/x"}})
    obs._on_request_extra_info({"requestId": "r", "headers": {"Referer": "http://ref/"}})

    assert emitted == []


def test_detach_robustness():
    """Verifică eșecul Network.disable în timpul detașării."""
    class FlakySession:
        def __init__(self): self.detached = False
        async def send(self, method):
            if "disable" in method: raise RuntimeError("fail")
        async def detach(self): self.detached = True
        def on(self, n, c): pass
        def remove_listener(self, n, c): pass

    async def run():
        session = FlakySession()
        class FakeContext:
            async def new_cdp_session(self, p): return session

        obs = CdpObserver()
        await obs.attach(FakeContext(), None)
        await obs.detach()
        assert session.detached is True
        assert obs.session is None

    asyncio.run(run())


def test_frame_id_correlation():
    """Verifică Page.frameNavigated."""
    c = CdpCorrelator()
    c.on_frame_navigated({"frame": {"id": "f1", "url": "http://frame-url/"}})

    meta = c.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "frameId": "f1",
        "response": {"url": "http://h/x", "status": 200}
    })
    assert meta["frame_url"] == "http://frame-url/"


def test_initiator_extraction():
    """Initiator vine doar din requestWillBeSent."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x"},
        "initiator": {"type": "script", "url": "http://init.js"}
    })
    c.on_request_extra_info({"requestId": "r1", "headers": {}})

    entry = c.requests["r1"]
    assert entry["initiator_url"] == "http://init.js"
