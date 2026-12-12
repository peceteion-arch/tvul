"""Observare CDP a traficului de pe pagina Chrome existentă (fără al doilea browser).

Playwright expune CDP prin `context.new_cdp_session(page)`. Aici subscrivorii la
`Network.requestWillBeSent`, `Network.requestWillBeSentExtraInfo`,
`Network.responseReceived`, `Network.loadingFailed` și `Page.frameNavigated`
pentru a extrage metadate pe care Playwright le pierd: initiator URL, tipul
exact de resource, status, content-type și frame în care s-a cerut.

Design:
- `CdpCorrelator`: starea și logica de corelare request↔response↔initiator↔frame.
  Funcții puri, testabile fără browser.
- `CdpObserver`: subscrivant la evenimente CDP, invocă un callback pe fiecare
  eveniment de response (cu payload curățat). Nu emite direct la UI.

NU descarcă corpuri, NU salvează cookie/Authorization, NU decide dacă un
răspuns e stream (decizia rămâne la `CandidateCollector` / pasul FFprobe).

Ordinea evenimentelor CDP nu e garantată:
- `requestWillBeSent` și `requestWillBeSentExtraInfo` pot veni în orice ordine;
- `responseReceived` poate veni *înainte* de `requestWillBeSentExtraInfo`
  (când `requestWillBeSentExtraInfo` e trimis separat de browser);
- iframe-urile pot fi create *după* atașarea CDP și `Page.frameNavigated`
  actualizează maparea `frameId` → URL.

`CdpCorrelator` e tolerant la toate aceste ordine: fiecare eveniment *merge*
ce știe nou, fără a suprascrie ce e deja cunoscut.
"""

from __future__ import annotations

from typing import Any, Callable

from .candidates import _clean, mask_url


def _header_ci(headers: Any, key: str) -> str:
    """Caută un header *case-insensitiv* (CDP trimite headeri cu chei mixe).

    `Referer`, `referer`, `REFERER` => aceeași valoare. `Cookie`,
    `Set-Cookie` și `Authorization` nu trebuie să ajung la log (cerințele E).
    """
    if not headers or not isinstance(headers, dict):
        return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower():
            return str(v)
    return ""


