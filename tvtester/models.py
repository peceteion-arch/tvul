"""Tipuri de date partajate între engine, surse și interfață."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .config import TVTUN_BASE_URL


class Kind:
    """Tipuri de evenimente trimise de engine (și de task-urile de fundal) către UI."""

    STATUS = "STATUS"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    PLAYER = "PLAYER"
    VERDICT = "VERDICT"
    CONSOLE = "CONSOLE"
    NETWORK = "NETWORK"
    FRAME = "FRAME"
    STREAM = "STREAM"
    CANDIDATES = "CANDIDATES"  # Pas 2: URL-uri alternative descoperite (fără a alege)
    CANDIDATE_CAPTURE_STARTED = "CANDIDATE_CAPTURE_STARTED"  # rezultatele vechi expiră
    CANDIDATE_RESULT = "CANDIDATE_RESULT"  # rezultatul verificării unui candidat
    FALLBACK = "FALLBACK"  # starea unei surse fallback
    RECORDER = "RECORDER"  # starea înregistrării unui workflow
    READY = "READY"
    STOPPED = "STOPPED"
    CHANNELS = "CHANNELS"
    TVTUN_RESULT = "TVTUN_RESULT"
    TVTUN_VOD_URL = "TVTUN_VOD_URL"
    # Task-uri de fundal (nu țin de Chrome):
    RECHECK_PROGRESS = "RECHECK_PROGRESS"
    RECHECK_DONE = "RECHECK_DONE"
    EPG_LOADED = "EPG_LOADED"


@dataclass(frozen=True)
class Event:
    kind: str
    message: str = ""
    data: Any = None


@dataclass(frozen=True)
class Channel:
    """Un canal așa cum îl vede tabul Embed (rând în listă, argument pentru engine)."""

    name: str
    url: str
    tvg_id: str = ""
    tvg_name: str = ""
    display_label: str = ""
    referer: str = ""
    stream_url: str = ""
    key: str = ""  # cheia intrării din catalog (gol = canal necatalogat)


@dataclass
class TvTunVodItem:
    channel_name: str
    prog_id: str
    time_str: str
    title: str
    stream_url: str = ""
    referer: str = TVTUN_BASE_URL  # Will be "" by default


@dataclass
class TvTunChannelResult:
    page_url: str
    channel_name: str
    mode: str  # "VOD" sau "LIVE"
    now_title: str = ""
    now_time: str = ""
    live_url: str = ""
    live_referer: str = TVTUN_BASE_URL
    vod_items: list[TvTunVodItem] = field(default_factory=list)


class StreamCandidate(NamedTuple):
    """Un URL alternativ de stream păstrat pentru o sursă (descoperit prin trafic).

    Câmpurile `frame_url` și `initiator_url` sunt goale dacă informația nu e disponibilă
    (Playwright nu o raportează). Nicio valoare nu conține credențiale.
    """

    url: str
    referer: str
    method: str
    status: int
    content_type: str
    resource_type: str
    frame_url: str = ""
    initiator_url: str = ""


class BrowserNotRunning(RuntimeError):
    """Se aruncă atunci când se cere o acțiune dar Chrome nu este pornit."""
