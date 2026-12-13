"""Observare CDP a traficului de pe pagina Chrome existentă.

Asocierea demonstrabilă `ExtraInfo` (pas 17): fiecare `requestWillBeSent` e un
*hop* (redirect-urile reutilizează același `requestId`), iar evenimentele
`requestWillBeSentExtraInfo` / `responseReceivedExtraInfo` se asociază exact hopului
de unde apar, pe ordinea apariției — fără identificatori de generație inventați.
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

class CdpCorrelator:
    """Corelează evenimentele CDP în hopuri per `requestId` și aplică `ExtraInfo`
    demonstrabil.

    Semantica CDP respectată (conform pas18):
      - Un `requestWillBeSent` = un *hop*; redirect-urile reutilizează același
        `requestId`, deci fiecare eveniment e un hop separat, ordonat după apariție.
      - `redirectResponse` aparține HOPULUI ANTERIOR (corecția 2): răspunsul de
        redirect e stocat în hopul anterior, nu în hopul nou.
      - `redirectHasExtraInfo` se referă la CEREA redirecționată (hopul anterior),
        NU la hopul nou (corecția 1):
        `True` → urmează un `requestWillBeSentExtraInfo` pentru hopul anterior;
        `False` → nu urmează (slotul pe hopul anterior se închide).
      - `hasExtraInfo` (din `responseReceived`) determină dacă RĂSPUNSUL respectiv
        are `responseReceivedExtraInfo`.
      - Ordinea `ExtraInfo` față de evenimentele principale NU e garantată: un
        ExtraInfo poate sosi înaintea sau după evenimentul pe care îl completează.
      - Fiecare `requestWillBeSent` alocă un slot `request` (hopul nou pentru
        cererea inițială; hopul anterior pentru redirect). Un redirect alocă și
        un slot `response` pentru răspunsul de redirect (asociat hopului anterior).
      - Un ExtraInfo se asociază primului slot deschis de tip corespunzător
        (asociere ordonată, demonstrabilă). Dacă nu există un slot demonstrabil,
        se stochează `pending` (cu hopul la care ar fi fost demonstrabil) și se
        consumă doar când un slot corespunzător e alocat — niciodată pe starea
        curentă fără asociere sigură.
      - ExtraInfo pentru un hop anterior NU modifică `requests` sau `responses`
        ale hopului curent (izolarea obiectelor din `_hops`).
      - `Content-Type` provine exclusiv din răspuns (header / `mime` /
        `responseReceivedExtraInfo`), niciodată din cerere.
    """

    def __init__(self, max_requests: int = 500) -> None:
        self.max_requests = max_requests
        self.requests: dict[str, dict[str, Any]] = {}
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}
        # Un hop = starea unui `requestWillBeSent` (sau a unui redirect).
        # `self.requests` / `self.responses` = starea curentă (ultimul hop);
        # `self._hops` = toți hopurile, ordonați după apariție (index în listă).
        # Fiecare hop: {"request": dict, "response": dict} — `request` și
        # `response` sunt copii izolate, deci ExtraInfo nu contaminează starea
        # curentă dacă aparține unui hop anterior.
        self._hops: dict[str, list[dict[str, Any]]] = {}
        # Sloturi deschise per `requestId`, în ordinea apariției:
        #   {"kind": "request"|"response", "hop": int, "event": dict|None, "closed": bool}
        # `hop` indică hopul (index în `self._hops[rid]`) la care slotul e asociat.
        # Un slot e completabil doar cât timp `event is None` și `not closed`.
        self._slots: dict[str, list[dict[str, Any]]] = {}
        # ExtraInfo stocat în avans pentru un hop/slot care nu a fost demonstrat încă.
        # `{"kind": ..., "hop": int, "event": ...}` — `hop` e hopul curent la care
        # ar fi fost demonstrabil (sau hopul inițial `0` dacă nu există hopuri încă).
        # La alocarea unui slot corespunzător, `pending`-ul se consumă ordonat.
        self._pending_extra: dict[str, list[dict[str, Any]]] = {}

    # ---------------------------------------------------------------- helpers

    def _sync_current_state(self, rid: str) -> None:
        """Sincronizează starea curentă cu hopul curent.

        Hopul curent (ultimul din `self._hops[rid]`) conține toate ExtraInfo-urile
        aplicate hopului curent. Le copiem pe starea curentă, ca `build_meta`
        (care citește starea curentă) să le vadă. Hopurile anterioare nu se ating.
        """
        hops = self._hops.get(rid, [])
        if not hops: return
        cur = hops[-1]
        self.requests[rid] = dict(cur["request"])
        self.responses[rid] = dict(cur["response"])

    def _first_open_slot(self, rid: str, kind: str) -> dict[str, Any] | None:
        """Primul slot de tip `kind` încă deschis (`event is None`, `not closed`),
        ordonat după apariție. Asociere demonstrabilă."""
        for s in self._slots.get(rid, []):
            if s["kind"] == kind and s["event"] is None and not s["closed"]:
                return s
        return None

    def _apply_request_extra(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        """Completează hopul `hop` cu un `requestWillBeSentExtraInfo`.

        Se aplică pe starea aceluia hop (nu pe starea curentă), cu fallback la
        hopul curent dacă `hop` e în afara domeniului. Nu salvăm `Content-Type`
        din cerere: nu e dovadă a tipului de media servit de server.
        """
        hops = self._hops.get(rid, [])
        if not hops: return
        target = hops[hop] if 0 <= hop < len(hops) else hops[-1]
        h = event.get("headers") or {}
        ref = _clean(_header_ci(h, "referer"))
        if ref: target["request"]["referer"] = ref

    def _apply_response_extra_fields(self, rid: str, hop: int, event: dict[str, Any]) -> None:
        """Completează răspunsul hopului `hop` cu un `responseReceivedExtraInfo`.

        Se scrie pe starea aceluia hop (nu pe starea curentă); dacă hopul e
        `is_redirect`, `build_meta` nu-l emite ca candidat, deci nu e vizibil.
        """
        hops = self._hops.get(rid, [])
        if not hops: return
        target = hops[hop] if 0 <= hop < len(hops) else hops[-1]
        resp = target["response"]
        h = event.get("headers") or {}
        ct = _clean(_header_ci(h, "content-type"))
        if ct: resp["content_type"] = ct
        s = event.get("statusCode")
        if s: resp["status"] = int(s)

    def _pending_for_kind(self, rid: str, kind: str) -> list[dict[str, Any]]:
        return [p for p in self._pending_extra.get(rid, []) if p.get("kind") == kind]

    def _consume_pending(self, rid: str, kind: str, target_hop: int) -> None:
        """Consumă ordonat `pending`-ul de tip `kind` pentru hopul `target_hop`.

        Un eveniment `pending` se aplică doar dacă e pentru hopul curent
        (`p["hop"] == target_hop`); altfel rămâne `pending` (se va consuma la
        următorul hop corespunzător). Restul (tipuri diferite / alte hopuri)
        se păstrează în `pending`.
        """
        pend = self._pending_extra.get(rid, [])
        if not pend: return
        remaining: list[dict[str, Any]] = []
        consumed = 0
        for p in pend:
            if p.get("kind") == kind and p.get("hop") == target_hop:
                self._consume_one(rid, kind, target_hop, p["event"])
                consumed += 1
            else:
                remaining.append(p)
        if consumed:
            self._pending_extra[rid] = remaining
        # `consumed == 0` → nu s-a consumat nimic; rămâne unchanged.

    def _consume_one(self, rid: str, kind: str, target_hop: int, event: dict[str, Any]) -> None:
        if kind == "request":
            self._apply_request_extra(rid, target_hop, event)
        else:
            self._apply_response_extra_fields(rid, target_hop, event)

    # ---------------------------------------------------------------- events

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return
        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        referer = _clean(_header_ci(req_headers, "referer"))
        init = _initiator_url_as_string(event.get("initiator"))
        resource_type = _clean(event.get("type") or "unknown")
        frame_id = event.get("frameId", "")

        redir_resp = event.get("redirectResponse")
        is_redir = bool(redir_resp)
        # Hopul anterior (indexul în `self._hops[rid]`). `redirectHasExtraInfo`
        # se referă la CEREA redirecționată — hopul anterior, nu hopul nou.
        prev_hop_index = len(self._hops.get(rid, [])) - 1
        # Hopul nou (indexul alocat la adăugare).
        new_hop_index = len(self._hops.get(rid, []))

        # Starea curentă a cererii: NOUA cerere (hopul nou). NU moștenim
        # `referer` de la hopul anterior (ar contamina). `initiator_url` e
        # o proprietate stabilă — o păstrăm dacă eventul curent nu o are.
        prev = self.requests.get(rid)
        self.requests[rid] = {
            "url": url, "method": method, "referer": referer,
            "initiator_url": init or (prev or {}).get("initiator_url", ""),
            "resource_type": resource_type,
        }

        hops = self._hops.setdefault(rid, [])

        if is_redir:
            # ------------------------------------------------------------------
            # Redirect (pas 18, corecția 2): `redirectResponse` aparține
            # HOPULUI ANTERIOR, nu hopului nou. Actualizăm răspunsul hopului
            # anterior cu răspunsul de redirect; hopul nou primește cererea
            # nouă, iar răspunsul său rămâne gol (vine prin `responseReceived`).
            # ------------------------------------------------------------------
            redir_url = _clean(redir_resp.get("url", ""))
            redir_status = int(redir_resp.get("status") or 302)
            # Răspunsul de redirect e starea curentă (pentru emitere), dar
            # în hop e asociat hopului anterior.
            self.responses[rid] = {
                "url": redir_url, "status": redir_status, "content_type": "",
                "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id),
                "is_redirect": True
            }
            # Actualizăm hopul anterior: răspunsul lui e acum redirect-ul.
            if prev_hop_index >= 0:
                hops[prev_hop_index]["response"] = dict(self.responses[rid])
            # Hopul nou: cererea nouă, răspuns gol.
            new_response = {
                "url": "", "status": 0, "content_type": "",
                "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id),
                "is_redirect": False
            }
            hops.append({"request": dict(self.requests[rid]), "response": new_response})
            # `redirectHasExtraInfo` se referă la hopul anterior (corecția 1):
            #   `True` → urmează un `requestWillBeSentExtraInfo` pentru hopul
            #            anterior → slot `request` deschis pe hopul anterior.
            #   `False`/absent → nu urmează → închidem slotul `request` pe
            #            hopul anterior (dacă există).
            # NU alocăm indicatorul hopului nou (corecția 1: „nu aloca acest
            # indicator hopului nou").
            rhei = event.get("redirectHasExtraInfo")
            if rhei is True:
                self._slots.setdefault(rid, []).append(
                    {"kind": "request", "hop": prev_hop_index, "event": None, "closed": False}
                )
            else:
                for s in self._slots.get(rid, []):
                    if s["kind"] == "request" and s["hop"] == prev_hop_index and s["event"] is None:
                        s["closed"] = True
            # Slotul `response` pentru răspunsul de redirect: asociat hopului
            # anterior (corecția 2), NU hopului nou.
            if prev_hop_index >= 0:
                self._slots.setdefault(rid, []).append(
                    {"kind": "response", "hop": prev_hop_index, "event": None, "closed": False}
                )
            # Consumăm ordonat ExtraInfo-urile `pending` pentru hopul anterior:
            #  - `request` pe hopul anterior, doar dacă slotul e deschis.
            #  - `response` pe răspunsul de redirect (hopul anterior).
            if rhei is True:
                self._consume_pending(rid, "request", prev_hop_index)
            self._consume_pending(rid, "response", prev_hop_index)
        else:
            # Cerere inițială: hop nou cu cererea și răspuns gol.
            new_response = {
                "url": "", "status": 0, "content_type": "",
                "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id),
                "is_redirect": False
            }
            self.responses[rid] = new_response
            hops.append({"request": dict(self.requests[rid]), "response": dict(new_response)})
            # Slot `request` pentru hopul nou (deschis — CDP poate emite
            # `requestWillBeSentExtraInfo` indiferent de indicator).
            self._slots.setdefault(rid, []).append(
                {"kind": "request", "hop": new_hop_index, "event": None, "closed": False}
            )
            # Consumăm ordonat ExtraInfo-urile `pending` de request pe hopul
            # nou.
            self._consume_pending(rid, "request", new_hop_index)
            # Sincronizăm starea curentă cu hopul nou: ExtraInfo aplicat
            # hopului nou trebuie să fie vizibil în starea curentă.
            self._sync_current_state(rid)
        # În caz de redirect, starea curentă e deja corectă:
        # `self.requests[rid]` = cererea nouă, `self.responses[rid]` = redirect.
        # ExtraInfo aplicat hopului anterior rămâne în `self._hops[prev_hop_index]`
        # și NU contaminează starea curentă (izolarea obiectelor din `_hops`).
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        rid = event.get("requestId", "")
        if not rid: return
        target = self._first_open_slot(rid, "request")
        if target is None:
            # Niciun slot demonstrabil deschis: stocare `pending`. `hop` e
            # hopul curent (ultimul hop) la care ar fi fost demonstrabil —
            # ExtraInfo care sosește `înaintea` slotului e mereu pentru hopul
            # curent. Dacă nu există hopuri încă, hop-ul care va fi alocat
            # e `0` (hopul inițial) — nu `None` (problema 5).
            hops = self._hops.get(rid, [])
            pending_hop = len(hops) - 1 if hops else 0
            self._pending_extra.setdefault(rid, []).append(
                {"kind": "request", "hop": pending_hop, "event": event}
            )
            return
        target["event"] = event
        self._apply_request_extra(rid, target["hop"], event)
        self._sync_current_state(rid)

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        resp_payload = event.get("response") or {}
        url = _clean(resp_payload.get("url") or "")
        if not url or not rid: return None
        status = int(resp_payload.get("status") or 0)
        h = resp_payload.get("headers") or {}
        # `content_type` provine exclusiv din răspuns: header sau `mime`.
        ct = _clean(_header_ci(h, "content-type")) or _clean(resp_payload.get("mime", ""))
        frame_id = event.get("frameId", "")

        self.responses[rid] = {
            "url": url, "status": status, "content_type": ct, "is_redirect": False,
            "frame_id": frame_id, "frame_url": self._resolve_frame_url(frame_id)
        }
        # Răspunsul final completează hopul curent (nu creează hop nou):
        # `on_response_received` nu e un hop nou, ci completează hopul curent
        # cu răspunsul final. Hopul curent e ultimul din `self._hops[rid]`.
        hops = self._hops.get(rid, [])
        if hops:
            hops[-1]["response"] = dict(self.responses[rid])

        # `hasExtraInfo` decide orientarea slotului (problema 3):
        #   - `True`/absent: alocăm un slot `response` deschis (ExtraInfo urmează).
        #   - `False`: alocăm un slot `response` închis (nu urmează ExtraInfo
        #    demonstrabil — nu se mai asociază nimic pe hopul curent).
        # Alocăm indiferent de `hasExtraInfo`, dar starea slotului (`closed`)
        # guvernează dacă se consumă `pending`/se completează. Slotul `response`
        # e asociat ultimului hop existent (cel curent): `on_response_received`
        # NU creează un hop nou, ci completează hopul curent cu răspunsul final.
        hops = self._hops.get(rid, [])
        hop_index = len(hops) - 1 if hops else 0
        slot_closed = event.get("hasExtraInfo") is False
        self._slots.setdefault(rid, []).append(
            {"kind": "response", "hop": hop_index, "event": None, "closed": slot_closed}
        )

        # Consumăm ordonat ExtraInfo-urile `pending` de response, doar dacă
        # `hasExtraInfo` nu e `False` (problema 5: nu se aplică pe starea
        # curentă fără explicație demonstrabilă).
        if not slot_closed:
            self._consume_pending(rid, "response", hop_index)
        # Sincronizăm starea curentă cu hopul curent: dacă am consumat
        # `pending` de response pe hopul curent, starea curentă trebuie să
        # reflecteze ExtraInfo-ul aplicat (altfel `build_meta` nu-l vede).
        self._sync_current_state(rid)
        return self.build_meta(rid)

    def on_response_received_extra_info(self, event: dict[str, Any]) -> dict[str, Any] | None:
        rid = event.get("requestId", "")
        if not rid: return None
        # Primul slot `response` deschis (ordonat, demonstrabil). Un slot
        # închis (completat deja sau `hasExtraInfo=False`) NU mai primește
        # ExtraInfo — asociere nedemonstrabilă (problema 4).
        target = self._first_open_slot(rid, "response")
        if target is None:
            # Stocare `pending`. `hop` e hopul curent (ultimul hop) la care ar
            # fi fost demonstrabil — ExtraInfo care sosește `înaintea` slotului
            # e mereu pentru hopul curent. Dacă nu există hopuri încă, hop-ul
            # care va fi alocat e `0` (hopul inițial) — nu `None`.
            hops = self._hops.get(rid, [])
            pending_hop = len(hops) - 1 if hops else 0
            self._pending_extra.setdefault(rid, []).append(
                {"kind": "response", "hop": pending_hop, "event": event}
            )
            return None
        target["event"] = event
        self._apply_response_extra_fields(rid, target["hop"], event)
        # Dacă am aplicat pe hopul curent, sincronizez starea curentă ca
        # `build_meta` s-o vadă. Dacă am aplicat pe un hop anterior, starea
        # curentă NU se atinge (problema 5).
        self._sync_current_state(rid)
        return self.build_meta(rid)

    def build_meta(self, rid: str) -> dict[str, Any] | None:
        # Folosim starea curentă: `self.requests[rid]` / `self.responses[rid]`.
        # ExtraInfo aplicat hopului curent scrie pe `self._hops[rid][-1]`, care
        # e identic cu starea curentă când nu s-a aplicat nimic. Dacă ExtraInfo
        # s-a aplicat hopului anterior (un hop anterior), starea curentă NU e
        # contaminată — exact ce vrem (problema 1, 5).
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
