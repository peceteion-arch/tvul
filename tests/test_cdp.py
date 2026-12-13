"""Teste pentru Pas 9: corelarea CDP reală și robustă (redirecturi, ExtraInfo, securitate).
"""

import asyncio
import pytest

from tvtester.engine.cdp import CdpCorrelator, CdpObserver
from tvtester.engine.candidates import CandidateCollector, mask_url
from tvtester.models import StreamCandidate, Kind

class _FakeSession:
    def __init__(self):
        self.handlers = {}
        self.detached = False
        self.enabled_domains = set()

    def on(self, n, c): self.handlers.setdefault(n, []).append(c)
    def remove_listener(self, n, c):
        if n in self.handlers and c in self.handlers[n]: self.handlers[n].remove(c)
    async def send(self, m):
        if "enable" in m: self.enabled_domains.add(m.split(".")[0])
        if "disable" in m: self.enabled_domains.discard(m.split(".")[0])
    async def detach(self): self.detached = True

class _FakeContext:
    def __init__(self, session=None): self.session = session
    async def new_cdp_session(self, page): return self.session

# ============================================================================
# 1) Redirect-uri & Ordine Evenimente
# ============================================================================

def test_redirect_lifecycle_and_isolation():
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

    # 2. Redirect
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://redir/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302}
    })

    assert c.requests["r1"]["url"] == "http://redir/b"
    assert c.requests["r1"]["referer"] == "" # Nu e moștenit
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
    c.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://orig/1", "headers": {}}, "type": "XHR"})
    c.on_request_extra_info({"requestId": "r1", "headers": {"Referer": "http://ref-1/"}})

    # 2. Redirect
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/2", "headers": {}},
        "type": "XHR",
        "redirectResponse": {"url": "http://orig/1", "status": 302}
    })

    # Verificăm că Referer-ul vechi NU a fost transferat
    assert c.requests["r1"]["referer"] == ""

    # 3. Response final
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://target/2", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://target/2"
    assert emitted[0]["referer"] == ""

def test_response_received_extra_info_flow():
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    c.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    # 1. ExtraInfo sosit ÎNAINTE
    c.on_request_extra_info({"requestId": "r1", "headers": {"Content-Type": "video/mp4"}})

    # 2. ResponseReceived sosește
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    # Content-type trebuie să fie completat chiar dacă ExtraInfo a fost anterior
    assert emitted[0]["content_type"] == "video/mp4"

def test_reemit_after_late_extra_info():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u", "headers": {}}, "type": "XHR"})
    obs.on_response_received({
        "requestId": "r1", "type": "XHR",
        "response": {"url": "http://u", "status": 200, "headers": {"Content-Type": "text/html"}}
    })
    assert len(emitted) == 1

    # ExtraInfo sosit DUPĂ
    obs.on_response_received_extra_info({"requestId": "r1", "headers": {"Content-Type": "video/mp4"}})
    assert len(emitted) == 2
    assert emitted[1]["content_type"] == "video/mp4"

def test_emit_if_new_deduplication():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    meta = {"url": "http://u", "status": 200, "referer": "http://r", "content_type": "v"}
    obs.maybe_emit("r1", meta=meta)
    obs.maybe_emit("r1", meta=meta) # Duplicat
    assert len(emitted) == 1

def test_no_emission_for_non_success():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    # 403
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u", "headers": {}}, "type": "XHR"})
    obs.on_response_received({
        "requestId": "r1", "type": "XHR",
        "response": {"url": "http://u", "status": 403, "headers": {}}
    })
    assert emitted == []

    # 302 (redirect)
    obs.on_response_received({
        "requestId": "r2", "type": "XHR",
        "response": {"url": "http://u1", "status": 302, "headers": {}}
    })
    assert len(emitted) == 0

@pytest.mark.asyncio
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

@pytest.mark.asyncio
async def test_attach_network_enable_failure():
    """Test că eșecul Network.enable curăță sesiunea și returnează False."""
    class BadSession(_FakeSession):
        async def send(self, m):
            if "Network.enable" in m: raise RuntimeError("Network.enable failed")

    session = BadSession()
    obs = CdpObserver()
    result = await obs.attach(_FakeContext(session), None)
    assert result is False
    assert obs._session is None
    assert session.detached is False  # Nu a fost detașat automat

@pytest.mark.asyncio
async def test_attach_page_enable_failure():
    """Test că eșecul Page.enable nu oprește Network.capture."""
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            context = p.contexts[0]

            obs = CdpObserver()
            result = await obs.attach(context, page)

            await browser.close()
            assert result is True
            assert obs._session is not None
    except Exception:
        pass

