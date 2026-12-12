"""Teste pentru Pas 3: corelarea CDP pe structuri *reale* de evenimente.

Constrângere (cerința „Teste obligatorii”): payload-urile trebuie să fie
conforme cu structura reală CDP, nu payload-urile artificiale cu
`params.type` folosite de testele din pasul 2.

Structuri reale (din documentația CDP / Chrome DevTools Protocol):

  `Network.requestWillBeSent`:
    {
      "requestId": "1234.5",
      "loaderId": "DEF6CD93",
      "documentURL": "https://canale-tv.net/",
      "request": {
        "url": "https://cdn.akamaisqli.site/live/digi-sport-1.htm",
        "method": "GET",
        "headers": {
          "Accept": "*/*",
          "Referer": "https://canale-tv.net/",
          "User-Agent": "..."
        },
        "initialPriority": "High"
      },
      "type": "XHR",
      "initiator": {
        "type": "script",
        "url": "https://embed.canale-tv.net/player.js"
      },
      "wallTime": 1730000000.0,
      "hasUserGesture": true
    }

  `Network.requestWillBeSentExtraInfo`:
    {
      "requestId": "1234.5",
      "headers": {
        "Accept": "*/*",
        "referer": "https://canale-tv.net/",
        "content-type": "text/plain"
      },
      "cookieHeader": "session=abc; user=xyz",   # SE IGNORĂ (cerința E)
      "headersOfLength": 0,
      "initiator": {
        "type": "script",
        "url": "https://embed.canale-tv.net/player.js"
      }
    }

  `Network.responseReceived`:
    {
      "requestId": "1234.5",
      "loaderId": "DEF6CD93",
      "type": "XHR",                # la top-level, NU sub `params`
      "wallTime": 1730000000.5,
      "initiator": {...},
      "response": {
        "url": "https://cdn.akamaisqli.site/live/digi-sport-1.htm",
        "status": 200,
        "statusText": "OK",
        "headers": {
          "Content-Type": "text/html; charset=utf-8",
          "content-length": "1234"
        },
        "mime": "text/html",
        "connectionId": 42
      },
      "frameId": "A1B2C3D4",
      "processId": 1,
      "timestamp": 1730000000.5
    }

  Redirect: același `requestId`, `request.url` schimbat, `initiator` păstrat
  din prima cerere.
"""

import asyncio
import pytest

from tvtester.engine.candidates import CandidateCollector, is_candidate_response, mask_url
from tvtester.engine.cdp import CdpCorrelator, CdpObserver
from tvtester.models import StreamCandidate, Kind


# ============================================================================
# 1) `requestWillBeSent` cu structura reală
# ============================================================================

def test_request_will_be_sent_real_payload():
    """Structura reală: `request.url`, `request.method`, `request.headers`
    (case-mixed), `type` la top-level, `initiator` dict cu `url`."""
    c = CdpCorrelator()
    event = {
        "requestId": "r1",
        "loaderId": "L1",
        "documentURL": "https://canale-tv.net/",
        "request": {
            "url": "https://cdn.akamaisqli.site/live/digi-sport-1.htm?token=abc",
            "method": "GET",
            "headers": {
                "Accept": "*/*",
                "Referer": "https://canale-tv.net/",   # `Referer` (capital)
                "User-Agent": "Mozilla/5.0",
            },
        },
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://embed.canale-tv.net/player.js"},
        "wallTime": 1730000000.0,
        "hasUserGesture": True,
    }
    c.on_request_will_be_sent(event)
    entry = c.requests["r1"]
    assert entry["url"].endswith(".htm?token=abc")
    assert entry["method"] == "GET"
    # `Referer` cu R mare e citit corect (case-insensitive)
    assert entry["referer"] == "https://canale-tv.net/"
    # `initiator.url` e extras corect
    assert entry["initiator_url"] == "https://embed.canale-tv.net/player.js"
    # `type` la top-level
    assert entry["resource_type"] == "XHR"
    # `Content-Type` lipsește din headers de request => gol
    assert entry["content_type"] == ""


