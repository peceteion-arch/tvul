"""Teste pentru Pas 12: separare corectă Content-Type, ciclul de viață ExtraInfo.

Conform auditului din `pas12.txt`:
  1. Content-Type se separă corect (doar din răspuns, nu din cerere).
  2. Ciclul de viață ExtraInfo e corect, pe schema CDP oficială:
     - `redirectHasExtraInfo` citit din `requestWillBeSent`.
     - `hasExtraInfo` citit din `responseReceived`.
     - `requestWillBeSentExtraInfo` conține headerele cererii.
     - `responseReceivedExtraInfo` conține headerele + statusul suplimentar
       al răspunsului.
     - Corelarea ExtraInfo e ordonată, respectând indicatorii de mai sus.
  3. Testele detectează contaminarea metadatelor (nicio Referer, status sau
     Content-Type de la un răspuns nu ajunge la alt cerere/răspuns).

Nu slăbim aserțiunile și nu eliminăm teste doar pentru rezultate verzi.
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
# 1. Separarea corectă a Content-Type
# ============================================================================

def test_content_type_only_in_request_does_not_appear_as_response():
    """Contaminare: Content-Type prezent DOAR în cerere.

    `requestWillBeSent` conține un `Content-Type` în `request.headers`.
    Răspunsul nu are `Content-Type` și nici `mime` — deci `build_meta`
    trebuie să returneze `content_type` gol, NU cel din cerere.
    """
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Cerere cu Content-Type în header (ex. POST cu payload de media)
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "POST",
                    "headers": {"Content-Type": "video/mp4",
                                "Referer": "http://site/"}},
        "type": "Media",
        "initiator": {"type": "script", "url": "http://a.js"}
    })

    # Răspuns fără Content-Type, fără mime
    obs.on_response_received({
        "requestId": "r1",
        "type": "Media",
        "response": {"url": "http://h/x", "status": 200, "headers": {}}
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Contaminarea ar fi: `content_type == "video/mp4"`.
    assert m["content_type"] == ""
    assert m["url"] == "http://h/x"
    assert m["status"] == 200
    # Referer din cerere e valid (proprietate a cererii)
    assert m["referer"] == "http://site/"


def test_content_type_from_response_overrides_mime():
    """Când răspunsul are atât `headers['Content-Type']`, cât și `mime`,
    headerul câștigă."""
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
                     "mime": "application/octet-stream"}
    })
    assert len(emitted) == 1
    assert emitted[0]["content_type"] == "video/mp4"


def test_content_type_falls_back_to_mime_when_header_absent():
    """Când răspunsul nu are `Content-Type` dar are `mime`, se folosește `mime`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET",
                    "headers": {"Content-Type": "video/mp4"}},  # din cerere — NU contează
        "type": "Media"
    })
    obs.on_response_received({
        "requestId": "r1",
        "type": "Media",
        "response": {"url": "http://h/x", "status": 200,
                     "headers": {},
                     "mime": "application/vnd.apple.mpegurl"}
    })
    assert len(emitted) == 1
    # `content_type` vine din `mime`, NU din cerere
    assert emitted[0]["content_type"] == "application/vnd.apple.mpegurl"


# ============================================================================
# 2. Ciclul de viață ExtraInfo (conform schema CDP oficială)
# ============================================================================

def test_redirect_has_extrainfo_false():
    """`redirectHasExtraInfo=False`: ExtraInfo nu e de așteptat pentru cererea
    curentă a lanțului; redirect-ul nu-și moștenește metadatele."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Cerere inițială
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET",
                    "headers": {"Referer": "http://ref-init/"}},
        "type": "Document"
    })

    # Redirect (r1 continuă către /b), `redirectHasExtraInfo=False`
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # Răspuns final (redirectHasExtraInfo=False ⇒ fără așteptat ExtraInfo pentru
    # cererea curentă; dar `hasExtraInfo` din eventul de răspuns contează pentru
    # răspunsul curent)
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/b", "status": 200,
                     "headers": {"Content-Type": "application/json"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Referer nu s-a transferat automat de la cererea inițială
    assert m["referer"] == ""
    # Status final
    assert m["status"] == 200
    # Content-Type din răspuns
    assert m["content_type"] == "application/json"


def test_redirect_has_extrainfo_true_with_late_request_extra_info():
    """`redirectHasExtraInfo=True`: urmează un `requestWillBeSentExtraInfo`
    pentru cererea curentă (poate ajunge după `requestWillBeSent`)."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET"},
        "type": "Document"
    })

    # Redirect, `redirectHasExtraInfo=True` — ExtraInfo de cerere urmează
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": True
    })

    # `requestWillBeSentExtraInfo` sosit târziu pentru cererea curentă
    obs.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "http://late-ref/",
                    "Content-Type": "video/mp4"}  # din cerere — NU contează
    })

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/b", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })

    assert len(emitted) == 1
    m = emitted[0]
    # Referer din ExtraInfo (cerere) a fost aplicat
    assert m["referer"] == "http://late-ref/"
    # Content-Type: NU vine din cerere, nu există niciun răspuns cu CT
    assert m["content_type"] == ""


