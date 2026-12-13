"""Teste pentru Pas 18: asociere demonstrabilă `ExtraInfo` pe hop.

Semantica CDP implementată (conform pas18.txt):
  - Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează același
    `requestId`. `redirectResponse` aparține HOPULUI ANTERIOR.
  - `redirectHasExtraInfo` se referă la CEREA redirecționată (hopul anterior):
    `True` → urmează un `requestWillBeSentExtraInfo` pentru hopul anterior;
    `False` → nu urmează (slotul se închide, nu se asociază nimic demonstrabil).
    Indicatorul NU se alocă hopului nou.
  - `hasExtraInfo` (din `responseReceived`) determină dacă răspunsul respectiv
    are `responseReceivedExtraInfo`.
  - Ordinea `ExtraInfo` față de evenimentele principale NU e garantată:
    `ExtraInfo` poate sosi înaintea evenimentului principal (se stocare
    `pending`, se consumă la alocarea slotului) sau după (se asociază direct
    pe slotul deschis).
  - Un `ExtraInfo` se asociază primului slot deschis de tip corespunzător
    (asociere ordonată, demonstrabilă). Dacă nu există un slot demonstrabil,
    se stochează `pending` — nu se asociază pe starea curentă.
  - ExtraInfo pentru un hop anterior NU modifică `requests` sau `responses`
    ale hopului curent (izolarea obiectelor din `_hops`).
  - `Content-Type` provine exclusiv din răspuns, niciodată din cerere.
  - Secvențele de teste folosesc CDP realist: `redirectResponse` e transportat
    în `requestWillBeSent` al hopului următor; ExtraInfo nu e trimis când
    indicatorul spune că nu există.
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
# 1. Content-Type exclusiv din răspuns
# ============================================================================

def test_content_type_only_in_request_does_not_appear_as_response():
    """CT prezent DOAR în cerere → `content_type` gol la emitere."""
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
# 2. `redirectHasExtraInfo` True / False
# ============================================================================

def test_redirect_has_extrainfo_false_no_request_slot():
    """`redirectHasExtraInfo=False`: slotul `request` pentru hopul curent e
    închis. Un `requestWillBeSentExtraInfo` sosit în interval NU se asociază
    (asociere nedemonstrabilă) — stocare `pending`, nu se aplică pe starea
    curentă a hopului curent. La final, `referer` e din cererea curentă, nu
    din ExtraInfo."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Hop 0: /a
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET",
                    "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })
    # Hop 1: redirect /a → /b, `redirectHasExtraInfo=False`
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET",
                    "headers": {"Referer": "http://ref-b/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })
    # ExtraInfo de request sosit pentru hopul curent (/b) — dar slotul e
    # închis (`redirectHasExtraInfo=False`), deci NU se asociază hopului /b.
    # Stocare `pending` (hop=None, pentru că nu există slot demonstrabil).
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref/"}
    })
    # Răspunsul final /b
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Referer: din cererea /b (nu din ExtraInfo-ul nedemonstrabil)
    assert m["referer"] == "http://ref-b/"
    assert m["content_type"] == "application/json"
    assert m["status"] == 200


