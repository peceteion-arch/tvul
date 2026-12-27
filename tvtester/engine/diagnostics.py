"""Observații diagnostice: răspunsuri `.asp` / `.php` servite ca `application/octet-stream`.

Strict pasiv: citește doar metadate (URL, status, headere, resource type, frame,
initiator). Nu face cereri, nu citește corpuri, nu produce `StreamCandidate` și
nu ajunge la FFprobe. URL-urile păstrate și logate sunt mascate.

`initiator` există doar în CDP. Sesiunea CDP a paginii nu vede iframe-urile
cross-origin izolate în alt proces, de aceea se deschide câte o sesiune și pentru
acestea. Dacă cererea pleacă înaintea atașării, initiatorul rămâne necunoscut.
"""

from __future__ import annotations

import hashlib
import re
from collections import deque
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..config import MAX_REPEATS
from .candidates import _clean, _frame_url

_EXT_RE = re.compile(r"\.(asp|php)$", re.IGNORECASE)
_CONTENT_TYPE = "application/octet-stream"
_UNKNOWN = "indisponibil"

MAX_OBSERVATIONS = 500     # păstrate în memorie
MAX_LOG_PER_SESSION = 300  # linii de log pe canal deschis
_MAX_INITIATORS = 500
_MAX_CDP_SESSIONS = 30


def is_asp_php_url(url: str) -> bool:
    try:
        return bool(_EXT_RE.search(urlsplit(url).path))
    except ValueError:
        return False


