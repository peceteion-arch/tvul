"""Observare CDP a traficului de pe pagina Chrome existentă."""

from __future__ import annotations
from typing import Any, Callable
from .candidates import _clean, mask_url

def _header_ci(headers: Any, key: str) -> str:
    if not headers or not isinstance(headers, dict): return ""
    for k, v in headers.items():
        if str(k).lower() == key.lower(): return str(v)
    return ""

def _initiator_url_as_string(raw: Any) -> str:
    if isinstance(raw, dict):
        return raw.get("url") or raw.get("origin") or ""
    return _clean(str(raw)) if isinstance(raw, str) else ""

class CdpCorrelator:
    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}
        self._pending_request_extra: dict[str, list[dict[str, Any]]] = {}
        self._pending_response_extra: dict[str, list[dict[str, Any]]] = {}
        # Sloturi de răspuns pentru ExtraInfo, alocate la fiecare `responseReceived`
        # (fără redirect), în ordinea apariției. Un requestId e reutilizat de
        # fiecare redirect, de aceea folosim o listă per requestId — nu un dict
        # — ca să nu aplicăm automat toate ExtraInfo-urile unei singure stări.
        # O intrare marcată `None` înseamnă „slot alocat, aștept ExtraInfo";
        # intrarea cu evenimentul stocate înseamnă „ExtraInfo asociat acestui răspuns".
        self._resp_extra_slots: dict[str, list[dict[str, Any] | None]] = {}

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        req_id = event.get("requestId", "")
        if not req_id: return
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        referer = _clean(_header_ci(req_headers, "referer"))
        init = _initiator_url_as_string(event.get("initiator"))
        resource_type = _clean(event.get("type") or "unknown")
        frame_id = event.get("frameId", "")

        # Starea curentă a cererii. Redirect-urile reutilizează același `requestId`,
        # deci nu moștenim `referer` de la starea anterioară (ar contamina).
        # `initiator_url` e o proprietate stabilă a cererii — îl păstrăm dacă
        # eventul curent nu-l are. Nu salvăm `Content-Type` din cerere: nu e
        # dovadă a tipului de media servit de server.
        prev = self.requests.get(req_id)
        self.requests[req_id] = {
            "url": url,
            "method": method,
            "referer": referer,
            "initiator_url": init or (prev or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }

        redir_resp = event.get("redirectResponse")
        if redir_resp:
            # Răspunsul de redirect: e marcat ca redirect, deci `build_meta`
            # nu-l emite ca candidat. `redirectHasExtraInfo` (când e `True`)
            # arată că urmează un `requestWillBeSentExtraInfo` pentru cererea
            # curentă — nu alocăm sloturi: asocierea ExtraInfo se face pe
            # `requestId` + ordinea apariției (ultimul slot așteptat).
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            self.responses[req_id] = {
                "url": redir_url, "status": redir_status, "content_type": "",
                "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id),
                "is_redirect": True
            }

        # ExtraInfo de cerere stocate în avans se aplică acum pe starea curentă.
        if req_id in self._pending_request_extra:
            for extra in self._pending_request_extra[req_id]:
                self._apply_request_extra(req_id, extra)
            del self._pending_request_extra[req_id]

        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        req_id = event.get("requestId", "")
        if not req_id: return
        if req_id not in self.requests:
            self._pending_request_extra.setdefault(req_id, []).append(event)
            return
        self._apply_request_extra(req_id, event)

    def _apply_request_extra(self, req_id: str, event: dict[str, Any]) -> None:
        """Aplică un `requestWillBeSentExtraInfo` pe starea curentă a cererii.

        Evident, nu salvăm Content-Type din cerere ca `content_type` al
        răspunsului — cererea nu dovedește ce tip de media a servit serverul.
        Salvezăm doar `referer` (când e disponibil).
        """
        req = self.requests.get(req_id)
        if not req: return
        h = event.get("headers") or {}
        ref = _clean(_header_ci(h, "referer"))
        if ref: req["referer"] = ref

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        req_id = event.get("requestId", "")
        resp_payload = event.get("response") or {}
        url = _clean(resp_payload.get("url") or "")
        if not url or not req_id: return None
        status = int(resp_payload.get("status") or 0)
        h = resp_payload.get("headers") or {}
        # `content_type` provine exclusiv din răspuns: header sau `mime`.
        # Nu cădem pe `req["content_type"]` — nu e dovadă a tipului servit.
        ct = _clean(_header_ci(h, "content-type")) or _clean(resp_payload.get("mime", ""))
        frame_id = event.get("frameId", "")

        self.responses[req_id] = {
            "url": url, "status": status, "content_type": ct, "is_redirect": False,
            "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id)
        }
        # Slot de ExtraInfo pentru răspunsul curent, alocat în ordinea apărutului.
        # Slotul e `None` (în așteptare): dacă `hasExtraInfo` din event e `True`,
        # un `responseReceivedExtraInfo` îl va completa. Dacă e `False`, rămâne
        # `None` — asocierea ordonată nu îl atinge.
        self._resp_extra_slots.setdefault(req_id, []).append(None)
        if req_id in self._pending_response_extra:
            # ExtraInfo-uri stocate în avans: le asociem ordonat pe sloturile
            # alocate (ultimul `None` → primul event, etc.), apoi aplicăm
            # câmpurile pe răspunsul curent.
            for extra in self._pending_response_extra[req_id]:
                self._apply_response_extra_fields(req_id, extra)
            del self._pending_response_extra[req_id]
        return self.build_meta(req_id)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        req_id = event.get("requestId", "")
        if not req_id: return None
        # ExtraInfo sosit ÎNAINTE de responseReceived pentru acest răspuns:
        # îl stocăm ca `pending` — se aplică la următorul responseReceived.
        # Dacă a apărut deja un slot (responseReceived anterior, ExtraInfo întârziat),
        # îl asociem acelui slot.
        slots = self._resp_extra_slots.setdefault(req_id, [])
        applied = False
        # Cel mai recent slot care nu e completat și nu e marcat ca "nu are ExtraInfo".
        # Aici luăm ultimul slot care e `None` (încă în așteptare) — ordonare strictă.
        for i in range(len(slots) - 1, -1, -1):
            if slots[i] is None:
                slots[i] = event
                applied = True
                break
        if not applied:
            # Niciun slot așteptat (ExtraInfo sosit înainte de orice
            # `responseReceived`): se stocare `pending` ca să se aplice când
            # `responseReceived` alocă slotul.
            self._pending_response_extra.setdefault(req_id, []).append(event)
            return None
        # Aplică efectiv evenimentul pe răspunsul curent (headers, statusCode).
        self._apply_response_extra_fields(req_id, event)
        return self.build_meta(req_id)

    def _apply_response_extra_fields(self, req_id: str, event: dict[str, Any]) -> None:
        """Aplică câmpurile unui `responseReceivedExtraInfo` pe răspunsul curent.

        Precondiție: evenimentul e deja asociat unui slot alocat (bookkeeping
        e responsabilitatea caller-ului). Dacă răspunsul e redirect, nu se
        aplică nimic.
        """
        resp = self.responses.get(req_id)
        if not resp or resp.get("is_redirect"): return
        h = event.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type"))
        if ct: resp["content_type"] = ct
        s = event.get("statusCode")
        if s: resp["status"] = int(s)

    def build_meta(self, req_id: str) -> dict[str, Any] | None:
        req = self.requests.get(req_id)
        resp = self.responses.get(req_id)
        if not req or not resp or resp.get("is_redirect") or not resp.get("url"): return None
        return {
            "url": resp["url"], "referer": req.get("referer", ""), "method": req.get("method", "GET"),
            "status": resp["status"], "content_type": resp.get("content_type", ""),
            "resource_type": req.get("resource_type", "unknown").lower(),
            "frame_url": resp.get("frame_url") or self._resolve_frame_url(resp.get("frame_id", "")),
            "initiator_url": req.get("initiator_url", "")
        }

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        for f in frames or []:
            if fid := f.get("frameId"): self._frames[fid] = _clean(f.get("url", ""))

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        f = event.get("frame") or {}
        if fid := f.get("id"): self._frames[fid] = _clean(f.get("url", ""))

    def _resolve_frame_url(self, fid: str) -> str: return self._frames.get(fid, "")
    def forget(self, rid: str) -> None:
        self.requests.pop(rid, None); self.responses.pop(rid, None)
        self._pending_request_extra.pop(rid, None); self._pending_response_extra.pop(rid, None)
        self._resp_extra_slots.pop(rid, None)
    def _evict(self) -> None:
        while len(self.requests) > self.max_requests: self.forget(next(iter(self.requests)))

class CdpObserver:
    def __init__(self, corr: CdpCorrelator | None = None) -> None:
        self.correlator = corr or CdpCorrelator()
        self._session: Any = None
        self._on_meta: Callable[[dict[str, Any]], None] | None = None
        self._emitted: dict[str, dict[str, Any]] = {}

    def set_on_meta(self, cb: Callable[[dict[str, Any]], None] | None) -> None: self._on_meta = cb

    async def attach(self, ctx: Any, page: Any) -> bool:
        try:
            self._session = await ctx.new_cdp_session(page)
            self._session.on("Network.requestWillBeSent", self.on_request_will_be_sent)
            self._session.on("Network.requestWillBeSentExtraInfo", self.on_request_extra_info)
            self._session.on("Network.responseReceived", self.on_response_received)
            self._session.on("Network.responseReceivedExtraInfo", self.on_response_received_extra_info)
            self._session.on("Page.frameNavigated", self.on_frame_navigated)
            await self._session.send("Network.enable")
            try: await self._session.send("Page.enable")
            except Exception: pass
            return True
        except Exception:
            await self.detach()
            return False

    async def detach(self) -> None:
        s = self._session
        self._session = None
        if not s: return
        for n, c in (("Network.requestWillBeSent", self.on_request_will_be_sent),
                     ("Network.requestWillBeSentExtraInfo", self.on_request_extra_info),
                     ("Network.responseReceived", self.on_response_received),
                     ("Network.responseReceivedExtraInfo", self.on_response_received_extra_info),
                     ("Page.frameNavigated", self.on_frame_navigated)):
            try: s.remove_listener(n, c)
            except Exception: pass
        for cmd in ["Network.disable", "Page.disable", "detach"]:
            try: await s.send(cmd)
            except Exception: pass

    def on_request_will_be_sent(self, e: dict) -> None: self.correlator.on_request_will_be_sent(e)
    def on_request_extra_info(self, e: dict) -> None:
        self.correlator.on_request_extra_info(e)
        if rid := e.get("requestId"): self._maybe_emit(rid)
    def on_response_received(self, e: dict) -> None:
        meta = self.correlator.on_response_received(e)
        if meta: self._maybe_emit(e.get("requestId", ""), meta=meta)
    def on_response_received_extra_info(self, e: dict) -> None:
        meta = self.correlator.on_response_received_extra_info(e)
        if meta: self._maybe_emit(e.get("requestId", ""), meta=meta)
    def on_frame_navigated(self, e: dict) -> None: self.correlator.on_frame_navigated(e)

    def _maybe_emit(self, rid: str, meta: dict | None = None) -> None:
        if meta is None: meta = self.correlator.build_meta(rid)
        if not meta or not meta.get("url") or not (200 <= meta.get("status", 0) < 300): return

        prev = self._emitted.get(rid)
        if not prev or prev != meta:
            self._emitted[rid] = dict(meta)
            if self._on_meta: self._on_meta(meta)

    def forget(self, rid: str) -> None:
        self.correlator.forget(rid)
        self._emitted.pop(rid, None)
