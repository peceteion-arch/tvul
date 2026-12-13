"""Observare CDP a traficului de pe pagina Chrome existentă.

Asocierea demonstrabilă `ExtraInfo` pe hop (conform protocolului oficial CDP
Network). Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează
același `requestId`, deci fiecare eveniment e un hop separat, ordonat după
apariție. Nu inventăm identificatori de generație și nu presupunem o ordine
fixă a evenimentelor `*ExtraInfo` față de evenimentele principale.
"""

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

def _empty_response(frame_id: str, frame_url: str) -> dict[str, Any]:
    return {"url": "", "status": 0, "content_type": "",
            "frame_id": frame_id, "frame_url": frame_url, "is_redirect": False}

class CdpCorrelator:
    """Corelează evenimentele CDP în hopuri per `requestId` și aplică `ExtraInfo`
    demonstrabil.

    Reguli (conform pas 20):
      - Fiecare hop are propriul slot `request`, creat o singură dată.
      - `redirectResponse` aparține HOPULUI ANTERIOR; slotul `response` pentru
        redirect e asociat hopului anterior și e creat DOAR dacă
        `redirectHasExtraInfo=True`.
      - `redirectHasExtraInfo` se referă la hopul anterior: `True` păstrează
        deschis slotul `request` anterior; `False`/lipsa îl închide. Indicatorul
        NU e alocat hopului nou.
      - `hasExtraInfo` (din `responseReceived`) guvernează dacă acel răspuns
        poate primi un `responseReceivedExtraInfo`.
      - Un eveniment `pending` se consumă DOAR dacă există o asociere
        demonstrabilă cu hopul respectiv; altfel rămâne neatribuit și nu
        modifică metadatele. Evenimentele nu se transferă între hopuri doar
        pentru că au același `requestId`.
      - ExtraInfo pentru un hop anterior NU modifică starea hopului curent.
      - `Content-Type` provine exclusiv din răspuns, niciodată din cerere.
    """

    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}
        # Hopurile, ordonate după apariție (indexul = numărul hopului).
        # `self.requests`/`self.responses` = starea curentă (ultimul hop).
        # Fiecare hop: {"request": dict, "response": dict} — copii izolați,
        # deci ExtraInfo pentru un hop anterior nu atinge starea curentă.
        self._hops: dict[str, list[dict[str, Any]]] = {}
        # Sloturi per `requestId`, în ordinea apariției:
        #   {"kind": "request"|"response", "hop": int, "event": dict|None, "closed": bool}
        # Un slot e completabil doar cât timp `event is None` și `not closed`.
        self._slots: dict[str, list[dict[str, Any]]] = {}
        # ExtraInfo stocat `pending`. `{"kind":..., "hop": int, "event":...}`.
        # `hop` e hopul la care evenimentul ar fi fost demonstrabil (eticheta).
        self._pending_extra: dict[str, list[dict[str, Any]]] = {}

    # ---------------------------------------------------------------- helpers

    def _last_hop(self, rid: str) -> int:
        return len(self._hops.get(rid, [])) - 1

    def _first_open_slot(self, rid: str, kind: str) -> dict[str, Any] | None:
        """Primul slot de tip `kind` încă deschis, ordonat după apariție."""
        for s in self._slots.get(rid, []):
            if s["kind"] == kind and s["event"] is None and not s["closed"]:
                return s
        return None

    def _sync_current_state(self, rid: str) -> None:
        """Copiază hopul curent (ultimul) pe starea curentă."""
        hops = self._hops.get(rid, [])
        if not hops: return
        last = hops[-1]
        self.requests[rid] = dict(last["request"])
        self.responses[rid] = dict(last["response"])

    def _apply_request_extra(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        """Completează cererea hopului `hop` cu un `requestWillBeSentExtraInfo`."""
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["request"]
        ref = _clean(_header_ci(event.get("headers") or {}, "referer"))
        if ref: target["referer"] = ref

    def _apply_response_extra_fields(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        """Completează răspunsul hopului `hop` cu un `responseReceivedExtraInfo`."""
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["response"]
        h = event.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type"))
        if ct: target["content_type"] = ct
        s = event.get("statusCode")
        if s: target["status"] = int(s)

    def _consume_pending(self, rid: str, kind: str, hop: int) -> None:
        """Consumă `pending`-ul de tip `kind` etichetat exact hopului `hop`.

        Se cheamă doar când hopul `hop` are un slot deschis de tip `kind`.
        """
        pend = self._pending_extra.get(rid, [])
        if not pend: return
        remaining: list[dict[str, Any]] = []
        changed = False
        for p in pend:
            if p.get("kind") == kind and p.get("hop") == hop:
                # Verificăm dacă există un slot deschis pentru acest hop/tip.
                slot = None
                for s in self._slots.get(rid, []):
                    if s["kind"] == kind and s["hop"] == hop and s["event"] is None and not s["closed"]:
                        slot = s
                        break

                if slot:
                    slot["event"] = p["event"]
                    if kind == "request":
                        self._apply_request_extra(rid, hop, p["event"])
                    else:
                        self._apply_response_extra_fields(rid, hop, p["event"])
                    changed = True
                else:
                    remaining.append(p)
            else:
                remaining.append(p)
        if changed:
            self._pending_extra[rid] = remaining

    # ---------------------------------------------------------------- events

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        referer = _clean(_header_ci(request.get("headers") or {}, "referer"))
        init = _initiator_url_as_string(event.get("initiator"))
        resource_type = _clean(event.get("type") or "unknown")
        frame_id = event.get("frameId", "")
        frame_url = self._resolve_frame_url(frame_id)

        redir_resp = event.get("redirectResponse")
        is_redir = bool(redir_resp)
        hops = self._hops.setdefault(rid, [])

        # Starea curentă a cererii.
        prev_state = self.requests.get(rid)
        self.requests[rid] = {
            "url": url, "method": method, "referer": referer,
            "initiator_url": init or (prev_state or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }

        if is_redir:
            # (B) redirectResponse aparține hopului anterior.
            prev_index = len(hops) - 1
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            redir_dict = {"url": redir_url, "status": redir_status, "content_type": "",
                          "frame_id": frame_id, "frame_url": frame_url, "is_redirect": True}
            if prev_index >= 0:
                hops[prev_index]["response"] = dict(redir_dict)

            # (A) redirectHasExtraInfo se referă la hopul anterior.
            rhei = event.get("redirectHasExtraInfo")
            slots = self._slots.setdefault(rid, [])
            if prev_index >= 0:
                if rhei is not True:
                    # Închidem slotul request anterior dacă nu mai așteptăm ExtraInfo.
                    for s in slots:
                        if s["kind"] == "request" and s["hop"] == prev_index and s["event"] is None:
                            s["closed"] = True
                else:
                    # Rhei=True: creăm și un slot response pentru redirect pe hopul anterior.
                    slots.append({"kind": "response", "hop": prev_index, "event": None, "closed": False})
                    self._consume_pending(rid, "response", prev_index)

            # Hopul nou.
            new_index = len(hops)
            hops.append({"request": dict(self.requests[rid]), "response": _empty_response(frame_id, frame_url)})
            self.responses[rid] = dict(redir_dict) # Starea curentă e redirectul

            # (A) Hopul nou primește propriul slot request.
            slots.append({"kind": "request", "hop": new_index, "event": None, "closed": False})
            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid) # Sincronizăm request-ul (referer) dacă a fost consumat pending.
            # Dar responses[rid] rămâne redirect-ul pentru build_meta.
            self.responses[rid] = dict(redir_dict)
        else:
            # Cerere inițială.
            new_index = len(hops)
            new_resp = _empty_response(frame_id, frame_url)
            hops.append({"request": dict(self.requests[rid]), "response": dict(new_resp)})
            self.responses[rid] = dict(new_resp)

            # (A) Fiecare hop are propriul slot request.
            self._slots.setdefault(rid, []).append(
                {"kind": "request", "hop": new_index, "event": None, "closed": False}
            )
            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid)

        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return
        target = self._first_open_slot(rid, "request")
        if target is None:
            # (D) Păstrează separat asocierea.
            hop_label = len(self._hops.get(rid, []))
            self._pending_extra.setdefault(rid, []).append(
                {"kind": "request", "hop": hop_label, "event": event}
            )
            return
        target["event"] = event
        self._apply_request_extra(rid, target["hop"], event)
        if target["hop"] == self._last_hop(rid):
            self._sync_current_state(rid)

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        resp_payload = event.get("response") or {}
        url = _clean(resp_payload.get("url") or "")
        if not url or not rid: return None
        status = int(resp_payload.get("status") or 0)
        h = resp_payload.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type")) or _clean(resp_payload.get("mime", ""))
        frame_id = event.get("frameId", "")
        resp_dict = {"url": url, "status": status, "content_type": ct, "is_redirect": False,
                     "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id)}

        hops = self._hops.get(rid, [])
        cur = len(hops) - 1
        if cur >= 0:
            hops[cur]["response"] = dict(resp_dict)
            # (C) Folosește hasExtraInfo din responseReceived.
            slot_closed = event.get("hasExtraInfo") is False
            self._slots.setdefault(rid, []).append(
                {"kind": "response", "hop": cur, "event": None, "closed": slot_closed}
            )
            if not slot_closed:
                self._consume_pending(rid, "response", cur)

        self._sync_current_state(rid)
        return self.build_meta(rid)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        if not rid: return None
        target = self._first_open_slot(rid, "response")
        if target is None:
            # (D) Etichetăm cu hopul curent pentru response.
            hop_label = max(0, len(self._hops.get(rid, [])) - 1)
            self._pending_extra.setdefault(rid, []).append(
                {"kind": "response", "hop": hop_label, "event": event}
            )
            return None
        target["event"] = event
        self._apply_response_extra_fields(rid, target["hop"], event)
        if target["hop"] == self._last_hop(rid):
            self._sync_current_state(rid)
        return self.build_meta(rid)

    def build_meta(self, rid: str) -> dict[str, Any] | None:
        req = self.requests.get(rid)
        resp = self.responses.get(rid)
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
        self._hops.pop(rid, None); self._slots.pop(rid, None)
        self._pending_extra.pop(rid, None)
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

    def on_request_will_be_sent(self, e: dict) -> None:
        rid = e.get("requestId", "")
        self.correlator.on_request_will_be_sent(e)
        if rid: self._maybe_emit(rid)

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
