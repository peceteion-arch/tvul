"""Candidați alternativi de stream: descoperire, clasificare și păstrare (Pas 1).

Se lucrează DOAR cu metadatele traficului (URL, referer, metodă, status,
Content-Type, resource type, frame/initiator). NU se consideră un HTTP 200
drept stream, NU se descarcă corpuri și NU se persistă în catalog — alegea
streamului corect e lăsată pasului FFprobe/FFmpeg.

Funcțiile de aici sunt puri, ca să fie testabili fără browser.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ..config import LOG_CANDIDATE_HTML, LOG_CANDIDATE_MEDIA
from ..models import StreamCandidate

# Răspunsuri XHR/FETCH de tip HTML care pot fi, în realitate, streamuri servite ca pagini.
# Ex. DIGI SPORT 1: un URL .htm de pe cdn.akamaisqli.site a pornit efectiv în VLC.
_HTML_CANDIDATE_RE = re.compile(
    r"\.(html?|m3u8|mpd|ts|m4s|cmfv|cmfa|aac|mp4)(?:[?#]|$)", re.IGNORECASE
)

# Semne de media care merită păstrat candidatul, indiferent de resource type.
_MEDIA_SIGNAL_RE = re.compile(
    r"mpegurl|mp2t|dash\+xml|video/|audio/|cmf|\.ts\b|\.m4s|\.m3u8|\.mpd", re.IGNORECASE
)

# Parametrii sensibili din query: se maschează valoarea, se păstrează numele.
_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "key", "apikey", "api_key", "api-key", "sig", "signature",
    "auth", "authorization", "password", "secret", "jwt", "access_token", "tkn",
})

# Headeri care nu se păstrează niciodată (credentiale).
_SENSITIVE_HEADER_KEYS = frozenset({"cookie", "set-cookie", "authorization"})


def _clean(value: str) -> str:
    """Taie caracterele de control / excesive; trim. Nu pierde valoarea, doar zgomotul."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", (value or "").strip())


def _frame_url(frame) -> str:
    """URL-ul frame-ului în care a pornit cererea ('' dacă nu e disponibil)."""
    try:
        return _clean(getattr(frame, "url", "") or "")
    except Exception:  # noqa: BLE001 - frame detașat
        return ""


def mask_url(url: str) -> str:
    """Maschează parametrii sensibili din query, păstrând restul URL-ului neschimbat.

    Folosit la LOGARE: URL-ul păstrat în candidat rămâne intact, ca pasul
    FFprobe să poată folosi tokenul real.
    """
    parsed = urlparse(url)
    if not parsed.query:
        return url

    changed = False
    segments: list[str] = []
    for pair in parsed.query.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        if key.lower() in _SENSITIVE_QUERY_KEYS and value:
            value = "***"
            changed = True
        segments.append(f"{key}={value}" if value else key)

    masked_query = "&".join(segments)
    if not changed or masked_query == parsed.query:
        return url
    return parsed._replace(query=masked_query).geturl()


def is_candidate_response(resource_type: str, content_type: str, path: str,
                          status: int = 200) -> bool:
    """Clasifică un răspuns ca candidat de stream (pe baza metadatelor, NU a statusului).

    - media (mpegurl/mp2t/dash/video-/audio-): mereu, indiferent de resource type;
    - HTML/XHR/FETCH: doar dacă path-ul are extensie de media/pagina;
    - manifest .m3u8/.mpd și segmente: deja prin media (mpegurl/mp2t/dash) sau path.

    `status` e doar un parametru de context: un 4xx/5xx nu e considerat candidat,
    iar un 200 NU e automat stream (condițiile de mai sus decid).
    """
    if status is not None and status >= 400:
        return False
    if not content_type and not resource_type:
        return False

    if LOG_CANDIDATE_MEDIA and _MEDIA_SIGNAL_RE.search(content_type):
        return True

    if not LOG_CANDIDATE_HTML:
        return False

    rt = (resource_type or "").lower()
    ct = content_type.lower()
    if rt in ("xhr", "fetch", "media", "document") or "html" in ct:
        return bool(_HTML_CANDIDATE_RE.search(path))

    return False


@dataclass
class CandidateCollector:
    """Păstrează candidații unei capturi (un tab), fără stare partajată între capturi.

    Nu impune un număr fix de candidați: păstrarea e în stadiu exploratoriu,
    pasul de alegere (FFprobe) se va face mai târmi și va ierarhiza.
    """

    _items: list[StreamCandidate] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)
    _by_url: dict[str, int] = field(default_factory=dict)

    @property
    def candidates(self) -> list[StreamCandidate]:
        return list(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __contains__(self, candidate: StreamCandidate) -> bool:
        # Considerat "același" după URL (dedupare).
        return candidate.url in self._seen

    def add(self, candidate: StreamCandidate) -> None:
        """Adaugă candidatul dacă e HTTP-succes și nu s-a mai văzut (după URL)."""
        if candidate is None or not candidate.url:
            return
        if candidate.status and candidate.status >= 400:
            return
        key = candidate.url
        if key in self._seen:
            return
        self._seen.add(key)
        self._by_url[key] = len(self._items)
        self._items.append(candidate)

    def enrich(self, candidate: StreamCandidate) -> None:
        """Completează un candidat deja păstrat (dedupare CDP↔Playwright).

        Dacă `candidate.url` există deja, completează câmpurile goale
        (`initiator_url`, `frame_url`, `referer`, `method`) cu valorile din
        `candidate`, fără a înlocui valorile deja cunoscute. Dacă URL-ul nu
        există încă, e pur și simplu adăugat (ca în `add`).
        """
        if candidate is None or not candidate.url:
            return
        if candidate.status and candidate.status >= 400:
            return
        idx = self._by_url.get(candidate.url)
        if idx is None:
            self.add(candidate)
            return
        current = self._items[idx]
        merged = StreamCandidate(
            url=current.url,
            referer=current.referer or candidate.referer,
            method=current.method or candidate.method,
            status=candidate.status or current.status,
            content_type=current.content_type or candidate.content_type,
            resource_type=current.resource_type or candidate.resource_type,
            frame_url=current.frame_url or candidate.frame_url,
            initiator_url=current.initiator_url or candidate.initiator_url,
        )
        self._items[idx] = merged

    def from_response(self, response, *, content_type: str, path: str,
                      resource_type: str, referer: str, method: str,
                      status: int, initiator_url: str = "") -> StreamCandidate | None:
        """Construiește un `StreamCandidate` dintr-un răspuns Playwright și îl păstrează.

        Returnează candidatul (ca să poată fi logat/mascat) sau `None` dacă nu e
        candidat. Toate câmpurile sunt curățate; referer-ul și headerii sensibili
        nu ajung aici ( doar URL, referer, metodă, status, content-type, resource type,
        frame/initiator).
        """
        referer = _clean(referer)
        frame_url = _frame_url(getattr(response, "frame", None))
        candidate = StreamCandidate(
            url=_clean(getattr(response, "url", "") or ""),
            referer=referer,
            method=_clean(method or ""),
            status=status or 0,
            content_type=_clean(content_type or ""),
            resource_type=(resource_type or "").lower(),
            frame_url=frame_url,
            initiator_url=_clean(initiator_url or ""),
        )
        if not candidate.url:
            return None
        if not is_candidate_response(resource_type, content_type, path, status):
            return None
        self.add(candidate)
        return candidate
