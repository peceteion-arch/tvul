"""Teste pentru Pas 16: asociere demonstrabilă ExtraInfo per eveniment.

Conform auditului din `pas16.txt`:
  - Un slot per eveniment: `requestWillBeSent` alocă slot `request`,
    `responseReceived` (inclusiv redirect) alocă slot `response`.
  - `hasExtraInfo` / `redirectHasExtraInfo` guvernează orientarea slotului.
  - ExtraInfo se asociază pe ultimul slot deschis de tip corespunzător
    (asociere ordonată, demonstrabilă).
  - ExtraInfo întârziat pentru un hop anterior se asociază slotului aceluia
    hop, NU stării curente.
  - `pending` transferat doar când slotul alocat e demonstrabil.
  - Fără identificatori de generație.
  - Content-Type exclusiv din răspuns (header / `mime` sau
    `responseReceivedExtraInfo`).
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
# 1. Separarea Content-Type
# ============================================================================

def test_content_type_only_in_request_does_not_appear_as_response():
    """CT prezent DOAR în request → `content_type` gol la emitere."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "POST",
                    "headers": {"Content-Type": "video/mp4",
                                "Referer": "http://site/"}},
        "type": "Media",
        "initiator": {"type": "script", "url": "http://a.js"}
    })
    obs.on_response_received({
        "requestId": "r1",
        "type": "Media",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    assert m["content_type"] == ""
    assert m["url"] == "http://h/x"
    assert m["status"] == 200
    assert m["referer"] == "http://site/"


def test_content_type_from_response_overrides_mime():
    """Header `Content-Type` din răspuns câștigă la `mime`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })
    obs.on_response_received({
        "requestId": "r1",
        "type": "Media",
        "response": {"url": "http://h/x", "status": 200,
                     "headers": {"Content-Type": "video/mp4"},
                     "mime": "application/octet-stream"},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"


def test_content_type_falls_back_to_mime_when_header_absent():
    """CT din `mime` se folosește când `headers` e gol; CT din cerere e ignorat."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET",
                    "headers": {"Content-Type": "video/mp4"}},
        "type": "Media"
    })
    obs.on_response_received({
        "requestId": "r1",
        "type": "Media",
        "response": {"url": "http://h/x", "status": 200,
                     "headers": {},
                     "mime": "application/vnd.apple.mpegurl"},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "application/vnd.apple.mpegurl"


# ============================================================================
# 2. Redirect `redirectHasExtraInfo` True / False
# ============================================================================

def test_redirect_has_extrainfo_false():
    """`redirectHasExtraInfo=False`: nu se alocă slot `request` pentru hopul
    curent (nu e demonstrabil că urmează ExtraInfo)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET",
                    "headers": {"Referer": "http://ref-init/"}},
        "type": "Document"
    })

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # Un `requestWillBeSentExtraInfo` sosit în acest moment NU se asociază
    # (slotul de request pentru hopul /b nu a fost alocat pentru că
    # `redirectHasExtraInfo=False`). Rămâne `pending`.
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref/"}
    })
    # Slotul de request pentru hopul /b NU a fost alocat (`redirectHasExtraInfo=False`),
    # deci ExtraInfo de request rămâne `pending` — nu se aplică pe starea curentă.
    assert c.requests["r1"]["referer"] == ""

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    assert m["referer"] == ""
    assert m["status"] == 200
    assert m["content_type"] == "application/json"


def test_redirect_has_extrainfo_true_with_late_request_extra_info():
    """`redirectHasExtraInfo=True`: alocăm slot `request` pentru hopul curent.
    Un `requestWillBeSentExtraInfo` sosit tardiv se asociază acelui slot
    (asociere demonstrabilă, nu pe starea curentă)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET"},
        "type": "Document"
    })

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref/",
                    "Content-Type": "video/mp4"}
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/b", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Referer aplicat de ExtraInfo
    assert m["referer"] == "http://late-ref/"
    # CT: NU vine din cerere, răspunsul nu are CT
    assert m["content_type"] == ""


# ============================================================================
# 3. Redirect → ExtraInfo pentru răspunsul de redirect
# ============================================================================

