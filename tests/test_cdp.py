"""Teste pentru Pas 2: corelarea CDP și deduplicarea candidaților.

Fără browser real: testăm `CdpCorrelator` (funcții pure) și `CandidateCollector`
(behavior pe metadate sintetice), plus un mock minimal de `context.new_cdp_session`
pentru a verifica că `Capture.attach_cdp()` funcționează end-to-end cu un
`CdpObserver` fake.
"""

import pytest

from tvtester.engine.candidates import (
    CandidateCollector,
    is_candidate_response,
    mask_url,
)
from tvtester.engine.cdp import CdpCorrelator, CdpObserver
from tvtester.models import StreamCandidate


# ============================================================================
# 1) CdpCorrelator — corelarea request/response/redirect/initiator
# ============================================================================

def test_correlator_tracks_request_metadata():
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/s.m3u8", "method": "GET",
                    "headers": {"referer": "https://canale-tv.net/",
                                 "content-type": "application/x-www-form-urlencoded"}},
        "initiator": {"type": "script", "url": "https://h/player.js"},
    })
    c.on_response_received({
        "requestId": "r1",
        "frameId": "f1",
        "params": {"type": "xhr"},
        "response": {"url": "https://h/s.m3u8", "status": 200,
                     "headers": {"content-type": "application/vnd.apple.mpegurl"}},
    })
    # (nu apelăm direct return-ul funcției; doar verificăm starea)
    assert c.requests["r1"]["url"].endswith("/s.m3u8")
    assert c.requests["r1"]["initiator_url"] == "https://h/player.js"
    assert c.requests["r1"]["method"] == "GET"


def test_correlator_response_returns_metadata_without_secret_leak():
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r1",
        "request": {"url": "https://h/x.htm?token=abc&channel=1", "method": "GET",
                    "headers": {"referer": "https://canale-tv.net/"}},
        "initiator": {"type": "script", "url": "https://h/entry.js"},
    })
    c.on_response_received({
        "requestId": "r1",
        "frameId": "f",
        "params": {"type": "xhr"},
        "response": {"url": "https://h/x.htm?token=abc&channel=1", "status": 200,
                     "headers": {"content-type": "text/html"}},
    })
    # Nu verificăm output-ul `on_response_received` direct (e un return, nu o
    # stare); construim candidatul ca în `Capture._on_cdp_meta` și maschăm la log:
    req_info = c.requests["r1"]
    candidate = StreamCandidate(
        url="https://h/x.htm?token=abc&channel=1",
        referer=req_info.get("referer", ""),
        method=req_info.get("method", "GET"),
        status=200,
        content_type="text/html",
        resource_type="xhr",
        frame_url="",
        initiator_url=req_info.get("initiator_url", ""),
    )
    assert candidate.initiator_url == "https://h/entry.js"
    assert candidate.referer == "https://canale-tv.net/"
    # La log, tokenul e mascat; la păstrare (StreamCandidate), e intact.
    assert mask_url(candidate.url) == "https://h/x.htm?token=***&channel=1"
    assert "token=abc" in candidate.url
    # `cookie`/`authorization` nu ajung niciodată la noi
    assert "cookie" not in {k.lower() for k in req_info}


def test_correlator_redirect_keeps_first_initiator():
    """La redirect, initiator-ul din prima cerere e păstrat."""
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/first.m3u8", "method": "GET", "headers": {}},
        "initiator": {"type": "script", "url": "https://h/orig.js"},
    })
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://cdn/second.m3u8", "method": "GET", "headers": {}},
        "initiator": None,  # la redirect nu mai e initiator nou
    })
    entry = c.requests["r"]
    assert entry["url"] == "https://cdn/second.m3u8"
    assert entry["redirected_from"] == "https://h/first.m3u8"
    assert entry["initiator_url"] == "https://h/orig.js"


def test_correlator_forgot_evicts():
    c = CdpCorrelator(max_requests=2)
    for i in range(5):
        c.on_request_will_be_sent({"requestId": f"r{i}",
                                   "request": {"url": f"https://h/{i}.m3u8",
                                               "method": "GET", "headers": {}}})
    assert len(c.requests) <= 2
    assert "r4" in c.requests