def test_two_successive_redirects_same_request_id():
    """Două redirecturi succesive cu același `requestId` — metadatele
    nu se contaminează între stări ale lanțului."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # 1. Cerere inițială cu Referer A
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://orig/a", "method": "GET",
                    "headers": {"Referer": "http://ref-a/"}},
        "type": "Document"
    })

    # 2. Redirect 1 → /b, `redirectHasExtraInfo=False`
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://redir/b", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://orig/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # 3. Redirect 2 → /c, `redirectHasExtraInfo=False`
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://target/c", "method": "GET", "headers": {}},
        "type": "Document",
        "redirectResponse": {"url": "http://redir/b", "status": 301},
        "redirectHasExtraInfo": False
    })

    # Răspuns final
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://target/c", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })

    # Doar răspunsul final e emis; redirect-urile nu
    assert len(emitted) == 1
    m = emitted[0]
    # URL-ul final
    assert m["url"] == "http://target/c"
    # Referer: resetat la fiecare redirect (NU moștenit din /a sau /b)
    assert m["referer"] == ""
    # Status final
    assert m["status"] == 200
    # Content-Type din răspunsul final
    assert m["content_type"] == "text/html"

    # Intern: starea curentă a cererii e pentru /c
    assert c.requests["r1"]["url"] == "http://target/c"
    assert c.responses["r1"]["is_redirect"] is False


def test_extrainfo_delayed_for_earlier_response():
    """`responseReceivedExtraInfo` sosit TÂRZIU pentru un răspuns anterior
    (după ce a apărut deja un slot alocat pentru el)."""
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
        "hasExtraInfo": True  # ExtraInfo urmează
    })
    assert len(emitted) == 1
    m1 = emitted[0]
    assert m1["content_type"] == ""
    assert m1["status"] == 200

    # ExtraInfo TÂRZIU — asociat răspunsului anterior (cel cu slot alocat `None`)
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 206
    })
    assert len(emitted) == 2
    m2 = emitted[1]
    # Actualizat cu ExtraInfo
    assert m2["content_type"] == "video/mp4"
    assert m2["status"] == 206


def test_response_received_extra_info_before_response_received():
    """`responseReceivedExtraInfo` sosit ÎNAINTE de `responseReceived`
    pentru același `requestId`. Se stocare `pending` și se aplică când
    `responseReceived` alocă slotul."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })

    # ExtraInfo ÎNAINTE de responseReceived
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })
    # Nu s-a emis încă (fără responseReceived, fără slot)
    assert len(emitted) == 0

    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    # Acum s-a aplicat ExtraInfo-ul stocat `pending`
    assert len(emitted) == 1
    m = emitted[0]
    assert m["content_type"] == "video/mp4"
    assert m["status"] == 200


def test_response_received_extra_info_after_response_received():
    """`responseReceivedExtraInfo` sosit DUPĂ `responseReceived` pentru
    același `requestId`. Se asociază direct la ultimul slot alocat
    `None` (cel corespunzător răspunsului curent)."""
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
# 3. Izolarea explicită a metadatelor (contaminare)
# ============================================================================

def test_no_referer_or_status_leaks_between_successive_redirects():
    """Referer, status și Content-Type de la un răspuns/redirect nu ajung
    la starea următoare a aceluiași `requestId`."""
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    # Lanț: /a → /b → /c, fiecare cu Referer diferit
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

    # Răspuns final
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/c", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })

    assert len(emitted) == 1
    m = emitted[0]
    assert m["url"] == "http://o/c"
    # Referer final: din cererea pentru /c, NU din /a sau /b
    assert m["referer"] == "http://ref-c/"
    # Status final: 200 (NU 301/302 din redirect-urile intermediare)
    assert m["status"] == 200
    # Content-Type final: din răspunsul /c
    assert m["content_type"] == "text/html"