class CdpCorrelator:
    """Corelează request/response/redirect/initiator din evenimente CDP reale.

    `requests[requestId]` ține: `url`, `method`, `content_type`, `referer`,
    `initiator_url`, `resource_type`, `redirected_from`.

    Toate valorile sunt curățate (fără caractere de control) și fără
    headerii sensibili. `initiator` e extras **doar** din
    `Network.requestWillBeSent` (cerința 2 din pas4 — ExtraInfo nu
    conține `initiator` în protocolul real).
    """

    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        # Răspunsul REAL (status, frame_id, content_type, url) per `requestId`.
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}

    # --- Evenimente Network (structuri reale CDP) -----------

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSent`."""
        req_id = event.get("requestId", "")
        if not req_id:
            return

        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        referer = _clean(_header_ci(req_headers, "referer"))
        init = self._initiator_url(event.get("initiator"))

        # Redirect response handling conform CDP spec
        redirect_resp = event.get("redirectResponse")
        redirected_from = ""
        if redirect_resp:
            redirected_from = _clean(redirect_resp.get("url") or "")
            # Păstrăm statusul de redirect pentru requestId
            status = int(redirect_resp.get("status") or 0)
            if status:
                 self.responses[req_id] = {
                     "url": redirected_from,
                     "status": status,
                     "content_type": _clean(_header_ci(redirect_resp.get("headers"), "content-type")),
                     "frame_id": event.get("frameId", ""),
                     "frame_url": self._resolve_frame_url(event.get("frameId", "")),
                     "is_redirect": True
                 }

        prev = self.requests.get(req_id)
        if prev and redirect_resp:
            # Păstrăm initiator-ul inițial, dar reîncepem metadatele pentru noul request
            # (cerința 17, pas7: Referer-ul vechi nu contaminează cererea nouă automat).
            entry = {
                "url": url,
                "method": method,
                "content_type": _clean(_header_ci(req_headers, "content-type")),
                "referer": referer,
                "initiator_url": prev.get("initiator_url") or init,
                "resource_type": _clean(event.get("type", "")),
                "redirected_from": redirected_from,
            }
        else:
            # Dacă ExtraInfo a venit înaintea requestWillBeSent (r1 necunoscut sau gol URL)
            if prev and not prev.get("url"):
                entry = dict(prev)
                entry.update({
                    "url": url,
                    "method": method,
                    "initiator_url": entry.get("initiator_url") or init,
                    "resource_type": _clean(event.get("type", "")),
                    "redirected_from": redirected_from,
                    "content_type": entry.get("content_type") or _clean(_header_ci(req_headers, "content-type"))
                })
                if referer: entry["referer"] = referer
            else:
                entry = {
                    "url": url,
                    "method": method,
                    "content_type": _clean(_header_ci(req_headers, "content-type")),
                    "referer": referer,
                    "initiator_url": init,
                    "resource_type": _clean(event.get("type", "")),
                    "redirected_from": redirected_from,
                }

        self.requests[req_id] = entry
        # Dacă NU e un redirect, invalidăm răspunsul anterior pentru acest ID
        if not redirect_resp:
            self.responses.pop(req_id, None)
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSentExtraInfo`."""
        req_id = event.get("requestId", "")
        if not req_id:
            return

        extra_headers = event.get("headers") or {}
        extra_referer = _clean(_header_ci(extra_headers, "referer"))
        extra_content_type = _clean(_header_ci(extra_headers, "content-type"))

        entry = self.requests.get(req_id)
        if entry is None:
            entry = {
                "url": "", "method": "GET", "content_type": extra_content_type,
                "referer": extra_referer, "initiator_url": "", "resource_type": "",
                "redirected_from": "",
            }
            self.requests[req_id] = entry
            self._evict()
        else:
            if extra_referer and not entry.get("referer"):
                entry["referer"] = extra_referer
            if extra_content_type and not entry.get("content_type"):
                entry["content_type"] = extra_content_type

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """`Network.responseReceived`."""
        resp = event.get("response") or {}
        req_id = event.get("requestId", "")

        url = _clean(resp.get("url") or "")
        if not url:
            return None

        status = int(resp.get("status") or 0)
        resp_headers = resp.get("headers") or {}
        content_type = _clean(_header_ci(resp_headers, "content-type")) or _clean(resp.get("mime", ""))
        resource_type = _clean(event.get("type", ""))

        req_info = self.requests.get(req_id, {})
        referrer = _clean(req_info.get("referer", "")) or _clean(_header_ci(resp_headers, "referer"))
        initiator_url = _clean(req_info.get("initiator_url", ""))
        method = req_info.get("method", "GET") or "GET"

        self.responses[req_id] = {
            "url": url,
            "status": status,
            "content_type": content_type,
            "frame_id": event.get("frameId", ""),
            "frame_url": self._resolve_frame_url(event.get("frameId", "")),
        }

        return {
            "url": url,
            "referer": referrer,
            "method": method,
            "status": status,
            "content_type": content_type,
            "resource_type": (resource_type or "unknown").lower(),
            "frame_url": self._resolve_frame_url(event.get("frameId", "")),
            "initiator_url": initiator_url,
        }

    # --- Frames: asociere `frameId` ↔ URL ---
    def set_frames(self, frames: list[dict[str, str]]) -> None:
        for f in frames or []:
            fid = f.get("frameId")
            url = f.get("url")
            if fid:
                self._frames[fid] = _clean(url or "")

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        frame = event.get("frame") or {}
        fid = frame.get("id")
        if fid:
            self._frames[fid] = _clean(frame.get("url", ""))

    def _resolve_frame_url(self, frame_id: str) -> str:
        return self._frames.get(frame_id, "")

    def forget(self, req_id: str) -> None:
        self.requests.pop(req_id, None)
        self.responses.pop(req_id, None)

    @staticmethod
    def _initiator_url(raw: Any) -> str:
        if isinstance(raw, dict):
            return raw.get("url") or raw.get("origin") or ""
        if isinstance(raw, str):
            return raw
        return ""

    def _evict(self) -> None:
        while len(self.requests) > self.max_requests:
            self.forget(next(iter(self.requests)))

class CdpObserver:
    def __init__(self, correlator: "CdpCorrelator | None" = None) -> None:
        self._correlator = correlator or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None
        self._emitted_meta: dict[str, dict[str, Any]] = {}

    @property
    def correlator(self) -> CdpCorrelator:
        return self._correlator

    @property
    def session(self) -> Any:
        return self._session

    def set_on_meta(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_meta = callback

    async def attach(self, context, page) -> bool:
        try:
            self._session = await context.new_cdp_session(page)
        except Exception:
            return False

        try:
            await self._session.send("Page.enable")
            await self._session.send("Network.enable")
        except Exception:
            try: await self._session.detach()
            except Exception: pass
            self._session = None
            return False

        self._session.on("Network.requestWillBeSent", self._on_request_will_be_sent)
        self._session.on("Network.requestWillBeSentExtraInfo", self._on_request_extra_info)
        self._session.on("Network.responseReceived", self._on_response_received)
        self._session.on("Page.frameNavigated", self._on_frame_navigated)
        return True

    async def detach(self) -> None:
        session = self._session
        self._session = None
        if session is None: return
        try:
            session.remove_listener("Network.requestWillBeSent", self._on_request_will_be_sent)
            session.remove_listener("Network.requestWillBeSentExtraInfo", self._on_request_extra_info)
            session.remove_listener("Network.responseReceived", self._on_response_received)
            session.remove_listener("Page.frameNavigated", self._on_frame_navigated)
            await session.send("Network.disable")
            await session.send("Page.disable")
        except Exception: pass
        try: await session.detach()
        except Exception: pass

    # --- Handleri ---
    def _on_request_will_be_sent(self, event: dict) -> None:
        self._correlator.on_request_will_be_sent(event)

    def _on_request_extra_info(self, event: dict) -> None:
        self._correlator.on_request_extra_info(event)
        # Re-emitere daca avem deja răspuns
        req_id = event.get("requestId", "")
        if req_id in self._correlator.responses:
             meta = self._correlator.on_response_received({"requestId": req_id, "response": self._correlator.responses[req_id]})
             if meta and self._on_meta:
                 self._emit_if_new(meta, req_id)

    def _on_response_received(self, event: dict) -> None:
        meta = self._correlator.on_response_received(event)
        if meta and self._on_meta and meta.get("status", 0) < 400:
            req_id = event.get("requestId", "")
            self._emit_if_new(meta, req_id)

    def _emit_if_new(self, meta: dict, req_id: str) -> None:
        # Cerinta 34-36: re-emitere doar daca avem informatii noi
        prev = self._emitted_meta.get(req_id)
        if prev:
            # Daca referer-ul era gol si acum avem ceva, sau alt camp s-a schimbat semnificativ
            if prev.get("referer") == meta.get("referer") and prev.get("content_type") == meta.get("content_type") and prev.get("status") == meta.get("status") and prev.get("url") == meta.get("url"):
                return

        self._emitted_meta[req_id] = dict(meta)
        if self._on_meta:
            self._on_meta(meta)

    def _on_frame_navigated(self, event: dict) -> None:
        self._correlator.on_frame_navigated(event)