def is_diagnostic_response(url: str, content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return mime == _CONTENT_TYPE and is_asp_php_url(url)


def _mask_segment(segment: str) -> str:
    """Maschează un segment de cale care poate fi token; păstrează extensia."""
    if "=" in segment:  # parametri în cale: ;jsessionid=..., token=...
        return segment.split("=", 1)[0] + "=***"
    stem, dot, ext = segment.rpartition(".")
    if not dot:
        stem, ext = segment, ""
    if len(stem) >= 24 or (len(stem) >= 16 and any(ch.isdigit() for ch in stem)):
        stem = stem[:4] + "***"
    return stem + dot + ext


def mask_diag_url(url: str) -> str:
    """Mai strict decât `mask_url`: TOATE valorile din query, userinfo, fragment
    și segmentele de cale care arată a token. Numele parametrilor rămân."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    if parts.scheme not in ("http", "https"):
        return f"{parts.scheme}:***" if parts.scheme else "***"
    pairs = []
    for pair in parts.query.split("&"):
        if pair:
            key, sep, _value = pair.partition("=")
            pairs.append(f"{key}=***" if sep else "***")  # fără «=»: poate fi chiar tokenul
    path = "/".join(_mask_segment(s) for s in parts.path.split("/"))
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, netloc, path, "&".join(pairs), ""))


def _url_id(url: str) -> str:
    """Identificator scurt al căii (fără query), ca URL-urile mascate să poată fi deosebite."""
    return hashlib.sha256(url.split("?", 1)[0].encode("utf-8", "replace")).hexdigest()[:8]


def _initiator_text(initiator: Any) -> str:
    """Tipul + scriptul/documentul inițiator (pentru XHR/Fetch URL-ul e în `stack`)."""
    if not isinstance(initiator, dict):
        return ""
    url, line = initiator.get("url") or "", initiator.get("lineNumber")
    stack = initiator.get("stack")
    while not url and isinstance(stack, dict):
        for frame in stack.get("callFrames") or []:
            if frame.get("url"):
                url, line = frame["url"], frame.get("lineNumber")
                break
        stack = stack.get("parent")
    text = str(initiator.get("type") or "other")
    if url:
        text += f" {mask_diag_url(url)}"
        if isinstance(line, int):
            text += f":{line + 1}"
    return _clean(text)


class DiagnosticRecorder:
    """Observațiile unui browser; separate de candidații de stream."""

    def __init__(self) -> None:
        self.observations: deque[dict[str, Any]] = deque(maxlen=MAX_OBSERVATIONS)
        self._counts: dict[tuple[str, int], int] = {}
        self._logged = 0
        self._initiators: dict[str, str] = {}  # URL original (doar în memorie) -> text mascat
        self._sessions: dict[Any, Any] = {}    # pagină / iframe -> sesiune CDP

    def new_session(self) -> None:
        """Alt canal: limitele de log pornesc de la zero; observațiile rămân."""
        self._counts.clear()
        self._logged = 0

    # --- CDP (numai pentru initiator) ---

    def on_request_will_be_sent(self, event: dict) -> None:
        url = (event.get("request") or {}).get("url") or ""
        if not is_asp_php_url(url):
            return
        if len(self._initiators) >= _MAX_INITIATORS:
            self._initiators.pop(next(iter(self._initiators)))
        self._initiators[url] = _initiator_text(event.get("initiator"))

    async def watch(self, context: Any, target: Any) -> None:
        """Ascultă `Network.requestWillBeSent` pe pagină sau pe un iframe izolat.

        Un iframe din același proces nu are sesiune proprie (CDP refuză): e deja
        văzut de sesiunea paginii.
        """
        await self.unwatch(target)  # după o navigare iframe-ul poate avea alt proces
        if len(self._sessions) >= _MAX_CDP_SESSIONS:
            return
        try:
            session = await context.new_cdp_session(target)
            session.on("Network.requestWillBeSent", self.on_request_will_be_sent)
            # Fără buffer de corpuri: ne interesează doar evenimentele.
            await session.send("Network.enable",
                               {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
        except Exception:  # noqa: BLE001 - diagnosticul nu are voie să strice redarea
            return
        self._sessions[target] = session

    async def unwatch(self, target: Any) -> None:
        session = self._sessions.pop(target, None)
        if session is None:
            return
        try:
            await session.detach()
        except Exception:  # noqa: BLE001 - deja închisă
            pass

    # --- observații ---

    def observe(self, response: Any) -> tuple[bool, str]:
        """(este diagnostic, linia de log sau '' dacă e repetiție ascunsă)."""
        url = response.url
        headers = response.headers or {}
        content_type = headers.get("content-type", "")
        if not is_diagnostic_response(url, content_type):
            return False, ""

        request = response.request
        try:
            frame = _frame_url(response.frame)
        except Exception:  # noqa: BLE001 - ex. cerere de service worker, fără frame
            frame = ""
        length = str(headers.get("content-length", "")).strip()
        item = {
            "url": mask_diag_url(url),
            "id": _url_id(url),
            "status": response.status,
            "content_type": _clean(content_type),
            "resource_type": request.resource_type,
            "referer": mask_diag_url(request.headers.get("referer", "")),
            "initiator": self._initiators.get(url, ""),
            "frame": mask_diag_url(frame),
            "size": int(length) if length.isdigit() else None,
        }
        self.observations.append(item)

        key = (item["id"], item["status"])
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if count > MAX_REPEATS + 1 or self._logged > MAX_LOG_PER_SESSION:
            return True, ""
        self._logged += 1
        if self._logged > MAX_LOG_PER_SESSION:
            return True, "DIAG octet-stream: limită de log atinsă; restul sunt ascunse"
        if count > MAX_REPEATS:
            return True, f"DIAG octet-stream id={item['id']}: repetări ascunse"

        size = f"{item['size']} B" if item["size"] is not None else _UNKNOWN
        return True, (
            f"DIAG octet-stream [{item['status']} | {item['resource_type']}] {item['url']}"
            f" | id={item['id']} | Content-Type={item['content_type']} | dimensiune={size}"
            f" | Referer={item['referer'] or _UNKNOWN}"
            f" | initiator={item['initiator'] or _UNKNOWN}"
            f" | frame={item['frame'] or _UNKNOWN}"
        )