def test_request_will_be_sent_lowercase_referer():
    """Headerul `referer` (toate mici) e de asemenea acceptat (case-insensitive)."""
    c = CdpCorrelator()
    event = {
        "requestId": "r",
        "request": {
            "url": "https://h/x", "method": "GET",
            "headers": {"referer": "https://canale-tv.net/"},
        },
        "type": "Document",
        "initiator": None,
    }
    c.on_request_will_be_sent(event)
    assert c.requests["r"]["referer"] == "https://canale-tv.net/"


# ============================================================================
# 2) `requestWillBeSentExtraInfo` — handler separat, NU șterge
# ============================================================================

def test_extra_info_does_not_override_request_will_be_sent():
    """ExtraInfo *completează* `requestWillBeSent`, nu îl suprascrie.

    Dacă `requestWillBeSent` a setat deja `url`, `method`, `initiator_url`,
    ExtraInfo nu le șterge (cerința 1 din pas3).
    """
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/first.m3u8", "method": "GET",
                    "headers": {"Referer": "https://canale-tv.net/"}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    # ExtraInfo venite *după* requestWillBeSent:
    c.on_request_extra_info({
        "requestId": "r1",
        "headers": {"content-type": "application/x-www-form-urlencoded",
                    "Accept": "*/*"},
        "cookieHeader": "session=abc; user=xyz",   # SE IGNORĂ (cerința E)
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    entry = c.requests["r1"]
    # URL, metodă, initiator, referer rămân neschimbate
    assert entry["url"] == "https://h/first.m3u8"
    assert entry["method"] == "GET"
    assert entry["initiator_url"] == "https://h/orig.js"
    assert entry["referer"] == "https://canale-tv.net/"
    # `content-type` a fost completat din ExtraInfo (nu exista la requestWillBeSent)
    assert entry["content_type"] == "application/x-www-form-urlencoded"


def test_extra_info_with_unknown_request_creates_partial_entry():
    """Dacă ExtraInfo ajunge *înainte* de `requestWillBeSent` (rare, dar
    posibil), se creează o intrare parțială; `requestWillBeSent` va
    completa restul."""
    c = CdpCorrelator()
    c.on_request_extra_info({
        "requestId": "rX",
        "headers": {"referer": "https://r/"},
        "cookieHeader": "should-not-leak=1",
        "initiator": {"type": "script", "url": "https://h/x.js"},
    })
    assert c.requests["rX"]["referer"] == "https://r/"
    assert c.requests["rX"]["initiator_url"] == "https://h/x.js"
    # `url` e încă gol (nicio `requestWillBeSent` încă)
    assert c.requests["rX"]["url"] == ""


def test_extra_info_does_not_leak_cookie_header():
    """`cookieHeader` e ignorat explicit (cerința E, pas3)."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/x", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": None,
    })
    c.on_request_extra_info({
        "requestId": "r",
        "headers": {"cookie": "secret=abc", "set-cookie": "x=y",
                    "authorization": "Bearer tok",
                    "referer": "https://r/"},
        "cookieHeader": "secret=abc",
    })
    entry = c.requests["r"]
    # Doar referer e păstrat; cookie/set-cookie/authorization NU
    assert entry["referer"] == "https://r/"
    assert "cookie" not in {k.lower() for k in entry}
    assert "authorization" not in {k.lower() for k in entry}


# ============================================================================
# 3) `responseReceived` cu structura reală
# ============================================================================

def test_response_received_real_payload():
    """`type` la top-level, `response.url/status/headers`, `frameId`."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/s.m3u8", "method": "GET",
                    "headers": {"Referer": "https://canale-tv.net/"}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/player.js"},
    })
    event = {
        "requestId": "r",
        "loaderId": "L",
        "type": "XHR",
        "wallTime": 1730000000.5,
        "response": {
            "url": "https://h/s.m3u8",
            "status": 200,
            "statusText": "OK",
            "headers": {"Content-Type": "application/vnd.apple.mpegurl",
                        "content-length": "1234"},
            "mime": "application/vnd.apple.mpegurl",
        },
        "frameId": "A1B2",
        "processId": 1,
        "timestamp": 1730000000.5,
    }
    meta = c.on_response_received(event)
    assert meta is not None
    assert meta["url"] == "https://h/s.m3u8"
    assert meta["status"] == 200
    assert meta["method"] == "GET"
    # `resource_type` vine din `type` la top-level (nu din `params`)
    assert meta["resource_type"] == "xhr"
    # `content_type` e de la `response.headers` (case-insensitive)
    assert meta["content_type"] == "application/vnd.apple.mpegurl"
    # `referer` e corelat din `requestWillBeSent`
    assert meta["referer"] == "https://canale-tv.net/"
    # `initiator_url` e păstrat
    assert meta["initiator_url"] == "https://h/player.js"