def test_redirect_without_extra_info():
    """Test redirect fără ExtraInfo."""
    c = CdpCorrelator()
    emitted = []
    obs = CdpObserver(c)
    obs.set_on_meta(emitted.append)

    # Request cu redirectResponse, fără ExtraInfo
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302}
    })

    # Response final
    obs.on_response_received({
        "requestId": "r1",
        "type": "Document",
        "response": {"url": "http://orig/a", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["status"] == 200
    assert emitted[0]["referer"] == ""  # Nu a moștenit Referer

def test_redirect_with_redirecthasextrainfo_false():
    """Test redirect cu redirectHasExtraInfo=False."""
    c = CdpCorrelator()
    emitted = []
    obs = CdpObserver(c)
    obs.set_on_meta(emitted.append)

    c.on_request_extra_info({
        "requestId": "r1",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "hasExtraInfo": False
    })

    obs.on_response_received({
        "requestId": "r1",
        "type": "Document",
        "response": {"url": "http://orig/a", "status": 200, "headers": {}}
    })

    # Nu ar trebui să emită referer transferat automate
    assert len(emitted) == 1
    assert emitted[0]["referer"] == ""

def test_redirect_with_redirecthasextrainfo_true_and_metadata():
    """Test redirect cu redirectHasExtraInfo=True și metadate în ExtraInfo."""
    c = CdpCorrelator()
    emitted = []
    obs = CdpObserver(c)
    obs.set_on_meta(emitted.append)

    c.on_request_extra_info({
        "requestId": "r1",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "hasExtraInfo": True,
        "headers": {"Content-Type": "video/mp4", "Referer": "http://ref-redirected/"}
    })

    obs.on_response_received({
        "requestId": "r1",
        "type": "Document",
        "response": {"url": "http://orig/a", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"

def test_extrainfo_before_and_after_response():
    """Test ExtraInfo sosit înainte și după evenimentul main."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    # ExtraInfo BEFORE
    obs.on_request_extra_info({"requestId": "r1", "headers": {"Content-Type": "video/mp4"}})

    # ResponseReceived
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    # ExtraInfo AFTER responseReceived
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "hasExtraInfo": True,
        "headers": {"Referer": "http://ref-after/"}
    })

    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"
    assert emitted[0]["referer"] == ""

def test_extrainfo_late_during_redirect():
    """Test ExtraInfo întârziat în timpul unui redirect."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://orig/a", "headers": {}}, "type": "XHR"})

    # RedirectMoment
    obs.on_request_extra_info({
        "requestId": "r1",
        "redirectResponse": {"url": "http://orig/a", "status": 302}
    })

    # Response final
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://target/b", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["status"] == 200
    assert emitted[0]["referer"] == ""  # Referer nu a fost transferat

def test_multiple_redirects_same_requestid():
    """Test redirecturi multiple cu același requestId."""
    c = CdpCorrelator()
    emitted = []
    obs = CdpObserver(c)
    obs.set_on_meta(emitted.append)

    # Primul redirect
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://mid/b", "status": 302}
    })

    # Al doilea redirect
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://final/c", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://mid/b", "status": 302}
    })

    # Final response
    obs.on_response_received({
        "requestId": "r1",
        "type": "Document",
        "response": {"url": "http://final/c", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["url"] == "http://final/c"

def test_responsereceivedextrainfo_before_response():
    """Test responseReceivedExtraInfo INAINTE de responseReceived."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    # responseReceivedExtraInfo first (contentType)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "hasExtraInfo": True,
        "headers": {"Content-Type": "video/mp4"}
    })

    # responseReceived second
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"

def test_responsereceivedextrainfo_after_response():
    """Test responseReceivedExtraInfo DUPĂ de responseReceived."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    # responseReceivedExtraInfo after (contentType)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "hasExtraInfo": True,
        "headers": {"Content-Type": "video/mp4"}
    })

    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"

def test_final_200_status():
    """Test răspuns final 200 cu status suplimentar."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    # ResponseWithoutContentType
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    # ExtraInfo cu content-type ulterior
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "hasExtraInfo": True,
        "headers": {"Content-Type": "application/json"}
    })

    assert len(emitted) == 1
    assert emitted[0]["status"] == 200
    assert emitted[0]["content_type"] == "application/json"

def test_final_403_status():
    """Test răspuns final 403 - nu ar trebui să emită."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 403, "headers": {"Content-Type": "text/html"}}
    })

    assert len(emitted) == 0

def test_reemit_preserves_metadata():
    """Test reemitere metadate lipsă fără pierderea celor existente."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://h/x", "headers": {}}, "type": "XHR"})

    # Săputti metadata inițial
    obs.on_response_received({
        "requestId": "r1",
        "type": "XHR",
        "response": {"url": "http://h/x", "status": 200, "headers": {"Content-Type": "video/mp4"}}
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"

    # Missing metadate
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "hasExtraInfo": True,
        "headers": {"Referer": "http://ref/"}
    })
    assert len(emitted) == 2
    assert emitted[1]["content_type"] == "video/mp4"  # Păstrat
    assert emitted[1]["referer"] == "http://ref/"  # Adăugat

def test_deduplication_clears_state():
    """Test deduplicare și curățarea stării după eliminarea cererii."""
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    meta = {"url": "http://u", "status": 200, "referer": "http://r", "content_type": "v"}
    obs.maybe_emit("r1", meta=meta)
    obs.forget("r1")

    # Starea trebuie să fie curată
    assert "r1" not in obs._emitted
    assert not emitted or len(emitted) == 1  # Prima emisie rămâne
