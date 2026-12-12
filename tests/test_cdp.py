"""Teste pentru Pas 4: stabilizarea capturării CDP reale din Google Chrome.

Verifică:
- ambele ordini `requestWillBeSent` ↔ `requestWillBeSentExtraInfo`;
- ExtraInfo fără `initiator` (protocolul real);
- `responseReceived` cu `Content-Type` case-mix;
- ExtraInfo sosit *după* `responseReceived` (re-emitere candidatul);
- iframe-uri create *după* atașarea CDP (prin `Page.frameNavigated`);
- frame necunoscut → `frame_url` gol (NU inventat);
- deduplicare Playwright/CDP;
- URL mascat în mesajul emis către UI;
- eșecul `Network.enable` și curățarea sesiunii.

Fără browser real: payload-urile sintetice sunt *conforme* cu structura
reală CDP, nu cu structuri artificiale.
"""

import asyncio

import pytest

from tvtester.engine.candidates import CandidateCollector, is_candidate_response, mask_url
from tvtester.engine.cdp import CdpCorrelator, CdpObserver
from tvtester.models import StreamCandidate, Kind


# ============================================================================
# 1) Ordinea A: `requestWillBeSent` → `requestWillBeSentExtraInfo`
# ============================================================================

def test_order_a_request_then_extra_info():
    """Secvența normală: `requestWillBeSent` primul, apoi ExtraInfo.
    `initiator` e extras din `requestWillBeSent`; ExtraInfo aduce doar
    `referer` / `content-type` lipsă."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/s.m3u8", "method": "GET",
                    "headers": {"Accept": "*/*"}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/player.js"},
    })
    c.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "https://canale-tv.net/"},
        # `initiator` ABSENT — protocolul real nu îl trimite aici (cerința 2)
    })
    entry = c.requests["r1"]
    assert entry["url"] == "https://h/s.m3u8"
    assert entry["method"] == "GET"
    assert entry["initiator_url"] == "https://h/player.js"
    assert entry["referer"] == "https://canale-tv.net/"


# ============================================================================
# 2) Ordinea B: `requestWillBeSentExtraInfo` → `requestWillBeSent`
# ============================================================================

def test_order_b_extra_info_then_request():
    """ExtraInfo ajunge *prim* (ordine nedeterministă, cerința 1).
    `requestWillBeSent` merge metadatele fără a le pierde."""
    c = CdpCorrelator()
    # ExtraInfo întâi — creează intrare parțială
    c.on_request_extra_info({
        "requestId": "r1",
        "headers": {"Referer": "https://canale-tv.net/"},
    })
    # Apoi `requestWillBeSent` — merge URL/method/initiator
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/s.m3u8", "method": "GET",
                    "headers": {}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/player.js"},
    })
    entry = c.requests["r1"]
    assert entry["url"] == "https://h/s.m3u8"
    assert entry["method"] == "GET"
    assert entry["initiator_url"] == "https://h/player.js"
    # `referer` din ExtraInfo (venit primul) e păstrat
    assert entry["referer"] == "https://canale-tv.net/"


def test_order_b_extra_info_then_request_does_not_lose_metadata():
    """Dupa `requestWillBeSent`, niciun camp cunoscut nu e sters.
    (cerința 1, pas4: «Dacă ExtraInfo vine primul, `on_request_will_be_sent()`
    nu trebuie să reconstruiască intrarea pierzând metadatele existente.»)"""
    c = CdpCorrelator()
    c.on_request_extra_info({
        "requestId": "r2",
        "headers": {
            "Referer": "https://canale-tv.net/",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    })
    c.on_request_will_be_sent({
        "requestId": "r2",
        "request": {"url": "https://h/x.htm", "method": "POST", "headers": {}},
        "type": "XHR",
        "initiator": {"type": "userInteraction"},
    })
    entry = c.requests["r2"]
    assert entry["url"] == "https://h/x.htm"
    assert entry["method"] == "POST"
    # `referer` și `content_type` din ExtraInfo (prim) au rămas
    assert entry["referer"] == "https://canale-tv.net/"
    assert entry["content_type"] == "application/x-www-form-urlencoded"


# ============================================================================
# 3) ExtraInfo fără `initiator` (protocolul real)
# ============================================================================

def test_extra_info_has_no_initiator_field_in_real_protocol():
    """ExtraInfo conține `headers` / `cookieHeader` / `headersOfLength`.
    NU conține `initiator`. Verificăm că `on_request_extra_info` nu
    citește `initiator` din ExtraInfo (nu e inventat)."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/x", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/real.js"},
    })
    # ExtraInfo *fără* initiator (conform protocolului)
    c.on_request_extra_info({
        "requestId": "r",
        "headers": {"Referer": "https://r/"},
        "cookieHeader": "session=abc",   # SE IGNORĂ
    })
    assert c.requests["r"]["initiator_url"] == "https://h/real.js"  # păstrat din request
    assert c.requests["r"]["referer"] == "https://r/"
    # Cookie NU a fost păstrat
    assert "cookie" not in {k.lower() for k in c.requests["r"]}