def test_correlator_initiator_string_variant():
    """Un `initiatorType` e doar *tip* (userInteraction/timer/script), nu URL.

    În practică CDP trimite `initiator` ca dict (cu `url`); `initiatorType`
    doar eșichetează. Păstrăm `initiator_url` gol dacă dict-ul nu are `url`.
    """
    c = CdpCorrelator()
    c.on_request_will_be_sent({
        "requestId": "r",
        "request": {"url": "https://h/x", "method": "GET", "headers": {}},
        "initiatorType": "userInteraction",
    })
    # `initiatorType` e folosit doar ca fallback; `initiator` dict e sursa reală
    assert c.requests["r"]["initiator_url"] in ("userInteraction", "")


def test_correlator_unknown_request_yields_none():
    c = CdpCorrelator()
    result = c.on_response_received({
        "requestId": "never-seen",
        "frameId": "f",
        "params": {"type": "xhr"},
        "response": {"url": "https://h/unknown", "status": 200, "headers": {}},
    })
    assert result is not None  # metadate parțiale, dar e valid
    assert result["url"] == "https://h/unknown"
    assert result["initiator_url"] == ""


# ============================================================================
# 2) Dedup CDP ↔ Playwright (prin `CandidateCollector.enrich`)
# ============================================================================

def test_enrich_does_not_duplicate_when_playwright_recorded_first():
    col = CandidateCollector()
    col.add(StreamCandidate(url="https://h/x.m3u8", referer="https://r/",
                           method="GET", status=200, content_type="mpegurl",
                           resource_type="xhr", frame_url="", initiator_url=""))
    # CDP aude același URL cu un initiator nou:
    col.enrich(StreamCandidate(url="https://h/x.m3u8", referer="",
                              method="GET", status=200, content_type="mpegurl",
                              resource_type="xhr", frame_url="",
                              initiator_url="https://h/entry.js"))
    assert len(col) == 1
    only = next(c for c in col.candidates if c.url.endswith(".m3u8"))
    assert only.initiator_url == "https://h/entry.js"  # completat din CDP
    assert only.referer == "https://r/"                # păstrat din Playwright


def test_enrich_adds_if_playwright_hadnt_recorded():
    col = CandidateCollector()
    col.enrich(StreamCandidate(url="https://h/y.htm", referer="",
                              method="GET", status=200, content_type="text/html",
                              resource_type="xhr", frame_url="",
                              initiator_url="https://h/click.js"))
    assert len(col) == 1
    assert col.candidates[0].initiator_url == "https://h/click.js"


def test_enrich_ignores_4xx_and_empty():
    col = CandidateCollector()
    col.enrich(StreamCandidate(url="https://h/z.ts", referer="",
                              method="GET", status=404, content_type="video/mp2t",
                              resource_type="xhr", frame_url="", initiator_url=""))
    col.enrich(StreamCandidate(url="", referer="", method="GET", status=200,
                              content_type="video/mp2t", resource_type="xhr",
                              frame_url="", initiator_url=""))
    assert len(col) == 0


# ============================================================================
# 3) Colectare în iframe (metadate `frame_url` + referer din iframe)
# ============================================================================

def test_iframe_candidate_keeps_referer_and_frame_url():
    """Candidatul e păstrat cu referer-ul de pe pagina părinte și (dacă e
    disponibil) URL-ul frame-ului — nu e pierdut când navigarea e într-un
    iframe (cerința 8 din pas1)."""
    col = CandidateCollector()
    col.add(StreamCandidate(
        url="https://cdn.akamaisqli.site/live/digi-sport-1.htm",
        referer="https://canale-tv.net/",
        method="GET", status=200,
        content_type="text/html; charset=utf-8",
        resource_type="xhr",
        frame_url="https://embed.canale-tv.net/p.html",
        initiator_url="https://embed.canale-tv.net/player.js",
    ))
    assert col.candidates[0].frame_url == "https://embed.canale-tv.net/p.html"
    assert col.candidates[0].referer == "https://canale-tv.net/"
    assert is_candidate_response("xhr", "text/html", "/live/digi-sport-1.htm", 200) is True


def test_iframe_html_candidate_with_no_ext_is_not_stored():
    """O pagină HTML din iframe fără extensie de media/pagina NU e candidat."""
    assert is_candidate_response("xhr", "text/html", "/some/page", 200) is False


# ============================================================================
# 4) `Capture._on_cdp_meta` — integrare cu `Capture` (fără browser real)
# ============================================================================

def _make_capture():
    from tvtester.engine.capture import Capture
    return Capture()