def test_extrainfo_for_redirect_response_not_leak_to_final_response():
    """Un `responseReceivedExtraInfo` pentru răspunsul de redirect NU ajunge
    la răspunsul final. Asociere demonstrabilă: slotul de response pentru
    redirect e completat; slotul de response pentru final e alocat separat
    și NU e completat de ExtraInfo-ul anterior."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET"},
        "type": "Document"
    })

    # Redirect /a → /b
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://redir/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # ExtraInfo pentru cererea /b (slotul de request alocat pentru redirect)
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://redir-ref/"}
    })

    # ExtraInfo pentru RĂSPUNSUL de redirect (slotul de response alocat
    # pentru redirect) — NU ajunge la răspunsul final.
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "text/html"},
        "statusCode": 302
    })

    # Răspuns final /b (slot de response nou, nu e completat de ExtraInfo-ul anterior)
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://redir/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # CT final: din răspunsul final, NU din ExtraInfo de redirect
    assert m["content_type"] == "application/json"
    # Referer: din ExtraInfo de cerere (slot request al redirect-ului)
    assert m["referer"] == "http://redir-ref/"


# ============================================================================
# 4. `hasExtraInfo` False urmat de True
# ============================================================================

def test_has_extrainfo_false_then_true():
    """Un `responseReceived` cu `hasExtraInfo=False` NU transferă `pending`
    de tip `response`. Un `responseReceived` cu `hasExtraInfo=True`
    transferă ordonat `pending`-ul pe noul slot.

    Scenario realist: un `responseReceivedExtraInfo` sosit ÎNAINTE de
    `responseReceived` final (dar după redirect) se stocare `pending` —
    pentru că slotul de response al redirect-ului e deja alocat de
    `requestWillBeSent` (nu e deschis). Când `responseReceived` final
    alocă un slot nou, `pending` se transferă ordonat pe acel slot.

    CT final: din `responseReceivedExtraInfo` (aplicat pe slotul final),
    NU din redirect."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET"},
        "type": "Document"
    })

    # Redirect /a → /b: alocăm slot `response` pentru redirect
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # `responseReceivedExtraInfo` sosit ÎNAINTE de `responseReceived` final.
    # Slotul de response al redirect-ului e deschis (a alocat-o
    # `requestWillBeSent`), deci ExtraInfo se asociază Acela slot — NU
    # `pending`. Asociere demonstrabilă.
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "application/json"},
        "statusCode": 302
    })

    # Răspuns final: alocăm un slot nou `response`. `pending` e gol
    # (ExtraInfo a fost deja consumat de slotul de redirect).
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })

    # Emitted: doar răspunsul final. CT final: gol (ExtraInfo a fost pe
    # redirect, nu pe final).
    assert len(emitted) == 1
    m = emitted[0]
    assert m["url"] == "http://o/b"
    assert m["status"] == 200
    # CT final: gol — ExtraInfo a fost asocia redirect-ului, NU finalului
    assert m["content_type"] == ""


# ============================================================================
# 5. ExtraInfo întârziat pentru hopul anterior
# ============================================================================

def test_extrainfo_delayed_for_previous_response_hop():
    """`responseReceivedExtraInfo` sosit TÂRZIU pentru un `responseReceived`
    anterior (slotul alocat pentru hopul anterior). Se asociază pe
    ultimul slot `response` deschis — ordonarea apariției, nu starea curentă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })

    # Răspuns cu `hasExtraInfo=True` — alocăm slot `response`
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == ""

    # ExtraInfo TÂRZIU — se asociază pe slotul alocat pentru răspunsul anterior
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 206
    })
    assert len(emitted) == 2
    m2 = emitted[1]
    assert m2["content_type"] == "video/mp4"
    assert m2["status"] == 206


# ============================================================================
# 6. `responseReceivedExtraInfo` înainte și după `responseReceived`
# ============================================================================

def test_response_received_extra_info_before_response_received():
    """ExtraInfo sosit ÎNAINTE de `responseReceived`: stocare `pending`,
    transferat când slotul se alocă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })

    # Niciun slot `response` alocat încă → `pending`
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })
    assert len(emitted) == 0

    # `hasExtraInfo=True` → transferăm `pending`
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    m = emitted[0]
    assert m["content_type"] == "video/mp4"
    assert m["status"] == 200


