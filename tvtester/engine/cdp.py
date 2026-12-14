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
    demonstrabil (pas 23).

    Modelul de memorie:
      - Fiecare hop are propriul slot `request`, creat o singură dată.
      - `redirectResponse` aparține HOPULUI ANTERIOR.
      - `redirectHasExtraInfo=True` păstrează sloturile de request și de
        răspuns ale hopului anterior deschise și înregistrează așteptări
        explicit în cozi separate (una pentru request, una pentru response).
      - `redirectHasExtraInfo=False` sau indicatorul absent închide sloturile
        anterior care nu mai pot primi ExtraInfo.
      - `hasExtraInfo` din `responseReceived` guvernează dacă răspunsul poate
        primi `responseReceivedExtraInfo`.
      - `responseReceivedExtraInfo.headers` sunt headerele brute; sunt aplicate
        direct răspunsului asociat (inclusiv Content-Type).
      - `pending` este limitat per `requestId` și global, evictat FIFO.
      - Cozi de asociere (`_extra_request_queue`, `_extra_response_queue`) sunt
        contorizate în limita globală de memorie.

    Aceste reguli se aplică fără presupuneri despre ordinea sosirii.
    Dacă asocierea unui eveniment rămâne ambiguă, este păstrată neasociată.
    """

    def __init__(self, max_requests: int = 500, max_pending_per_rid: int = 20, max_global_pending: int = 2000) -> None:
        self.max_requests = max_requests
        self.max_pending_per_rid = max_pending_per_rid
        self.max_global_pending = max_global_pending
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}
        self._hops: dict[str, list[dict[str, Any]]] = {}
        self._slots: dict[str, list[dict[str, Any]]] = {}
        self._pending_extra: dict[str, list[dict[str, Any]]] = {}
        # Cozi de așteptare ExtraInfo pentru redirecturi (rhei=True).
        # Fiecare conține indicii de hop care așteaptă un eveniment ExtraInfo.
        self._extra_request_queue: dict[str, list[int]] = {}
        self._extra_response_queue: dict[str, list[int]] = {}

    # ---------------------------------------------------------------- helpers

    def _last_hop(self, rid: str) -> int:
        return len(self._hops.get(rid, [])) - 1

    def _get_eligible_slots(self, rid: str, kind: str, hop: int | None = None) -> list[dict[str, Any]]:
        """Returnează toate sloturile eligibile (deschise și fără eveniment) pentru un hop."""
        return [s for s in self._slots.get(rid, [])
                if s["kind"] == kind and s["event"] is None and not s["closed"]
                and (hop is None or s["hop"] == hop)]

    def _sync_current_state(self, rid: str) -> None:
        """Copiază hopul curent (ultimul) pe starea curentă."""
        hops = self._hops.get(rid, [])
        if not hops: return
        last = hops[-1]
        self.requests[rid] = dict(last["request"])
        self.responses[rid] = dict(last["response"])

    def _apply_request_extra(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["request"]
        ref = _clean(_header_ci(event.get("headers") or {}, "referer"))
        if ref: target["referer"] = ref

    def _apply_response_extra_fields(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        hops = self._hops.get(rid, [])
        if not (0 <= hop < len(hops)): return
        target = hops[hop]["response"]
        # Headerele brute din ExtraInfo se aplică răspunsului asociat.
        h = event.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type"))
        if ct: target["content_type"] = ct
        s = event.get("statusCode")
        if s: target["status"] = int(s)

    def _consume_pending(self, rid: str, kind: str, hop: int) -> None:
        """Consumă `pending`-ul de tip `kind` pentru hopul `hop` dacă nu e ambiguu."""
        pend = self._pending_extra.get(rid, [])
        if not pend: return
        remaining: list[dict[str, Any]] = []
        changed = False
        for p in pend:
            if p.get("kind") == kind and p.get("hop") == hop:
                eligible = self._get_eligible_slots(rid, kind, hop=hop)
                if len(eligible) == 1:
                    slot = eligible[0]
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

    def _add_pending(self, rid: str, kind: str, hop: int, event: dict[str, Any]) -> None:
        """Adaugă un eveniment în pending cu limitare per rid și globală."""
        self._enforce_global_limit()
        pends = self._pending_extra.setdefault(rid, [])
        if len(pends) >= self.max_pending_per_rid:
            pends.pop(0)
        pends.append({"kind": kind, "hop": hop, "event": event})

    def _enforce_global_limit(self) -> None:
        """Elimină intrări veche dacă memoria pending + cozi depășește limita globală."""
        total = (
            sum(len(p) for p in self._pending_extra.values())
            + sum(len(q) for q in self._extra_request_queue.values())
            + sum(len(q) for q in self._extra_response_queue.values())
        )
        if total < self.max_global_pending: return
        # Eliminăm cea mai veche intrare (primul rid din dict, FIFO)
        if self._pending_extra:
            rid = next(iter(self._pending_extra))
            self._pending_extra.pop(rid, None)
        if self._extra_request_queue:
            rid = next(iter(self._extra_request_queue))
            self._extra_request_queue.pop(rid, None)
        if self._extra_response_queue:
            rid = next(iter(self._extra_response_queue))
            self._extra_response_queue.pop(rid, None)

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
        prev_index = len(hops) - 1

        self.requests[rid] = {
            "url": url, "method": method, "referer": referer,
            "initiator_url": init or (self.requests.get(rid) or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }

        if is_redir:
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            redir_dict = {"url": redir_url, "status": redir_status, "content_type": "",
                          "frame_id": frame_id, "frame_url": frame_url, "is_redirect": True}
            if prev_index >= 0:
                hops[prev_index]["response"] = dict(redir_dict)

            rhei = event.get("redirectHasExtraInfo")
            slots = self._slots.setdefault(rid, [])
            if prev_index >= 0:
                if rhei is True:
                    # Slotul de request anterior rămâne deschis pentru ExtraInfo întârziat.
                    self._extra_request_queue.setdefault(rid, []).append(prev_index)
                    # Creăm slot de răspuns pentru hopul anterior.
                    slots.append({"kind": "response", "hop": prev_index, "event": None, "closed": False})
                    self._extra_response_queue.setdefault(rid, []).append(prev_index)
                else:
                    # Închidem sloturile anterior — nu mai pot primi ExtraInfo.
                    for s in slots:
                        if s["kind"] == "request" and s["hop"] == prev_index:
                            s["closed"] = True

            new_index = len(hops)
            hops.append({"request": dict(self.requests[rid]), "response": _empty_response(frame_id, frame_url)})
            slots.append({"kind": "request", "hop": new_index, "event": None, "closed": False})
            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid)
            self.responses[rid] = dict(redir_dict)
        else:
            new_index = len(hops)
            new_resp = _empty_response(frame_id, frame_url)
            hops.append({"request": dict(self.requests[rid]), "response": dict(new_resp)})
            self.responses[rid] = dict(new_resp)
            self._slots.setdefault(rid, []).append(
                {"kind": "request", "hop": new_index, "event": None, "closed": False}
            )
            self._consume_pending(rid, "request", new_index)
            self._sync_current_state(rid)

        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return

        # Dacă există hopuri în coada de așteptare request ExtraInfo (redirectHasExtraInfo=True),
        # asociem evenimentul cu cel mai vechi hop așteptător.
        queue = self._extra_request_queue.get(rid, [])
        if queue:
            target_hop = queue.pop(0)
            eligible = [s for s in self._slots.get(rid, [])
                        if s["kind"] == "request" and s["hop"] == target_hop
                        and s["event"] is None and not s["closed"]]
            if len(eligible) == 1:
                slot = eligible[0]
                slot["event"] = event
                self._apply_request_extra(rid, target_hop, event)
                if target_hop == self._last_hop(rid):
                    self._sync_current_state(rid)
            return

        # Fără redirect activ: asociere generică (deschis/unchanged/close).
        eligible = self._get_eligible_slots(rid, "request")
        if len(eligible) == 1:
            target = eligible[0]
            target["event"] = event
            self._apply_request_extra(rid, target["hop"], event)
            if target["hop"] == self._last_hop(rid):
                self._sync_current_state(rid)
        else:
            self._add_pending(rid, "request", len(self._hops.get(rid, [])), event)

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
            has_extra = event.get("hasExtraInfo")
            slot_closed = has_extra is False
            self._slots.setdefault(rid, []).append(
                {"kind": "response", "hop": cur, "event": None, "closed": slot_closed}
            )

            if slot_closed:
                # Șterge așteptarea de response pentru acest hop (nu va veni ExtraInfo).
                if rid in self._extra_response_queue:
                    self._extra_response_queue[rid] = [h for h in self._extra_response_queue[rid] if h != cur]
                if rid in self._pending_extra:
                    self._pending_extra[rid] = [p for p in self._pending_extra[rid]
                                              if not (p["kind"] == "response" and p["hop"] == cur)]
            else:
                self._consume_pending(rid, "response", cur)

        self._sync_current_state(rid)
        return self.build_meta(rid)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        if not rid: return None

        # Dacă există hopuri în coada de așteptare response ExtraInfo (redirectHasExtraInfo=True).
        queue = self._extra_response_queue.get(rid, [])
        if queue:
            target_hop = queue.pop(0)
            eligible = [s for s in self._slots.get(rid, [])
                        if s["kind"] == "response" and s["hop"] == target_hop
                        and s["event"] is None and not s["closed"]]
            if len(eligible) == 1:
                slot = eligible[0]
                slot["event"] = event
                self._apply_response_extra_fields(rid, target_hop, event)
                if target_hop == self._last_hop(rid):
                    self._sync_current_state(rid)
            return self.build_meta(rid)

        # Fără redirect activ: asociere generică.
        eligible = self._get_eligible_slots(rid, "response")
        if len(eligible) == 1:
            target = eligible[0]
            target["event"] = event
            self._apply_response_extra_fields(rid, target["hop"], event)
            if target["hop"] == self._last_hop(rid):
                self._sync_current_state(rid)
        else:
            self._add_pending(rid, "response", max(0, len(self._hops.get(rid, [])) - 1), event)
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
        self.requests.pop(rid, None)
        self.responses.pop(rid, None)
        self._hops.pop(rid, None)
        self._slots.pop(rid, None)
        self._pending_extra.pop(rid, None)
        self._extra_request_queue.pop(rid, None)
        self._extra_response_queue.pop(rid, None)

    def _evict(self) -> None:
        while len(self.requests) > self.max_requests:
            rid = next(iter(self.requests))
            self.forget(rid)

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