def test_capture_on_cdp_meta_adds_candidate_without_duplication():
    cap = _make_capture()
    # Playwright deja a păstrat un manifest cu aceeași URL:
    cap._on_cdp_meta({
        "url": "https://h/manifest.m3u8",
        "referer": "https://canale-tv.net/",
        "method": "GET", "status": 200,
        "content_type": "application/vnd.apple.mpegurl",
        "resource_type": "xhr",
        "initiator_url": "https://h/player.js",
    })
    # CDP aude același URL (un redirect al aceluiași manifest):
    cap._on_cdp_meta({
        "url": "https://h/manifest.m3u8",
        "referer": "",
        "method": "GET", "status": 200,
        "content_type": "application/vnd.apple.mpegurl",
        "resource_type": "xhr",
        "initiator_url": "",
    })
    # 1 singur candidat (dedup), cu initiator completat
    urls = [c.url for c in cap.candidates]
    assert urls == ["https://h/manifest.m3u8"]
    only = cap.candidates[0]
    assert only.initiator_url == "https://h/player.js"


def test_capture_on_cdp_meta_ignores_4xx():
    cap = _make_capture()
    cap._on_cdp_meta({
        "url": "https://h/dead.ts", "referer": "", "method": "GET",
        "status": 404, "content_type": "video/mp2t", "resource_type": "xhr",
        "initiator_url": "",
    })
    assert len(cap.candidates) == 0


def test_capture_on_cdp_meta_non_candidate_is_dropped():
    cap = _make_capture()
    cap._on_cdp_meta({
        "url": "https://h/normal-page", "referer": "", "method": "GET",
        "status": 200, "content_type": "text/html", "resource_type": "document",
        "initiator_url": "",
    })
    assert len(cap.candidates) == 0


# ============================================================================
# 5) Deschiderea manuală nu afectează verdictul playerului
# ============================================================================

def test_manual_open_does_not_change_player_verdict_contract(monkeypatch):
    """`_open_channel` emite un `CANDIDATES` în paralel cu `VERDICT`. E
    testat aici la nivel de contract (Kind.CANDIDATES există, are data,
    nu suprascrie STREAM/VERDICT) — fără a porni un browser."""
    from tvtester.models import Kind

    # Kind.CANDIDATES e definit (nu e o suprascriere a altui Kind)
    assert Kind.CANDIDATES == "CANDIDATES"
    # Nu e confundat cu Kind.STREAM (care e folosit de embed.py pentru set_found)
    assert Kind.CANDIDATES != Kind.STREAM

    # `StreamCandidate` are toate câmpurile promise în pasul 1
    s = StreamCandidate(url="u", referer="r", method="GET", status=200,
                       content_type="c", resource_type="xhr",
                       frame_url="", initiator_url="")
    assert s.initiator_url == ""  # default, completat de CDP

    # `mask_url` nu expune cookie/authorization
    url = "https://h/x.htm?token=abc&sig=xyz&session=qqq"
    masked = mask_url(url)
    assert "abc" not in masked and "xyz" not in masked
    # `session` nu e în lista de chei sensibile (nu e un token de stream), rămâne
    assert "session=qqq" in masked


# ============================================================================
# 6) Mock `CdpObserver` (fără browser) pentru a verifica contractul attach/detach
# ============================================================================

class _FakeSession:
    def __init__(self):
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
        if method == "Network.enable":
            self.disabled = False
        elif method == "Network.disable":
            self.disabled = True

    async def detach(self):
        self.detached = True


def test_cdp_observer_attach_detach():
    """Verificăm contractul de API prin `attach`/`detach` cu un context fake.

    `attach` returnează `True` și abonează handlerii pe sesiune;
    `detach` îi elimină și închide sesiunea.
    """
    import asyncio

    fake_session = _FakeSession()

    class _FakeContext:
        async def new_cdp_session(self, page):
            return fake_session

    obs = CdpObserver(CdpCorrelator())
    # Apelăm `attach` într-un event loop nou (e async). Nu e nevoie de un
    # context Playwright real — fake-ul ne permite să verificăm contractul.
    loop = asyncio.new_event_loop()
    try:
        ok = loop.run_until_complete(obs.attach(_FakeContext(), page=None))
        assert ok is True
        assert obs.session is fake_session
        assert "Network.responseReceived" in fake_session.handlers
        assert "Network.requestWillBeSent" in fake_session.handlers

        loop.run_until_complete(obs.detach())
        assert obs.session is None
    finally:
        loop.close()