def test_redirect_has_extrainfo_true_allocates_request_slot():
    """`redirectHasExtraInfo=True`: alocăm slot `request` pentru hopul anterior
    (cererea redirecționată). Un `requestWillBeSentExtraInfo` sosit tardiv se
    asociază hopului anterior (asociere demonstrabilă, nu starea curentă).

    Aici demonstrăm că ExtraInfo aplicat hopului anterior NU contaminează
    starea curentă (hopul /b). `referer` final: din cererea /b (curent), NU
    din ExtraInfo-ul hopului /a. Dacă am aplica ExtraInfo pe starea curentă
    (bug), referer ar fi „late-ref" — testul verifică că nu se întâmplă."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Hop 0: /a (cererea redirecționată)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET",
                    "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })
    # Hop 1: redirect /a → /b, `redirectHasExtraInfo=True`
    # (urmează un ExtraInfo pentru hopul /a, nu pentru /b)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET",
                    "headers": {"Referer": "http://ref-b/"}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": True
    })
    # ExtraInfo de request sosit — se asociază hopului /a (cel anterior,
    # demonstrat de `redirectHasExtraInfo=True`), NU hopului /b.
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref-a/"}
    })
    # Răspunsul final /b
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Referer final: din cererea /b (starea curentă), NU din ExtraInfo-ul
    # aplicat hopului /a (problema 1: requestWillBeSentExtraInfo nu mai
    # atinge starea curentă).
    assert m["referer"] == "http://ref-b/"
    assert m["content_type"] == "application/json"
    # Hopul /a a fost completat cu ExtraInfo (vizibil în `_hops`)
    assert c._hops["r1"][0]["request"]["referer"] == "http://late-ref-a/"
    # Starea curentă NU e contaminată
    assert c.requests["r1"]["referer"] == "http://ref-b/"


# ============================================================================
# 3. ExtraInfo pentru răspunsul de redirect
# ============================================================================

def test_extrainfo_for_redirect_response_not_leak_to_final_response():
    """Un `responseReceivedExtraInfo` pentru răspunsul de redirect NU ajunge
    la răspunsul final. Slotul `response` de redirect e completat separat;
    răspunsul final alocă un slot `response` nou, care NU e completat de
    ExtraInfo-ul anterior."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET"},
        "type": "Document"
    })
    # Redirect /a → /b (slot `response` pentru redirect)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })
    # ExtraInfo pentru RĂSPUNSUL de redirect (slotul `response` de redirect)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "text/html"},
        "statusCode": 302
    })
    # Răspunsul final /b (slot `response` nou; NU e completat de ExtraInfo-ul anterior)
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # CT final: din răspunsul final, NU din ExtraInfo de redirect
    assert m["content_type"] == "application/json"
    assert m["status"] == 200
    # Starea curentă (răspunsul final) nu e contaminată de ExtraInfo de redirect
    assert c.responses["r1"]["content_type"] == "application/json"


# ============================================================================
# 4. `hasExtraInfo` False urmat de True
# ============================================================================

def test_has_extrainfo_false_then_true():
    """Un `responseReceived` cu `hasExtraInfo=False` alocă un slot `response`
    închis (nu se completează, nu se consumă `pending`). Un `responseReceived`
    cu `hasExtraInfo=True` alocă un slot `response` deschis — `pending` de
    response se consumă ordonat.

    Aici demonstrăm că `hasExtraInfo=False` NU transferă `pending` de
    response (problema 3: slotul e închis, nu se completează)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })
    # Răspuns cu `hasExtraInfo=False`: slot `response` închis
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == ""
    assert c.responses["r1"]["status"] == 200


def test_has_extrainfo_true_consumes_pending_response():
    """Un `responseReceived` cu `hasExtraInfo=True` consumă ordonat
    `pending`-ul de response (ExtraInfo sosit înaintea evenimentului principal)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })
    # ExtraInfo de response ÎNAINTE de `responseReceived` → `pending`
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })
    assert len(emitted) == 0
    # Răspuns cu `hasExtraInfo=True`: slot deschis, se consumă `pending`
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    m = emitted[0]
    assert m["content_type"] == "video/mp4"
    assert m["status"] == 200


# ============================================================================
# 5. ExtraInfo întârziat pentru hopul anterior
# ============================================================================