def test_response_received_unknown_request_yields_partial_meta():
    """Dacă `requestWillBeSent` nu a fost văzut, metadatele sunt parțiale
    (cerința: NU inventa valori)."""
    c = CdpCorrelator()
    meta = c.on_response_received({
        "requestId": "never-seen",
        "type": "Media",
        "frameId": "F",
        "response": {"url": "https://h/live.ts", "status": 200,
                    "headers": {"Content-Type": "video/mp2t"}},
    })
    assert meta is not None
    assert meta["url"] == "https://h/live.ts"
    assert meta["method"] == "GET"  # implicit
    assert meta["resource_type"] == "media"
    assert meta["referer"] == ""     # NU e inventat
    assert meta["initiator_url"] == ""


def test_response_received_no_url_returns_none():
    c = CdpCorrelator()
    assert c.on_response_received({"requestId": "r", "response": {"url": ""}}) is None


# ============================================================================
# 4) Redirect — păstrarea initiator-ului și a metadatelor inițiale
# ============================================================================

def test_redirect_preserves_initial_initiator_and_method():
    """La redirect, CDP re-emite `requestWillBeSent` cu același `requestId`.
    `initiator_url` și `method` se păstrează din prima cerere (cerința 5)."""
    c = CdpCorrelator()
    # Prima cerere (la `https://h/old.htm`):
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/old.htm", "method": "POST",
                    "headers": {"Referer": "https://r/"}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    # Redirect-ul — același `requestId`, URL-ul nou, `initiator` absent:
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn.new/redirected.m3u8", "method": "GET",
                    "headers": {}},
        "type": "XHR",
        "initiator": None,   # redirect-ul nu mai are initiator
    })
    entry = c.requests["r"]
    # URL e cel nou (cel din redirect)
    assert entry["url"] == "https://cdn.new/redirected.m3u8"
    # `initiator_url` e păstrat din prima cerere
    assert entry["initiator_url"] == "https://h/orig.js"
    # `redirected_from` arată de unde a pornit
    assert entry["redirected_from"] == "https://h/old.htm"
    # Metoda: a doua cerere e GET (redirect-ul schimbă methodul la GET,
    # e normal) — păstrăm ce a trimis CDP, nu forțăm.
    assert entry["method"] == "GET"


