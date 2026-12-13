"""Teste pentru Pas 10: corelarea CDP conform schemei reale și corectarea testelor false."""

import asyncio
import pytest
import functools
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
# Corelație & Redirecturi
# ============================================================================

def test_redirect_lifecycle_and_isolation():
    """Testăm redirectul folosind schema reală conform pas10.txt."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. Cererea inițială
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET", "headers": {"Referer": "http://old-ref/"}},
        "type": "Document",
        "initiator": {"type": "script", "url": "http://p.js"}
    })

    # 2. Redirect (r1 continuă către /b)
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://redir/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302}
    })

    assert c.requests["r1"]["url"] == "http://redir/b"
    assert c.requests["r1"]["referer"] == "" # Resetat la redirect
    assert c.requests["r1"]["redirected_from"] == "http://orig/a"
    assert c.requests["r1"]["initiator_url"] == "http://p.js"

    # 3. Response final
    obs.on_response_received({
        "requestId": "r1",
        "type": "Document",
        "response": {"url": "http://redir/b", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://redir/b"
    assert emitted[0]["status"] == 200

def test_redirect_no_contamination():
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. Request 1 + ExtraInfo
    c.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://orig/1"}})
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-1/"}})

    # 2. Redirect
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/2"},
        "redirectResponse": {"url": "http://orig/1", "status": 302}
    })

    # Verificăm că Referer-ul vechi NU a fost transferat
    assert c.requests["r1"]["referer"] == ""

    # 3. Response final
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/2", "status": 200}
    })

    assert len(emitted) == 1
    assert emitted[0]["referer"] == ""

def test_extrainfo_before_and_after_response():
    """Test ExtraInfo sosit în ordini diferite conform schemei reale."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Request
    c.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x"}})

    # responseReceivedExtraInfo (Sosit ÎNAINTE de responseReceived)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })

    # responseReceived
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200},
        "hasExtraInfo": True
    })

    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"

def test_reemit_preserves_metadata():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x"},
        "initiator": "http://init.js"
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {"Content-Type": "video/mp4"}}
    })
    assert len(emitted) == 1

    # ExtraInfo ulterior (ex: Referer nou)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref/"}
    })
    assert len(emitted) == 2
    assert emitted[1]["content_type"] == "video/mp4" # Păstrat
    assert emitted[1]["referer"] == "http://late-ref/" # Adăugat

@run_async
async def test_attach_detach_robustness():
    class FlakySession(_FakeSession):
        async def send(self, m):
            if "disable" in m: raise RuntimeError("fail")
            await super().send(m)

    session = FlakySession()
    obs = CdpObserver()
    await obs.attach(_FakeContext(session), None)
    await obs.detach()
    assert session.detached is True
    assert obs._session is None

@run_async
async def test_attach_network_enable_failure():
    """Test că eșecul Network.enable curăță sesiunea."""
    class BadSession(_FakeSession):
        async def send(self, m):
            if "Network.enable" in m: raise RuntimeError("Network.enable failed")
            await super().send(m)

    session = BadSession()
    obs = CdpObserver()
    result = await obs.attach(_FakeContext(session), None)
    assert result is False
    assert obs._session is None
    assert session.detached is True # Trebuie să apeleze detach()

def test_no_emission_for_non_success():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u"}})
    obs.on_response_received({"requestId": "r1", "response": {"url": "http://u", "status": 403}})
    assert len(emitted) == 0

def test_deduplication_and_cleanup():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    meta = {"url": "http://u", "status": 200, "content_type": "v", "method": "GET"}
    obs._maybe_emit("r1", meta=meta)
    obs._maybe_emit("r1", meta=meta) # Duplicat
    assert len(emitted) == 1

    obs.forget("r1")
    assert "r1" not in obs._emitted