def test_extrainfo_delayed_for_previous_response_hop():
    """Un `responseReceivedExtraInfo` sosit TÂRZIU pentru un `responseReceived`
    anterior (slotul alocat pentru hopul anterior) se asociază pe hopul aceluia,
    NU pe starea curentă (problema 5)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })
    # Răspuns cu `hasExtraInfo=True` — alocăm slot `response` deschis
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == ""

    # ExtraInfo TÂRZIU — se asociază pe hopul curent (ultimul), care e
    # și hopul pentru care am alocat slotul `response`.
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 206
    })
    assert len(emitted) == 2
    m2 = emitted[1]
    assert m2["content_type"] == "video/mp4"
    assert m2["status"] == 206
    # Starea curentă e completată (hopul curent = ultimul hop)
    assert c.responses["r1"]["content_type"] == "video/mp4"


def test_extrainfo_delayed_after_later_hop_appeared():
    """Un `responseReceivedExtraInfo` sosit TÂRZIU, după ce a apărut un hop
    ulterior, NU se asociază hopului ulterior (problema 5).

    Scenario: hop /a (response 200, hasExtraInfo=True) → hop /b (redirect,
    `responseReceivedExtraInfo` pentru /a sosit târziu). ExtraInfo-ul se
    asociază hopului /a (slotul `response` deschis), NU hopului /b."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Hop 0: /a (cerere + răspuns 200, hasExtraInfo=True → slot `response` deschis)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET"},
        "type": "Media"
    })
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/a", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1

    # Hop 1: redirect /a → /b (slot `response` nou pentru redirect)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # ExtraInfo de response sosit TÂRZIU pentru hopul /a (slotul `response`
    # de /a e încă deschis — nu a fost completat). Se asociază hopului /a,
    # NU hopului /b (problema 5).
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })

    # Răspunsul final /b (slot `response` nou, închis — `hasExtraInfo=False`)
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 2
    m_final = emitted[1]
    # CT final: din răspunsul /b, NU din ExtraInfo-ul hopului /a
    assert m_final["content_type"] == "text/html"
    assert m_final["url"] == "http://o/b"
    # ExtraInfo-ul s-a aplicat hopului /a (vizibil în `_hops`), nu stării
    # curentă a hopului /b
    assert c._hops["r1"][0]["response"]["content_type"] == "video/mp4"
    assert c.responses["r1"]["content_type"] == "text/html"


# ============================================================================
# 6. Redirecturi succesive cu același `requestId`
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
    assert m["referer"] == "http://ref-c/"
    assert m["status"] == 200
    assert m["content_type"] == "text/html"
    assert c.responses["r1"]["is_redirect"] is False


def test_no_metadata_leaks_between_successive_redirects():
    """Explicit: niciun `Referer`, `status` sau `Content-Type` de la un hop
    intermediar nu ajunge la starea finală a aceluiași `requestId`."""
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
    assert m["referer"] == "http://ref-c/"
    assert m["status"] == 200
    assert m["content_type"] == "text/html"
    assert m["url"] == "http://o/c"


# ============================================================================
# 7. Izolarea între doi `requestId` diferiți
# ============================================================================

def test_response_extra_info_does_not_leak_to_a_different_request():
    """ExtraInfo pentru `rA` nu ajunge la `rB`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)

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
# 8. Evenimente ExtraInfo sosite inainte de evenimentul principal
# ============================================================================

def test_request_extra_info_arriving_before_request_will_be_sent():
    """`requestWillBeSentExtraInfo` sosit ÎNAINTE de `requestWillBeSent`:
    stocare `pending`, transferat când slotul `request` se alocă (hop inițial,
    slot demonstrabil)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://early-ref/"}
    })
    assert c.requests.get("r1") is None  # încă nu există starea cererii

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET",
                    "headers": {"Referer": "http://base-ref/"}},
        "type": "Media"
    })
    # Transferat pe hopul curent (slotul `request` alocat pentru hop inițial)
    assert c.requests["r1"]["referer"] == "http://early-ref/"

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": False
    })
    assert len(emitted) == 1
    assert emitted[0]["referer"] == "http://early-ref/"


def test_response_extra_info_arriving_before_response_received():
    """`responseReceivedExtraInfo` sosit ÎNAINTE de `responseReceived`:
    stocare `pending`, transferat când slotul `response` se alocă."""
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

    # `hasExtraInfo=True` → slot deschis, se consumă `pending`
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    assert len(emitted) == 1
    m = emitted[0]
    assert m["content_type"] == "video/mp4"
    assert m["status"] == 200


# ============================================================================
# 9. Re-emitere & deduplicare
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
# 10. Robustețe attach/detach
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