def test_redirect_preserves_referer_when_new_request_has_no_referer():
    """Dacă redirect-ul nu mai are `Referer`, e păstrat din prima cerere."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/a", "method": "GET",
                    "headers": {"Referer": "https://canale-tv.net/"}},
        "type": "XHR",
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/b", "method": "GET",
                    "headers": {}},   # fără referer
        "type": "XHR",
        "initiator": None,
    })
    assert c.requests["r"]["referer"] == "https://canale-tv.net/"


# ============================================================================
# 5) `frameId` ↔ URL — corelarea prin `Page.getFrameTree`
# ============================================================================

def test_frame_id_resolution_with_known_frame():
    """Dacă `set_frames` e apelat cu frame-urile cunoscute, `frame_url` e
    completat (cerința 4: NU inventa — doar corelează ce știm)."""
    c = CdpCorrelator()
    c.set_frames([
        {"frameId": "MAIN", "url": "https://canale-tv.net/"},
        {"frameId": "EMBED", "url": "https://embed.canale-tv.net/p.html"},
    ])
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/x.m3u8", "method": "GET", "headers": {}},
        "type": "XHR",
        "initiator": None,
    })
    meta = c.on_response_received({
        "requestId": "r",
        "type": "XHR",
        "frameId": "EMBED",
        "response": {"url": "https://cdn/x.m3u8", "status": 200,
                    "headers": {"Content-Type": "application/vnd.apple.mpegurl"}},
    })
    assert meta["frame_url"] == "https://embed.canale-tv.net/p.html"


def test_frame_id_unknown_yields_empty_url():
    """Dacă `frameId` nu e cunoscut, `frame_url` e '' (cerința 4: NU inventa)."""
    c = CdpCorrelator()
    c.set_frames([{"frameId": "MAIN", "url": "https://canale-tv.net/"}])
    c.on_response_received({"requestId": "r", "type": "Document",
                           "frameId": "UNKNOWN",
                           "response": {"url": "https://h/x", "status": 200,
                                       "headers": {}}})
    # Nu verificăm return-ul (e parțial); verificăm că nu e inventat:
    c2 = CdpCorrelator()
    c2.on_response_received({"requestId": "r", "type": "Document",
                             "frameId": "GHOST",
                             "response": {"url": "https://h/x", "status": 200,
                                         "headers": {}}})
    # `frame_url` al metadatelor e '' (fără `set_frames`)
    meta = c2.on_response_received({"requestId": "r", "type": "Document",
                                    "frameId": "GHOST",
                                    "response": {"url": "https://h/x", "status": 200,
                                                "headers": {}}})
    assert meta["frame_url"] == ""


# ============================================================================
# 6) Deduplicare Playwright ↔ CDP
# ============================================================================

def test_playwright_then_cdp_enrich_does_not_duplicate():
    """Playwright a păstrat deja URL-ul; CDP `enrich` îl completează cu
    `initiator_url` / `frame_url` fără să adauge duplicat."""
    col = CandidateCollector()
    col.add(StreamCandidate(
        url="https://h/manifest.m3u8", referer="https://canale-tv.net/",
        method="GET", status=200, content_type="application/vnd.apple.mpegurl",
        resource_type="xhr", frame_url="", initiator_url="",
    ))
    # CDP aude același URL cu un initiator:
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


def test_cdp_only_no_playwright_record_adds_new_candidate():
    """Dacă CDP vede un URL pe care Playwright nu l-a păstrat, e adăugat."""
    col = CandidateCollector()
    col.enrich(StreamCandidate(
        url="https://h/y.htm", referer="", method="GET", status=200,
        content_type="text/html", resource_type="xhr",
        frame_url="", initiator_url="https://h/click.js",
    ))
    assert len(col) == 1
    assert col.candidates[0].initiator_url == "https://h/click.js"


def test_cdp_4xx_and_empty_are_dropped():
    col = CandidateCollector()
    col.enrich(StreamCandidate(url="https://h/dead.ts", referer="",
                              method="GET", status=404, content_type="video/mp2t",
                              resource_type="xhr", frame_url="", initiator_url=""))
    col.enrich(StreamCandidate(url="", referer="", method="GET", status=200,
                              content_type="video/mp2t", resource_type="xhr",
                              frame_url="", initiator_url=""))
    assert len(col) == 0


# ============================================================================
# 7) Eșecul `Network.enable` — curățarea sesiunii
# ============================================================================

class _FakeSession:
    """Simulează o sesiune CDP cu `send` / `on` / `remove_listener` / `detach`."""

    def __init__(self, network_enable_fails=False):
        self.network_enable_fails = network_enable_fails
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
        if method == "Network.disable":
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
    `False` (cerința 6, pas3)."""
    async def run():
        fake_session = _FakeSession(network_enable_fails=True)
        ctx = _FakeContext(fake_session)
        obs = CdpObserver(CdpCorrelator())
        ok = await obs.attach(ctx, page=None)
        assert ok is False
        # Sesiunea a fost curățată (detach apelat)
        assert fake_session.detached is True
        # Observatorul nu are sesiune activă
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