# ============================================================================
# 4) `responseReceived` cu `Content-Type` case-mix
# ============================================================================

def test_response_received_content_type_case_insensitive():
    """`Content-Type` poate veni ca `Content-Type` sau `content-type`."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": None,
    })
    meta = c.on_response_received({
        "requestId": "r",
        "type": "XHR",
        "frameId": "MAIN",
        "response": {
            "url": "https://h/s.m3u8",
            "status": 200,
            "headers": {"Content-Type": "application/vnd.apple.mpegurl"},
        },
    })
    assert meta["content_type"] == "application/vnd.apple.mpegurl"


def test_response_received_mixed_case_headers():
    """Headeri cu `Content-Type` (mare) și `content-type` (mic) — ambii
    recunoscuți."""
    c = CdpCorrelator()
    meta = c.on_response_received({
        "requestId": "r",
        "type": "Media",
        "frameId": "F",
        "response": {
            "url": "https://h/live.ts",
            "status": 200,
            "headers": {"content-type": "video/MP2T"},   # `MP2T` cu majuscule
        },
    })
    assert meta["content_type"].lower() == "video/mp2t"
    assert meta["resource_type"] == "media"


# ============================================================================
# 5) ExtraInfo sosit *după* `responseReceived` (cerința 4, pas4)
# ============================================================================

def test_extra_info_after_response_received_reemits():
    """`responseReceived` emite candidatul *fără* referer (ExtraInfo nu a
    sosit încă). Apoi ExtraInfo ajunge → observatorul re-emite candidatul
    completat, și `Capture._on_cdp_meta` îl completează prin `enrich`."""
    obs = CdpObserver(CdpCorrelator())
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)

    # `requestWillBeSent` + `responseReceived` (fără ExtraInfo încă)
    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": None,
    })
    obs._on_response_received({
        "requestId": "r",
        "type": "XHR",
        "frameId": "MAIN",
        "response": {"url": "https://h/s.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    # Prima emitere: fără referer
    assert len(emitted) == 1
    assert emitted[0]["referer"] == ""

    # Acum ExtraInfo ajunge → re-emitere cu referer
    obs._on_request_extra_info({
        "requestId": "r",
        "headers": {"Referer": "https://canale-tv.net/"},
    })
    # A doua emitere: cu referer
    assert len(emitted) == 2
    assert emitted[1]["referer"] == "https://canale-tv.net/"


def test_extra_info_reemission_dedupes_with_playwright():
    """Re-emisarea ExtraInfo NU adaugă un candidat duplicat în
    `CandidateCollector` — `enrich` merge pe URL."""
    obs = CdpObserver(CdpCorrelator())
    col = CandidateCollector()

    def cb(meta):
        if not meta["url"]:
            return
        candidate = StreamCandidate(
            url=meta["url"], referer=meta.get("referer", ""),
            method=meta.get("method", "GET"), status=200,
            content_type=meta.get("content_type", ""),
            resource_type=meta.get("resource_type", "unknown"),
            frame_url=meta.get("frame_url", ""),
            initiator_url=meta.get("initiator_url", ""),
        )
        col.enrich(candidate)

    obs.set_on_meta(cb)

    # Playwright a păstrat deja URL-ul
    col.add(StreamCandidate(
        url="https://h/s.m3u8", referer="", method="GET", status=200,
        content_type="application/vnd.apple.mpegurl", resource_type="xhr",
        frame_url="", initiator_url="",
    ))

    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "F",
        "response": {"url": "https://h/s.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    obs._on_request_extra_info({
        "requestId": "r", "headers": {"Referer": "https://canale-tv.net/"},
    })

    # Un singur candidat (dedup pe URL), referer completat
    assert len(col) == 1
    assert col.candidates[0].referer == "https://canale-tv.net/"


# ============================================================================
# 5b) Pas5 — emisia SE FACE DOAR după un răspuns real (cerințele A–E)
# ============================================================================

def _drive(obs, req_will_be_sent, extra_info, response):
    """Rulează secvența de handleri și colectează metadatele emise."""
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)
    obs._on_request_will_be_sent(req_will_be_sent)
    obs._on_request_extra_info(extra_info)
    obs._on_response_received(response)
    return emitted


def test_A_no_candidate_before_response_received():
    """(A) `requestWillBeSent → requestWillBeSentExtraInfo` FĂRĂ
    `responseReceived`: nu se emite niciun candidat prematur.
    Apoi `responseReceived` → un singur candidat, cu statusul REAL."""
    obs = CdpObserver(CdpCorrelator())
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)

    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_request_extra_info({
        "requestId": "r", "headers": {"Referer": "https://canale-tv.net/"},
    })
    # Înainte de responseReceived: NIMIC emis
    assert emitted == []

    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "MAIN",
        "response": {"url": "https://h/s.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    # Un singur candidat, cu statusul real
    assert len(emitted) == 1
    assert emitted[0]["status"] == 200
    assert emitted[0]["referer"] == "https://canale-tv.net/"


def test_B_403_does_not_create_fals_candidate():
    """(B) Răspuns 403: `requestWillBeSent → ExtraInfo → responseReceived(403)`.
    Nu se creează niciun candidat cu status 200 (nici altul)."""
    obs = CdpObserver(CdpCorrelator())
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)

    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_request_extra_info({
        "requestId": "r", "headers": {"Referer": "https://canale-tv.net/"},
    })
    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "MAIN",
        "response": {"url": "https://h/s.m3u8", "status": 403,
                    "headers": {"content-type": "text/html"}},
    })
    # Niciun candidat pentru un 403
    assert emitted == []


def test_C_extra_info_after_response_completes_without_loss():
    """(C) `requestWillBeSent → responseReceived → ExtraInfo`:
    - candidatul inițial e emis o singură dată;
    - referer-ul e completat ulterior;
    - status/URL/frame_url/Content-Type real nu se pierd."""
    obs = CdpObserver(CdpCorrelator())
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)

    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "EMBED",
        "response": {"url": "https://h/s.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    first = dict(emitted[0])
    assert first["status"] == 200

    obs._on_request_extra_info({
        "requestId": "r", "headers": {"Referer": "https://canale-tv.net/"},
    })
    # Re-emitere completată:
    assert len(emitted) == 2
    reem = emitted[1]
    assert reem["referer"] == "https://canale-tv.net/"
    # Status, URL, frame_url, content_type REAL (nu 200 inventat, nu "" gol)
    assert reem["status"] == 200
    assert reem["url"] == "https://h/s.m3u8"
    assert reem["content_type"] == "application/vnd.apple.mpegurl"
    # `frame_url` e din frameId-ul real (aici EMBED, necunoscut → "")
    assert reem["frame_url"] == ""


def test_D_redirect_extrinfo_not_contaminating_later_response():
    """(D) Redirect: ExtraInfo asociat cererii anterioare (generația 0) nu
    contaminează răspunsul de la generația 1."""
    obs = CdpObserver(CdpCorrelator())
    emitted: list[dict] = []
    obs.set_on_meta(emitted.append)

    # Cererea inițială (generația 0) + răspunsul ei
    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/old.m3u8", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "MAIN",
        "response": {"url": "https://h/old.m3u8", "status": 302, "headers": {}},
    })
    n_after_first = len(emitted)

    # Redirect: același requestId, generația 1
    obs._on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/new.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    # Un ExtraInfo vechi (ar fi fost al generației 0) nu trebuie să emită
    # nimic pentru generația 1.
    obs._on_request_extra_info({
        "requestId": "r", "headers": {"Referer": "https://old/old-referer/"},
    })
    # ExtraInfo vechi nu a emis nimic prematur (generația nu coincide încă
    # cu un răspuns de generația 1)
    assert len(emitted) == n_after_first

    # Acum răspunsul real de la generația 1:
    obs._on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "MAIN",
        "response": {"url": "https://cdn/new.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    assert len(emitted) == n_after_first + 1
    last = emitted[-1]
    # URL-ul e cel nou (generația 1), nu vechiul
    assert last["url"] == "https://cdn/new.m3u8"
    # Referer-ul vechi (din ExtraInfo generația 0) NU e asociat răspunsului
    # nou doar pentru că URL-ul e la fel — e păstrat doar dacă cererea generației
    # 1 l-a avut. Aici cererea 1 nu avea referer → rămâne gol.
    assert last["referer"] == ""


def test_E_two_request_ids_same_url_do_not_mix():
    """(E) Două requestId-uri diferite pentru același URL: statusurile și
    metadatele nu se amestecă. Dedup-ul după URL rămâne compatibil cu
    `CandidateCollector`."""
    obs = CdpObserver(CdpCorrelator())
    col = CandidateCollector()

    def cb(meta):
        candidate = StreamCandidate(
            url=meta["url"], referer=meta.get("referer", ""),
            method=meta.get("method", "GET"), status=meta.get("status", 0),
            content_type=meta.get("content_type", ""),
            resource_type=meta.get("resource_type", "unknown"),
            frame_url=meta.get("frame_url", ""),
            initiator_url=meta.get("initiator_url", ""),
        )
        col.enrich(candidate)

    obs.set_on_meta(cb)

    # Cererea 1: URL X, status 200
    obs._on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_response_received({
        "requestId": "r1", "type": "XHR", "frameId": "F",
        "response": {"url": "https://h/s.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    # Cererea 2: același URL, dar alt requestId, status 404
    obs._on_request_will_be_sent({
        "requestId": "r2",
        "request": {"url": "https://h/s.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    obs._on_response_received({
        "requestId": "r2", "type": "XHR", "frameId": "F",
        "response": {"url": "https://h/s.m3u8", "status": 404,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    # Un singur candidat (dedup pe URL), cu statusul 200 (primul real),
    # NU contaminat de 404.
    assert len(col) == 1
    assert col.candidates[0].status == 200


# ============================================================================
# 5c) Pas5 — detașarea CDP: `session.detach()` se încearcă chiar dacă
#     `Network.disable` / `Page.disable` eșuează (cerința 5)
# ============================================================================

class _FlakySession(_FakeSession):
    """Sesiune care eșuează la `Network.disable` (dar nu la `detach`)."""

    def __init__(self):
        super().__init__()
        self.disable_failed = False
        self.detach_calls = 0

    async def send(self, method):
        if method == "Network.disable":
            raise RuntimeError("Network.disable failed")
        if method == "Page.disable":
            raise RuntimeError("Page.disable failed")

    async def detach(self):
        self.detach_calls += 1
        self.detached = True


def test_detach_still_calls_session_detach_when_disable_fails():
    """Chiar dacă `Network.disable` / `Page.disable` eșuează,
    `session.detach()` SE ÎNCERCĂ (cerința 5, pas5)."""
    async def run():
        fake = _FlakySession()
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        assert await obs.attach(ctx, page=None) is True

        await obs.detach()
        # `detach()` a fost apelat, deși `disable` a eșuat
        assert fake.detach_calls == 1
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


def test_detach_idempotent_even_with_failures():
    async def run():
        fake = _FlakySession()
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        await obs.attach(ctx, page=None)
        await obs.detach()
        await obs.detach()  # a doua oară: no-op
        assert fake.detach_calls == 1     # nu e re-apelat
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


# ============================================================================
# 6) Iframe creat *după* atașarea CDP (cerința 3, pas4)
# ============================================================================

def test_frame_navigated_updates_frame_url_mapping():
    """`Page.frameNavigated` actualizează maparea `frameId` → URL.
    Un iframe creat *după* atașarea CDP e corelat corect."""
    c = CdpCorrelator()
    # Frame principal cunoscut la atașare
    c.set_frames([{"frameId": "MAIN", "url": "https://canale-tv.net/"}])

    # Iframe creat ulterior: `Page.frameNavigated`
    c.on_frame_navigated({
        "frame": {"id": "EMBED", "url": "https://embed.canale-tv.net/p.html"},
        "loaderId": "L",
    })

    # Candidatul cerut din iframe → `frame_url` corelat
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/x.m3u8", "method": "GET", "headers": {}},
        "type": "XHR", "initiator": None,
    })
    meta = c.on_response_received({
        "requestId": "r", "type": "XHR", "frameId": "EMBED",
        "response": {"url": "https://cdn/x.m3u8", "status": 200,
                    "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    assert meta["frame_url"] == "https://embed.canale-tv.net/p.html"


def test_frame_navigated_updates_existing_frame_url():
    """Navigarea unui iframe *existent* actualizează URL-ul său."""
    c = CdpCorrelator()
    c.set_frames([
        {"frameId": "MAIN", "url": "https://canale-tv.net/"},
        {"frameId": "EMBED", "url": "https://old/embed.html"},
    ])
    # Iframe-ul navighează
    c.on_frame_navigated({
        "frame": {"id": "EMBED", "url": "https://new/embed.html"},
    })
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/x.ts", "method": "GET", "headers": {}},
        "type": "Media", "initiator": None,
    })
    meta = c.on_response_received({
        "requestId": "r", "type": "Media", "frameId": "EMBED",
        "response": {"url": "https://cdn/x.ts", "status": 200,
                    "headers": {"content-type": "video/mp2t"}},
    })
    assert meta["frame_url"] == "https://new/embed.html"  # URL-ul nou, nu vechiul


def test_unknown_frame_id_yields_empty_url():
    """Frame necunoscut → `frame_url` gol (cerința: NU inventa)."""
    c = CdpCorrelator()
    c.set_frames([{"frameId": "MAIN", "url": "https://canale-tv.net/"}])
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/x.ts", "method": "GET", "headers": {}},
        "type": "Media", "initiator": None,
    })
    meta = c.on_response_received({
        "requestId": "r", "type": "Media", "frameId": "GHOST",
        "response": {"url": "https://cdn/x.ts", "status": 200,
                    "headers": {"content-type": "video/mp2t"}},
    })
    assert meta["frame_url"] == ""


# ============================================================================
# 7) Deduplicare Playwright/CDP
# ============================================================================

def test_playwright_then_cdp_enrich_does_not_duplicate():
    col = CandidateCollector()
    col.add(StreamCandidate(
        url="https://h/manifest.m3u8", referer="https://canale-tv.net/",
        method="GET", status=200, content_type="application/vnd.apple.mpegurl",
        resource_type="xhr", frame_url="", initiator_url="",
    ))
    col.enrich(StreamCandidate(
        url="https://h/manifest.m3u8", referer="",
        method="GET", status=200, content_type="application/vnd.apple.mpegurl",
        resource_type="xhr", frame_url="https://embed/p.html",
        initiator_url="https://h/player.js",
    ))
    assert len(col) == 1
    only = next(c for c in col.candidates if c.url.endswith(".m3u8"))
    assert only.initiator_url == "https://h/player.js"
    assert only.frame_url == "https://embed/p.html"
    assert only.referer == "https://canale-tv.net/"  # păstrat din Playwright


# ============================================================================
# 8) URL mascat în mesajul emis către UI (cerința 5, pas4)
# ============================================================================

def test_masked_url_in_emitted_message():
    """URL-uri cu tokenuri sunt mascate în mesajul de log, dar păstrate
    intacte în structura internă (pentru pasul FFprobe)."""
    url = "https://cdn.akamaisqli.site/live/digi-sport-1.htm?token=SECRET&sig=xyz"
    masked = mask_url(url)
    assert "SECRET" not in masked
    assert "xyz" not in masked
    assert "token=***" in masked
    # URL-ul original e intact (pentru validare)
    assert "token=SECRET" in url


def test_candidate_dicts_mask_urls():
    """`_candidate_dicts` (din `canale_tv.py`) maschează URL-urile de
    afișare, păstrând `url_full`."""
    from tvtester.sources.canale_tv import CanaleTvMixin
    from tvtester.engine.capture import Capture

    cap = Capture()
    cap._candidates.add(StreamCandidate(
        url="https://cdn.x/live.htm?token=abc", referer="https://r/",
        method="GET", status=200, content_type="text/html",
        resource_type="xhr", frame_url="", initiator_url="https://p.js",
    ))
    cands = CanaleTvMixin._candidate_dicts(cap)
    assert len(cands) == 1
    # `url` e mascat
    assert "abc" not in cands[0]["url"]
    assert "token=***" in cands[0]["url"]
    # `url_full` e intact
    assert "token=abc" in cands[0]["url_full"]
    # Mesajul de log nu conține tokenul
    msg = CanaleTvMixin._candidate_message(cands)
    assert "abc" not in msg


# ============================================================================
# 9) Eșecul atașării CDP (cerința 6, pas4)
# ============================================================================

class _FakeSession:
    def __init__(self, network_enable_fails=False, page_enable_fails=False):
        self.network_enable_fails = network_enable_fails
        self.page_enable_fails = page_enable_fails
        self.handlers: dict[str, list] = {}
        self.disabled = False
        self.detached = False

    def on(self, name, cb):
        self.handlers.setdefault(name, []).append(cb)

    def remove_listener(self, name, cb):
        lst = self.handlers.get(name, [])
        if cb in lst:
            lst.remove(cb)

    async def send(self, method):
        if method == "Network.enable" and self.network_enable_fails:
            raise RuntimeError("Network.enable failed")
        if method == "Page.enable" and self.page_enable_fails:
            raise RuntimeError("Page.enable failed")
        if method in ("Network.disable", "Page.disable"):
            self.disabled = True

    async def detach(self):
        self.detached = True


class _FakeContext:
    def __init__(self, session, fails_new_cdp=False):
        self.session = session
        self.fails_new_cdp = fails_new_cdp

    async def new_cdp_session(self, page):
        if self.fails_new_cdp:
            raise RuntimeError("new_cdp_session failed")
        return self.session


def test_attach_fails_when_network_enable_fails():
    """`Network.enable` eșuează → sesiunea e curățată, `attach` returnează
    `False`, observatorul nu are sesiune activă."""
    async def run():
        fake = _FakeSession(network_enable_fails=True)
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        ok = await obs.attach(ctx, page=None)
        assert ok is False
        assert fake.detached is True      # sesiunea a fost curățată
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


def test_attach_succeeds_when_page_enable_fails_but_network_works():
    """`Page.enable` eșec nu e fatal (frameratele rămân `""`); `Network.enable`
    funcționează → `attach` returnează `True`."""
    async def run():
        fake = _FakeSession(page_enable_fails=True)
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        ok = await obs.attach(ctx, page=None)
        assert ok is True
        assert obs.session is fake

    asyncio.new_event_loop().run_until_complete(run())


def test_attach_fails_when_new_cdp_session_fails():
    async def run():
        ctx = _FakeContext(session=None, fails_new_cdp=True)
        obs = CdpObserver(CdpCorrelator())
        ok = await obs.attach(ctx, page=None)
        assert ok is False
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


def test_detach_clears_session_and_unsubscribes():
    async def run():
        fake = _FakeSession()
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        assert await obs.attach(ctx, page=None) is True
        assert "Network.responseReceived" in fake.handlers
        assert "Page.frameNavigated" in fake.handlers

        await obs.detach()
        assert obs.session is None
        assert all(not lst for lst in fake.handlers.values())

    asyncio.new_event_loop().run_until_complete(run())


def test_detach_is_idempotent():
    async def run():
        fake = _FakeSession()
        ctx = _FakeContext(fake)
        obs = CdpObserver(CdpCorrelator())
        await obs.attach(ctx, page=None)
        await obs.detach()
        await obs.detach()
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


# ============================================================================
# 10) Contractul manual-open (cerința: deschiderea manuală nu afectează
#     verdictul playerului)
# ============================================================================

def test_kind_candidates_is_separate_from_verdict():
    assert Kind.CANDIDATES == "CANDIDATES"
    assert Kind.CANDIDATES != Kind.VERDICT
    assert Kind.CANDIDATES != Kind.STREAM


def test_stream_candidate_is_immutable():
    s = StreamCandidate(url="u", referer="r", method="GET", status=200,
                       content_type="c", resource_type="xhr",
                       frame_url="", initiator_url="")
    assert s.initiator_url == ""
    with pytest.raises(AttributeError):
        s.url = "mutated"


# ============================================================================
# 11) HLS/DASH compatibilitate
# ============================================================================

def test_manifest_and_segment_are_still_captured():
    col = CandidateCollector()
    col.add(StreamCandidate(
        url="https://h/index.m3u8", referer="https://r/", method="GET",
        status=200, content_type="application/vnd.apple.mpegurl",
        resource_type="xhr", frame_url="", initiator_url="",
    ))
    col.add(StreamCandidate(
        url="https://h/init.m4s", referer="https://r/", method="GET",
        status=200, content_type="video/iso.segment",
        resource_type="media", frame_url="", initiator_url="",
    ))
    assert len(col) == 2
    assert is_candidate_response("xhr", "application/vnd.apple.mpegurl",
                                 "/index.m3u8", 200) is True
    assert is_candidate_response("media", "video/iso.segment",
                                 "/init.m4s", 200) is True