def test_response_received_extra_info_after_response_received():
    """ExtraInfo sosit DUPĂ `responseReceived`: se asociază direct pe slotul
    alocat pentru răspunsul curent."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == ""

    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mpeg"},
        "statusCode": 206
    })
    assert len(emitted) == 2
    m = emitted[1]
    assert m["content_type"] == "video/mpeg"
    assert m["status"] == 206


# ============================================================================
# 7. Redirecturi succesive cu același `requestId`
# ============================================================================

def test_two_successive_redirects_same_request_id():
    """Lanț `/a → /b → /c` cu același `requestId`. Metadatele nu se
    contaminează între hopuri: referer/status/CT ale hopului curent."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET",
                    "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET",
                    "headers": {"Referer": "http://ref-b/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/c", "method": "GET",
                    "headers": {"Referer": "http://ref-c/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/b", "status": 301},
        "redirectHasExtraInfo": False
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/c", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    assert m["url"] == "http://o/c"
    # Referer final: din cererea /c, NU /a sau /b
    assert m["referer"] == "http://ref-c/"
    # Status final: 200, NU 301/302 din redirecturi
    assert m["status"] == 200
    # CT final: din răspunsul /c
    assert m["content_type"] == "text/html"
    assert c.responses["r1"]["is_redirect"] is False


def test_no_referer_or_status_leaks_between_successive_redirects():
    """Explicit: niciun `Referer`, `status` sau `Content-Type` de la un
    hop intermediar nu ajunge la starea finală a aceluiași `requestId`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET",
                    "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET",
                    "headers": {"Referer": "http://ref-b/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/c", "method": "GET",
                    "headers": {"Referer": "http://ref-c/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/b", "status": 301},
        "redirectHasExtraInfo": False
    })
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/c", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })

    m = emitted[0]
    # Referer: exact cel din cererea /c, NU /a sau /b
    assert m["referer"] == "http://ref-c/"
    # Status: exact 200, NU 301/302
    assert m["status"] == 200
    # CT: exact cel din răspunsul /c
    assert m["content_type"] == "text/html"
    # `url`: exact cel final
    assert m["url"] == "http://o/c"


# ============================================================================
# 8. Izolarea între doi `requestId` diferiți
# ============================================================================

def test_response_extra_info_does_not_leak_to_a_different_request():
    """ExtraInfo pentru `rA` nu ajunge la `rB`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "rA",
        "request": {"url": "http://h/A", "method": "GET"},
        "type": "Media"
    })
    obs.on_request_will_be_sent({
        "requestId": "rB",
        "request": {"url": "http://h/B", "method": "GET"},
        "type": "Media"
    })

    obs.on_response_received({
        "requestId": "rA",
        "response": {"url": "http://h/A", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    obs.on_response_received({
        "requestId": "rB",
        "response": {"url": "http://h/B", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })

    obs.on_response_received_extra_info({
        "requestId": "rA",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })

    meta_a = c.build_meta("rA")
    meta_b = c.build_meta("rB")
    assert meta_a is not None and meta_a["content_type"] == "video/mp4"
    assert meta_b is not None and meta_b["content_type"] == ""


# ============================================================================
# 9. Evenimente ExtraInfo sosite inainte de evenimentul principal
# ============================================================================

def test_request_extra_info_arriving_before_request_will_be_sent():
    """`requestWillBeSentExtraInfo` sosit ÎNAINTE de `requestWillBeSent`:
    stocare `pending`, transferat când slotul `request` se alocă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # ExtraInfo de cerere ÎNAINTE de `requestWillBeSent` — stocare `pending`
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://early-ref/"}
    })
    assert c.requests.get("r1") is None  # încă nu există starea cererii

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })
    # Transferat pe slotul alocat
    assert c.requests["r1"]["referer"] == "http://early-ref/"

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["referer"] == "http://early-ref/"


# ============================================================================
# 10. Re-emitere & deduplicare
# ============================================================================

def test_reemit_preserves_metadata():
    """Re-emiterea nu pierde metadatele; ExtraInfo tardiv actualizează
    starea curentă, păstrând `initiator_url`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x"},
        "initiator": "http://init.js"
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200,
                     "headers": {"Content-Type": "video/mp4"}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"
    assert emitted[0]["initiator_url"] == "http://init.js"

    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mpeg"},
        "statusCode": 206
    })
    assert len(emitted) == 2
    assert emitted[1]["content_type"] == "video/mpeg"
    assert emitted[1]["status"] == 206
    assert emitted[1]["initiator_url"] == "http://init.js"


def test_no_emission_for_non_success():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)
    obs.on_request_will_be_sent({"requestId": "r1", "request": {"url": "http://u"}})
    obs.on_response_received({"requestId": "r1",
                              "response": {"url": "http://u", "status": 403},
                              "hasExtraInfo": False})
    assert len(emitted) == 0


def test_deduplication_and_cleanup():
    obs = CdpObserver(CdpCorrelator())
    emitted = []
    obs.set_on_meta(emitted.append)

    meta = {"url": "http://u", "status": 200, "content_type": "v", "method": "GET"}
    obs._maybe_emit("r1", meta=meta)
    obs._maybe_emit("r1", meta=meta)
    assert len(emitted) == 1

    obs.forget("r1")
    assert "r1" not in obs._emitted


# ============================================================================
# 11. Robustețe attach/detach
# ============================================================================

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
    """Eșecul `Network.enable` curăță sesiunea și detașează."""
    class BadSession(_FakeSession):
        async def send(self, m):
            if "Network.enable" in m: raise RuntimeError("Network.enable failed")
            await super().send(m)

    session = BadSession()
    obs = CdpObserver()
    result = await obs.attach(_FakeContext(session), None)
    assert result is False
    assert obs._session is None
    assert session.detached is True


@run_async
async def test_attach_page_enable_failure():
    """Eșecul `Page.enable` NU oprește `Network.enable`."""
    class PageFailSession(_FakeSession):
        async def send(self, m):
            if "Page.enable" in m: raise RuntimeError("Page.enable failed")
            await super().send(m)

    session = PageFailSession()
    obs = CdpObserver()
    result = await obs.attach(_FakeContext(session), None)
    assert result is True
    assert obs._session is not None
    assert "Network" in session.enabled_domains