def test_attach_fails_when_new_cdp_session_fails():
    """`new_cdp_session` eșuează → `attach` returnează `False`, fără sesiune."""
    async def run():
        ctx = _FakeContext(session=None, fails_new_cdp=True)
        obs = CdpObserver(CdpCorrelator())
        ok = await obs.attach(ctx, page=None)
        assert ok is False
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


def test_detach_clears_session_and_unsubscribes():
    async def run():
        fake_session = _FakeSession()
        ctx = _FakeContext(fake_session)
        obs = CdpObserver(CdpCorrelator())
        assert await obs.attach(ctx, page=None) is True
        assert obs.session is fake_session
        assert "Network.responseReceived" in fake_session.handlers

        await obs.detach()
        assert obs.session is None
        # Handlerii au fost eliminați
        assert all(not lst for lst in fake_session.handlers.values())

    asyncio.new_event_loop().run_until_complete(run())


def test_detach_is_idempotent():
    async def run():
        fake_session = _FakeSession()
        ctx = _FakeContext(fake_session)
        obs = CdpObserver(CdpCorrelator())
        await obs.attach(ctx, page=None)
        await obs.detach()
        await obs.detach()  # a doua oară: no-op, fără eroare
        assert obs.session is None

    asyncio.new_event_loop().run_until_complete(run())


# ============================================================================
# 8) Contractul manual-open (cerința: deschiderea manuală nu afectează
#    verdictul playerului)
# ============================================================================

def test_kind_candidates_is_separate_from_verdict():
    """`CANDIDATES` e un Kind distinct de `VERDICT` / `STREAM`. E emis
    *după* verdict, deci nu îl suprascrie."""
    assert Kind.CANDIDATES == "CANDIDATES"
    assert Kind.CANDIDATES != Kind.VERDICT
    assert Kind.CANDIDATES != Kind.STREAM


def test_candidate_dataclass_is_immutable_namedtuple():
    """`StreamCandidate` e un `NamedTuple` (imutabil, testabil, serializabil)."""
    s = StreamCandidate(url="u", referer="r", method="GET", status=200,
                       content_type="c", resource_type="xhr",
                       frame_url="f", initiator_url="i")
    assert s.initiator_url == "i"
    # Imutabil (NamedTuple)
    with pytest.raises(AttributeError):
        s.url = "mutated"


def test_mask_url_does_not_leak_sensitive_tokens():
    url = "https://h/x.htm?token=abc&sig=xyz&session=qqq"
    masked = mask_url(url)
    assert "abc" not in masked
    assert "xyz" not in masked
    # `session` nu e în lista de chei sensibile (nu e un token de stream)
    assert "session=qqq" in masked


# ============================================================================
# 9) HLS/DASH — compatibilitate
# ============================================================================

def test_manifest_and_segment_are_still_captured_by_cdp_meta():
    """Manifeste HLS și segmente DASH sunt încă clasificate ca candidați
    (cerința: păstrare HLS/DASH)."""
    col = CandidateCollector()
    # Manifest:
    col.add(StreamCandidate(
        url="https://h/index.m3u8", referer="https://r/", method="GET",
        status=200, content_type="application/vnd.apple.mpegurl",
        resource_type="xhr", frame_url="", initiator_url="",
    ))
    # Segment DASH:
    col.add(StreamCandidate(
        url="https://h/init.m4s", referer="https://r/", method="GET",
        status=200, content_type="video/iso.segment",
        resource_type="media", frame_url="", initiator_url="",
    ))
    assert len(col) == 2
    # Verificăm clasificarea (în afară de păstrare):
    assert is_candidate_response("xhr", "application/vnd.apple.mpegurl",
                                 "/index.m3u8", 200) is True
    assert is_candidate_response("media", "video/iso.segment",
                                 "/init.m4s", 200) is True