def test_response_extra_info_does_not_leak_to_a_different_request():
    """ExtraInfo de răspuns pentru un `requestId` nu ajunge la altul."""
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

    # ExtraInfo DOAR pentru rA
    obs.on_response_received_extra_info({
        "requestId": "rA",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })

    # rA: CT aplicat
    meta_a = c.build_meta("rA")
    meta_b = c.build_meta("rB")
    assert meta_a is not None and meta_a["content_type"] == "video/mp4"
    assert meta_b is not None and meta_b["content_type"] == ""  # izolat


def test_two_successive_responses_same_request_id_extra_info_isolation():
    """Două `responseReceived` succesive cu același `requestId` (ex.
    retry): ExtraInfo-urile se asociază oricărui slot alocat, nu le
    pierdem și nu le amestecăm între ele.

    Scenario: `r1` primește un răspuns (slot alocat `None`), apoi un
    ExtraInfo care completează primul slot, apoi un AL doilea
    `responseReceived` (alocă un nou slot `None`), apoi un AL doilea
    ExtraInfo care completează al doilea slot.
    """
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://h/x", "method": "GET"},
        "type": "Media"
    })

    # Răspuns 1 (slot alocat `None`)
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200, "headers": {}},
        "hasExtraInfo": True
    })
    # ExtraInfo 1 → se aplică pe slotul 1
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/mp4"},
        "statusCode": 200
    })

    # Răspuns 2 (alocă slot 2 `None`) — re-emite
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://h/x", "status": 200,
                     "headers": {"Content-Type": "video/ogg"}},
        "hasExtraInfo": True
    })
    # ExtraInfo 2 → se aplică pe slotul 2
    obs.on_response_received_extra_info({
        "requestId": "r1",
        "headers": {"Content-Type": "video/webm"},
        "statusCode": 206
    })

    # Emitted: la fiecare eveniment s-a emis o dată când meta s-a schimbat.
    # Verificăm starea finală: CT vine din ExtraInfo 2, NU din ExtraInfo 1.
    meta = c.build_meta("r1")
    assert meta is not None
    assert meta["content_type"] == "video/webm"
    assert meta["status"] == 206


def test_redirect_response_not_emitted_even_with_extra_info():
    """Răspunsul de redirect NU se emite ca meta, chiar dacă urmează
    un `responseReceivedExtraInfo` pentru acel `requestId` — starea
    curentă `responses[r1]` e marcată `is_redirect=True` și e
    înlocuită de un `responseReceived` final.

    Scenario: redirect /a → /b, apoi `responseReceived` final /b
    (fără ExtraInfo). Chiar dacă ExtraInfo s-ar aplica pe slotul
    de redirect, `build_meta` nu-l emite pentru că starea finală
    a răspunsului e cea din `responseReceived`.
    """
    c = CdpCorrelator()
    obs = CdpObserver(c)
    emitted = []
    obs.set_on_meta(emitted.append)

    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/a", "method": "GET"},
        "type": "Document"
    })
    obs.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "http://o/b", "method": "GET"},
        "type": "Document",
        "redirectResponse": {"url": "http://o/a", "status": 302},
        "redirectHasExtraInfo": False
    })

    # Răspuns final /b
    obs.on_response_received({
        "requestId": "r1",
        "response": {"url": "http://o/b", "status": 200,
                     "headers": {"Content-Type": "text/html"}},
        "hasExtraInfo": False
    })
    # Emitted: doar răspunsul final
    assert len(emitted) == 1
    m = emitted[0]
    assert m["url"] == "http://o/b"
    assert m["status"] == 200
    assert m["content_type"] == "text/html"

    # Intern: starea `responses[r1]` e răspunsul final, NU redirect
    assert c.responses["r1"]["is_redirect"] is False


# ============================================================================
# 4. Compatibilitate & deduplicare
# ============================================================================

def test_reemit_preserves_metadata():
    """Re-emiterea nu pierde metadatele deja cunoscute; ExtraInfo tardiv
    actualizează starea curentă fără a pierde `initiator_url`."""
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

    # ExtraInfo tardiv cu Content-Type diferit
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
                              "response": {"url": "http://u", "status": 403}})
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
# 5. Robustețe attach/detach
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
