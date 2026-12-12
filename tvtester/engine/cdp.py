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

import os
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
        # `generation` crește la fiecare redirect: un ExtraInfo vechi (cu
        # generația N-1) nu se asociază unui răspuns ulterior (generația N).
        self.responses: dict[str, dict[str, Any]] = {}
        self._frames: dict[str, str] = {}

    # --- Evenimente Network (structuri reale CDP) -----------

    def on_request_will_be_sent(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSent`.

        Structură reală:
          `requestId`, `loaderId`, `documentURL`,
          `request`: {`url`, `method`, `headers`, ...},
          `type` (resourceType la nivel de eveniment, ex. "XHR", "Script", ...),
          `initiator` (dict cu `type` și `url`/`origin`)
        """
        req_id = event.get("requestId", "")
        if not req_id:
            return

        request = event.get("request") or {}
        url = _clean(request.get("url") or "")
        method = _clean(request.get("method") or "GET")
        req_headers = request.get("headers") or {}
        content_type = _clean(_header_ci(req_headers, "content-type"))
        referer = _clean(_header_ci(req_headers, "referer"))
        # `initiator` e disponibil DOAR la `requestWillBeSent` (cerința 2, pas4).
        initiator_url = _clean(self._initiator_url(event.get("initiator")))

        prev = self.requests.get(req_id)
        if prev is None:
            entry = {
                "url": url,
                "method": method,
                "content_type": content_type,
                "referer": referer,
                "initiator_url": initiator_url,
                "resource_type": _clean(event.get("type", "")),
                "redirected_from": "",
                "generation": 0,
            }
        else:
            # Re-emis la redirect (același `requestId`, URL nou): păstrăm
            # initiator-ul și referer/metoda inițiale dacă noul eveniment
            # nu le are (cerința 5 din pas3, pas4 §1). `generation` crește —
            # un ExtraInfo de la generația veche nu se mai asociază
            # răspunsului de la generația nouă (pas5 §2, redirect-uri).
            entry = dict(prev)
            entry["generation"] = prev.get("generation", 0) + 1
            entry["url"] = url or prev.get("url", "")
            if method:
                entry["method"] = method
            if referer:
                entry["referer"] = referer
            if content_type:
                entry["content_type"] = content_type
            if event.get("type"):
                entry["resource_type"] = _clean(event["type"])
            # `initiator_url`: e rescris doar dacă cel vechi era gol.
            if initiator_url:
                entry["initiator_url"] = initiator_url
            entry["redirected_from"] = prev.get("url", "")

        self.requests[req_id] = entry
        # Un nou request (sau redirect) invalidă răspunsul anterior stocat
        # pentru același `requestId` — altfel un răspuns vechi s-ar asocia
        # cererii noi (pas5 §2, cerința E).
        self.responses.pop(req_id, None)
        self._evict()

    def on_request_extra_info(self, event: dict[str, Any]) -> None:
        """`Network.requestWillBeSentExtraInfo`.

        Structură reală (Chrome DevTools Protocol curent):
          `requestId`,
          `headers` (headerii de request — case-mixed),
          `cookieHeader` (se ignoră — cerința E),
          `headersOfLength`,
          `initiator` — **absent** în protocolul real (cerința 2, pas4).

        NU conține `url` / `method` — doar *suplimentează* `requestWillBeSent`.
        Funcționează corect indiferent de ordine:
        - Dacă `requestWillBeSent` a venit deja: completează referer/ct dacă
          lipsesc;
        - Dacă ExtraInfo ajunge primul: creează o intrare parțială;
          `requestWillBeSent` o va merge fără a pierde metadatele.
        """
        req_id = event.get("requestId", "")
        if not req_id:
            return

        extra_headers = event.get("headers") or {}
        extra_referer = _clean(_header_ci(extra_headers, "referer"))
        extra_content_type = _clean(_header_ci(extra_headers, "content-type"))
        # Nu citim `initiator` din ExtraInfo (protocolul real nu îl are).
        # `cookieHeader` e ignorat explicit (cerința E).

        entry = self.requests.get(req_id)
        if entry is None:
            # ExtraInfo ajunge înainte de `requestWillBeSent` (cerința 1, pas4
            # secțiunea B). Creează intrare parțială; `requestWillBeSent`
            # o va merge.
            entry = {
                "url": "", "method": "", "content_type": "",
                "referer": "", "initiator_url": "", "resource_type": "",
                "redirected_from": "",
            }
            self.requests[req_id] = entry
            self._evict()

        # Fără suprascriere: ExtraInfo completează *doar* ce nu e deja cunoscut.
        if extra_referer and not entry.get("referer"):
            entry["referer"] = extra_referer
        if extra_content_type and not entry.get("content_type"):
            entry["content_type"] = extra_content_type

    def on_response_received(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """`Network.responseReceived` — structura REALĂ:
        - `requestId`
        - `type` (la top-level, ex. "XHR", "Document", "Script", "Media")
        - `frameId`, `loaderId`, `processId`, `timestamp`
        - `response`: {`url`, `status`, `statusText`, `headers`, `mime`, ...}

        Dacă `requestWillBeSent` / `ExtraInfo` nu au venit încă (cerința 4,
        pas4), metadatele lipsă rămân `""`; `Capture._on_cdp_meta` va
        re-completa candidatul când evenimentele lipsă vor sosi.
        """
        resp = event.get("response") or {}
        req_id = event.get("requestId", "")

        url = _clean(resp.get("url") or "")
        if not url:
            return None

        status = int(resp.get("status") or 0)
        resp_headers = resp.get("headers") or {}
        # `Content-Type` e citit case-insensitiv; fallback la `mime`.
        content_type = _clean(_header_ci(resp_headers, "content-type")) or _clean(
            resp.get("mime", "")
        )
        # `type` e la top-level la evenimentul real — nu sub `params`.
        resource_type = _clean(event.get("type", ""))

        req_info = self.requests.get(req_id, {})
        referrer = _clean(req_info.get("referer", "")) or _clean(
            _header_ci(resp_headers, "referer")
        )

        initiator_url = _clean(req_info.get("initiator_url", ""))
        method = req_info.get("method", "GET") or "GET"

        # Păstrăm răspunsul REAL (status, frame, content_type, url) per
        # `requestId`, cu generația curentă. E sursa pentru re-emitere
        # (pas5 §2): ExtraInfo nu-l reconstruiește din valori inventate.
        generation = req_info.get("generation", 0)
        self.responses[req_id] = {
            "generation": generation,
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

    # --- Frames: asociere `frameId` ↔ URL (cerința 3, pas4) --

    def set_frames(self, frames: list[dict[str, str]]) -> None:
        """Înregistrează URL-urile frame-urilor (din `Page.getFrameTree`).

        `frames` e o listă de `{"frameId": "f1", "url": "https://embed/..."}`.
        E apelat de `Capture.register_frames()` la atașare CDP.
        """
        for f in frames or []:
            fid = f.get("frameId")
            url = f.get("url")
            if fid:
                self._frames[fid] = _clean(url or "")

    def on_frame_navigated(self, event: dict[str, Any]) -> None:
        """`Page.frameNavigated` — actualizează maparea `frameId` → URL.

        Structură reală:
          `frame`: {`id`, `url`, ...},
          `loaderId`, `name`, ...
        """
        frame = event.get("frame") or {}
        fid = frame.get("id")
        if fid:
            self._frames[fid] = _clean(frame.get("url", ""))

    def _resolve_frame_url(self, frame_id: str) -> str:
        """URL-ul frame-ului după `frameId`. '' dacă nu e cunoscut (cerința:
        NU inventa valori)."""
        if not frame_id:
            return ""
        return self._frames.get(frame_id, "")

    def forget(self, req_id: str) -> None:
        self.requests.pop(req_id, None)
        self.responses.pop(req_id, None)

    # --- Utilitare ---------------------------------------

    @staticmethod
    def _initiator_url(raw: Any) -> str:
        """Extrage URL-ul de initiator din CDP `initiator` (doar din
        `requestWillBeSent`; protocolul real nu trimite `initiator` la
        `requestWillBeSentExtraInfo`).

        Structura reală:
        - `{"type": "script", "url": "https://h/entry.js"}` (initiator JS)
        - `{"type": "userInteraction", ...}` (click — nu URL de script)
        - `{"type": "other", "url": "https://h/orig.html"}` (origin)
        - `None` / absent.
        """
        if isinstance(raw, dict):
            # `url` e URL-ul script-ului; `origin` e origin-ul paginii.
            # `url` e mai specific — îl preferăm dacă e disponibil.
            return raw.get("url") or raw.get("origin") or ""
        if isinstance(raw, str):
            return raw
        return ""

    def _evict(self) -> None:
        if len(self.requests) > self.max_requests:
            excess = len(self.requests) - self.max_requests
            for key in list(self.requests)[:excess]:
                self.requests.pop(key, None)

    def masked_url(self, url: str) -> str:
        """Alias public pentru log: maschează tokenii, nu și forma URL-ului."""
        return mask_url(url)


class CdpObserver:
    """Subscrivant la evenimente CDP pe o pagina Playwright existentă.

    Nu deschide un browser separat; folosește `context.new_cdp_session(page)`
    (Chromium/Chrome). Evenimentele sunt pasate unui callback; `CdpObserver`
    nu emite direct la UI.

    Dacă `Network.enable` eșuează după crearea sesiunii, sesiunea e curățată
    (cerința 6 din pas3): `session.detach()` e apelat și `session` e setat
    la `None`.
    """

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
        """Callback invocat pentru fiecare eveniment `Network.responseReceived`
        care are un URL. E locul unde `Capture` / `SnifferMixin` se conectează.
        """
        self._on_meta = callback

    async def attach(self, context, page) -> bool:
        """Deschide o sesiune CDP pe pagina existentă și abonează evenimentele.

        Returnează `True` dacă CDP e activ; `False` dacă nu e disponibil
        sau dacă `Network.enable` a eșuat (în care caz sesiunea e curățată,
        cerința 6 din pas3).

        Se abonează și la `Page.frameNavigated` ca să actualizeze maparea
        `frameId` → URL *în timp real* — iframe-urile pot fi create *după*
        atașarea CDP (cerința 3, pas4).
        """
        session = None
        try:
            session = await context.new_cdp_session(page)
        except Exception:  # noqa: BLE001 - nu e Chromium sau CDP indisponibil
            return False

        # E necesar `Page.enable` ca să primim `Page.frameNavigated` (cerința 3).
        try:
            await session.send("Page.enable")
        except Exception:  # noqa: BLE001
            pass  # `Page.enable` eșec nu e fatal; Network încă funcționează

        try:
            await session.send("Network.enable")
        except Exception:  # noqa: BLE001 - `Network.enable` eșuat: curățăm sesiunea
            try:
                await session.detach()
            except Exception:
                pass
            return False

        self._session = session

        session.on("Network.requestWillBeSent", self._on_request_will_be_sent)
        session.on("Network.requestWillBeSentExtraInfo",
                   self._on_request_extra_info)
        session.on("Network.responseReceived", self._on_response_received)
        session.on("Network.loadingFailed", self._on_loading_failed)
        session.on("Page.frameNavigated", self._on_frame_navigated)
        return True

    async def detach(self) -> None:
        """Închide sesiunea CDP fără a afecta pagina sau alte funcționalități.

        Detașarea elimină toți handlerii, trimite `Network.disable` și
        `Page.disable`, apoi `session.detach()`. E idempotent: a doua
        apelare e no-op.
        """
        session = self._session
        self._session = None
        if session is None:
            return
        # Eliminăm handlerii mereu (chiar dacă sesiunea e moartă, `remove_listener`
        # e toleranț). `Network.disable` / `Page.disable` nu-s critice: chiar dacă
        # eșuează, `session.detach()` SE ÎNCERCĂ (cerința 5, pas5).
        for name, cb in (
            ("Network.requestWillBeSent", self._on_request_will_be_sent),
            ("Network.requestWillBeSentExtraInfo", self._on_request_extra_info),
            ("Network.responseReceived", self._on_response_received),
            ("Network.loadingFailed", self._on_loading_failed),
            ("Page.frameNavigated", self._on_frame_navigated),
        ):
            try:
                session.remove_listener(name, cb)
            except Exception:  # noqa: BLE001
                pass
        for method in ("Network.disable", "Page.disable"):
            try:
                await session.send(method)
            except Exception:  # noqa: BLE001 - disable eșuat: continuăm spre detach
                pass
        try:
            await session.detach()
        except Exception:  # noqa: BLE001 - sesiunea e deja închisă / pagina s-a dus
            pass

    # --- handleri (toți async-free, nu aruncă) -------------

    def _on_request_will_be_sent(self, event: dict) -> None:
        try:
            self._correlator.on_request_will_be_sent(event)
        except Exception:  # noqa: BLE001
            pass

    def _on_response_received(self, event: dict) -> None:
        meta = self._correlator.on_response_received(event)
        if meta is None:
            return
        req_id = event.get("requestId", "")
        self._remember_meta(meta, req_id)
        # Emitem doar dacă e un răspuns HTTP-succes (cerința B, pas5: un 403
        # NU produce candidat). `Capture._on_cdp_meta` aplică totuși
        # `is_candidate_response` (care respinge 4xx), deci e dublă protecție.
        if int(meta.get("status") or 0) >= 400:
            return
        if self._on_meta is not None:
            try:
                self._on_meta(meta)
            except Exception:  # noqa: BLE001
                pass

    def _on_request_extra_info(self, event: dict) -> None:
        """`requestWillBeSentExtraInfo` — *completare* metadatele cererii.

        Nu emite candidat pe cont propriu (cerința 1, pas5): emisia se face
        doar la `responseReceived`. Dacă ExtraInfo ajunge *după* un răspuns
        deja emis, re-emitem candidatul completat ca `Capture` să-l completeze
        (prin `CandidateCollector.enrich`).
        """
        try:
            req_id = event.get("requestId", "")
            self._correlator.on_request_extra_info(event)
            if req_id:
                self._maybe_reemit(req_id)
        except Exception:  # noqa: BLE001
            pass

    def _maybe_reemit(self, req_id: str) -> None:
        """Re-emite candidatul asociat `requestId`, DAR DOAR dacă există deja
        un răspuns real (cerințele 1 și 2, pas5).

        - ExtraInfo înainte de `responseReceived` → **nu** emite nimic
          prematur (`responses` gol).
        - ExtraInfo după `responseReceived` → re-emite, folosind metadatele
          răspunsului REAL (status, `frame_url`, content_type) și cererea
          completată, cu generația curentă.
        - Redirect (generație mai mare): un ExtraInfo vechi nu se mai
          asociază răspunsului nou (`generation` nu coincide).
        """
        entry = self._correlator.requests.get(req_id)
        resp = self._correlator.responses.get(req_id)
        if entry is None or resp is None:
            return  # încă nu există răspuns real → nu emitem
        # Generația răspunsului trebuie să fie egală cu cea a cererii
        # curente; altfel e un ExtraInfo vechi (redirect) → ignorăm.
        if resp.get("generation") != entry.get("generation"):
            return

        meta = {
            "url": resp.get("url", entry.get("url", "")),
            "referer": entry.get("referer", ""),
            "method": entry.get("method", "GET") or "GET",
            "status": resp.get("status", 0),  # statusul REAL, nu 200 inventat
            "content_type": entry.get("content_type", "") or resp.get("content_type", ""),
            "resource_type": entry.get("resource_type", "unknown").lower(),
            "frame_url": resp.get("frame_url", ""),  # frame_url real, nu ""
            "initiator_url": entry.get("initiator_url", ""),
        }
        if not meta["url"]:
            return
        self._remember_meta(meta, req_id)
        if self._on_meta is not None:
            try:
                self._on_meta(meta)
            except Exception:  # noqa: BLE001
                pass

    def _remember_meta(self, meta: dict[str, Any], req_id: str = "") -> None:
        """Păstrează metadatele emise per `requestId`, ca să nu re-emitem
        degeaba și ca să corelăm dedup-ul cu `CandidateCollector`."""
        if req_id:
            self._emitted_meta[req_id] = meta

    def _on_loading_failed(self, event: dict) -> None:
        # `loadingFailed` e util doar pentru deduplicare / log; nu păstrăm
        # candidați pentru el (cerința 3 din pas1).
        self._correlator.forget(event.get("requestId", ""))

    def _on_frame_navigated(self, event: dict) -> None:
        """Actualizează maparea `frameId` → URL (cerința 3, pas4).

        E apelat la fiecare navigare de frame (inclusiv iframe-urile
        create *după* atașarea CDP și navigările ulterioare).
        """
        try:
            self._correlator.on_frame_navigated(event)
        except Exception:  # noqa: BLE001
            pass

    # --- utilitar de log opțional --------------------------

    @staticmethod
    def log_line(meta: dict[str, Any]) -> str | None:
        """O linie de log opțională (URL mascat). Null dacă debug off."""
        if not os.getenv("TVTESTER_CDP_DEBUG"):
            return None
        return (f"[cdp] {meta.get('resource_type')} [{meta.get('status')}]: "
                f"{mask_url(meta.get('url', ''))}")
