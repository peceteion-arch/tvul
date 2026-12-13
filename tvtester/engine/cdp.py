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
        # Sloturi de asociere ExtraInfo, per `requestId`. Un `requestId` e
        # reutilizat de fiecare redirect, de aceea folosim o listă de sloturi
        # în ordinea evenimentelor. Fiecare `requestWillBeSent` alocă un slot
        # `request`, fiecare `responseReceived` alocă un slot `response`. Un
        # slot e dict `{"kind": "request"|"response", "event": dict|None}`
        # — `event` e `None` cât timp slotul e „deschis" (aștept ExtraInfo).
        # `kind` guvernează ce fel de ExtraInfo poate completa slotul:
        #  - un slot `request` poate fi completat doar de `requestWillBeSentExtraInfo`;
        #  - un slot `response` poate fi completat doar de `responseReceivedExtraInfo`.
        # Nu inventăm identificatori de generație: ordinea apariției + `kind`
        # sunt singurele probe de asociere disponibile.
        self._slots: dict[str, list[dict[str, Any]]] = {}
        # Eventuri ExtraInfo stocate în avans, pentru un hop care nu a apărut
        # încă. `pending` e o listă de `{"kind": ..., "event": ...}`; la
        # alocarea unui slot nou de tip corespunzător, le transferăm ordonat.
        self._pending_extra: dict[str, list[dict[str, Any]]] = {}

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
        # Închidem sloturile `request` deschise ANTERIOARE acestui event:
        # un nou `requestWillBeSent` înlocuiește hopul anterior, deci
        # ExtraInfo de request care ar fi apărut în interval aparține hopului
        # curent, nu celui anterior.
        self._close_open_request_slots(req_id)

        if redir_resp:
            # Răspunsul de redirect: e marcat ca redirect, deci `build_meta`
            # nu-l emite ca candidat. Alocăm un slot `response` orientat spre
            # răspunsul de redirect — un `responseReceivedExtraInfo` pentru
            # acest hop se va completa aici, NU la un hop ulterior.
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            self.responses[req_id] = {
                "url": redir_url, "status": redir_status, "content_type": "",
                "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id),
                "is_redirect": True
            }
            self._allocate_slot(req_id, "response")
            # `redirectHasExtraInfo` (când e `True`) arată că urmează un
            # `requestWillBeSentExtraInfo` pentru cererea curentă. Alocăm un
            # slot `request` doar când e demonstrabil (indicatorul e `True`).
            # Când e `False`, nu alocăm: un ExtraInfo de request sosit aici
            # NU se asociază cu hopul curent (asociere nedemonstrabilă).
            if event.get("redirectHasExtraInfo") is True:
                self._allocate_slot(req_id, "request")
        else:
            # Cerere inițială: alocăm totuși un slot `request` — CDP poate
            # emite `requestWillBeSentExtraInfo` indiferent de indicator.
            # Asocierea se face pe ultimul slot deschis de tip `request`.
            self._allocate_slot(req_id, "request")

        # Transferăm `pending` de request pe slotul alocat (dacă există).
        self._transfer_pending(req_id, "request")
        self._evict()

    def _close_open_request_slots(self, req_id: str) -> None:
        """Marchează sloturile `request` deschise ca închise (ne-activabile).

        Se cheamă la începutul unui nou `requestWillBeSent` pentru a închide
        orice slot `request` rămas deschis de hopul anterior. Folosim un
        marker `"_closed": True` pentru a distinge un slot „închis, dar
        alocat" de unul „deschis, aștept ExtraInfo".
        """
        for s in self._slots.get(req_id, []):
            if s.get("kind") == "request" and s.get("event") is None:
                s["_closed"] = True

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        req_id = event.get("requestId", "")
        if not req_id: return
        slots = self._slots.get(req_id, [])
        # Luăm ultimul slot `request` deschis (în așteptare). Ordinea apariției
        # — asociere demonstrabilă.
        target = self._last_open_slot(slots, "request")
        if target is None:
            # Niciun slot de request alocat încă: stocare `pending` ca să se
            # aplice când un `requestWillBeSent` va aloca slotul.
            self._pending_extra.setdefault(req_id, []).append(
                {"kind": "request", "event": event}
            )
            return
        target["event"] = event
        self._apply_request_extra(req_id, event)

    def _allocate_slot(self, req_id: str, kind: str) -> None:
        self._slots.setdefault(req_id, []).append({"kind": kind, "event": None})

    def _last_open_slot(self, slots: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
        """Ultimul slot de tip `kind` care e încă deschis (`event is None`,
        `not _closed`). Un slot închis (redirect cu `redirectHasExtraInfo=False`)
        nu mai poate primi ExtraInfo — asociere nedemonstrabilă."""
        for s in reversed(slots):
            if s.get("kind") == kind and s.get("event") is None and not s.get("_closed"):
                return s
        return None

    def _transfer_pending(self, req_id: str, kind: str) -> None:
        """Transferăm evenimentele `pending` de tip `kind` pe slotul deschis.

        Dacă nu există slot deschis de tip corespunzător, rămân în `pending`
        (se vor transfera la următoarea alocare). `pending` e ordonat — primii
        eventuri ajung pe primul slot, urmare pe al doilea, etc.
        """
        pend = self._pending_extra.get(req_id, [])
        if not pend: return
        slots = self._slots.get(req_id, [])
        still_pending: list[dict[str, Any]] = []
        applied = 0
        for p in pend:
            if p.get("kind") != kind:
                still_pending.append(p)
                continue
            # Alocăm pe ultimul slot deschis de tip corespunzător. Dacă e
            # singurul, îl luăm; dacă nu există (slot alocat deja de alt
            # `requestWillBeSent`), rămâne `pending`.
            target = self._last_open_slot(slots, kind)
            if target is None:
                still_pending.append(p)
                continue
            target["event"] = p["event"]
            if kind == "request":
                self._apply_request_extra(req_id, p["event"])
            else:
                self._apply_response_extra_fields(req_id, p["event"])
            applied += 1
        if applied:
            # Recalculez `pending`: păstrez doar cele care nu s-au aplicat.
            # Simplu: rescriu lista cu `still_pending` + cele rămase.
            self._pending_extra[req_id] = still_pending

    def _apply_request_extra(self, req_id: str, event: dict[str, Any]) -> None:
        """Aplică un `requestWillBeSentExtraInfo` pe starea curentă a cererii.

        Nu salvăm `Content-Type` din cerere: nu e dovadă a tipului de media
        servit de server. Salvezăm doar `referer` (când e disponibil).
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
        # `hasExtraInfo` decide orientarea slotului:
        #  - `True`/absent: alocăm slot `response` (ExtraInfo urmează).
        #  - `False`: alocăm totuși slot `response` (răspunsul curent e
        #    definit, dar nu așteptăm ExtraInfo — slotul rămâne deschis,
        #    `pending` de tip `response` nu se va aplica pe el).
        self._allocate_slot(req_id, "response")
        # Transferăm `pending` de response pe slotul alocat. Dacă `hasExtraInfo`
        # e `False`, nu transferăm: asocierea nu e demonstrabilă.
        if event.get("hasExtraInfo") is not False:
            self._transfer_pending(req_id, "response")
        return self.build_meta(req_id)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        req_id = event.get("requestId", "")
        if not req_id: return None
        slots = self._slots.get(req_id, [])
        # Luăm ultimul slot `response` deschis. Dacă există, asociem acolo
        # (asociere ordonată, demonstrabilă). Dacă nu există încă, stocare
        # `pending` — se va transfera la următorul `responseReceived`.
        target = self._last_open_slot(slots, "response")
        if target is None:
            self._pending_extra.setdefault(req_id, []).append(
                {"kind": "response", "event": event}
            )
            return None
        target["event"] = event
        self._apply_response_extra_fields(req_id, event)
        return self.build_meta(req_id)

    def _apply_response_extra_fields(self, req_id: str, event: dict[str, Any]) -> None:
        """Aplică câmpurile unui `responseReceivedExtraInfo` pe răspunsul curent.

        Se aplică pe `responses[req_id]` — starea curentă. Dacă e un redirect,
        nu se aplică nimic: `is_redirect=True` înseamnă că slotul corespunzător
        e unul de redirect, dar `build_meta` nu-l emite ca candidat, deci
        aplicarea nu ar fi vizibilă.
        """
        resp = self.responses.get(req_id)
        if not resp: return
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
        self._slots.pop(rid, None); self._pending_extra.pop(rid, None)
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
