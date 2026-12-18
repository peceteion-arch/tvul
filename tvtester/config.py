"""Constante și setări statice ale aplicației.

Valorile care se schimbă des (EPG, opțiuni de export) sunt în `settings.py`
și se salvează în settings.json; aici rămân constantele tehnice ale engine-ului.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# Rădăcina datelor utilizatorului. Poate fi mutată cu variabila TVTESTER_HOME.
# (Fără variabilă: același director ca înainte, %LOCALAPPDATA%\TVChannelTester.)
APP_HOME = Path(
    os.environ.get("TVTESTER_HOME")
    or (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "TVChannelTester")
)
DATA_DIR = APP_HOME / "data"
CHANNELS_FILE = DATA_DIR / "channels.json"   # șablonul (ordine, EPG, grupuri)
STREAMS_FILE = DATA_DIR / "streams.json"     # streamuri găsite + starea verificării
EPG_CACHE_FILE = DATA_DIR / "epg.xml"        # ultima copie descărcată a EPG-ului
SETTINGS_FILE = APP_HOME / "settings.json"

# Datele livrate odată cu pachetul (seed la prima pornire).
PACKAGE_DATA_DIR = Path(__file__).resolve().parent / "data"

DEFAULT_EPG_URL = "https://www.open-epg.com/files/romania.xml"
LEGACY_EPG_URLS = ("https://e-redus.app/soccer/romania.xml",)  # vechiul implicit, salvat în settings.json

APP_TITLE = "TV Channel Tester"
MAIN_URL = "https://canale-tv.net/"
TVTUN_BASE_URL = "https://tvtun.com/"
DEFAULT_TVTUN_URL = "https://tvtun.com/canal/?url=filme-box-office"

# Căutăm Chrome în aceste locații (primul care există câștigă).
# Poți forța o cale prin variabila de mediu CHROME_EXE.
CHROME_CANDIDATES = (
    os.environ.get("CHROME_EXE", ""),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
)

# Profil dedicat (obligatoriu non-default pentru Chrome 136+).
PROFILE_DIR = APP_HOME / "ChromeProfile"

# Pagina din Chrome Web Store pentru AdBlock (butonul "Instalează AdBlock").
ADBLOCK_STORE_URL = (
    "https://chromewebstore.google.com/detail/"
    "adblock-best-ad-blocker/gighmmpiobklfepjocnamgkkbiglidom"
)

# Timeouts (ms) și pauze.
PAGE_TIMEOUT_MS = 45_000
EMBED_WAIT_MS = 15_000
PLAYER_WAIT_MS = 4_000
PLAY_SETTLE_MS = 3_000
PROGRESS_SAMPLE_S = 1.5

# Permitem numai embed-uri HTTP/HTTPS.
ALLOWED_SCHEMES = frozenset({"http", "https"})

EMBED_SELECTOR = "input.embed-field"
IFRAME_ID = "streamTesterFrame"

# Închide automat tab-urile deschise de pagini (popup-uri publicitare).
BLOCK_POPUPS = True

# Scripturi "anti-DevTools" (ex. disable-devtool) pe care site-ul le folosește ca să
# golească pagina (about:blank) când detectează Chrome controlat prin Playwright.
# Cererile al căror URL se potrivește sunt blocate, ca de orice content blocker.
BLOCKED_URL_PATTERN = re.compile(
    r"disable-?devtool|devtools?-?detect|/channel/disy\.js", re.IGNORECASE
)

# Dacă pagina e golită, aplicația descarcă scripturile cerute și blochează
# automat pe cele care conțin una din aceste semnături (cu litere mici).
ANTI_DEVTOOLS_MARKERS = (
    "permission to use devtool",
    "disable-devtool",
    "disabledevtool",
    "devtools-detector",
    "devtoolsdetector",
)

# Comportamentul scriptului original, care funcționa:
#   * extensii dezactivate (Playwright pornește Chrome cu --disable-extensions,
#     deci AdBlock NU rula în versiunea inițială);
#   * viewport fix 1366x850.
# Pune USE_EXTENSIONS = True doar dacă vrei AdBlock activ (butonul din UI).
USE_EXTENSIONS = False
VIEWPORT: dict[str, int] | None = {"width": 1366, "height": 850}  # None = fereastră liberă

# Erori de rețea fără valoare diagnostică (navigări întrerupte, reclame blocate).
IGNORED_NETWORK_FAILURES = ("net::ERR_ABORTED", "net::ERR_BLOCKED_BY_CLIENT")

# Detectarea stream-ului din traficul de rețea (independent de elementul <video>).
MANIFEST_RE = re.compile(r"\.(m3u8|mpd)$", re.IGNORECASE)
SEGMENT_RE = re.compile(r"\.(ts|m4s|aac|cmfv|cmfa|mp4)$", re.IGNORECASE)
MEDIA_FLOW_WINDOW_S = 15.0  # o cerere media (manifest/segment) în ultimele N secunde = stream activ
LOG_STREAM_CONTENT_TYPES = True
STREAM_CONTENT_TYPE_RE = re.compile(
    r"mpegurl|dash\+xml|mp2t|video/|audio/|octet-stream", re.IGNORECASE
)
DECOY_MARKERS = ("tiktokcdn", "tiktok-obj-tx")
LOG_XHR_FETCH = True
LOG_WASM_AND_MEDIA_FETCH = True

# Pas 1 (descoperire): observarea candidaților alternativi de stream.
# - LOG_CANDIDATE_MEDIA: păstrează răspunsurile media (mpegurl/mp2t/dash/video-/audio-),
#   indiferent de resource type (acestea includ și manifestele/segmentele deja cunoscute).
# - LOG_CANDIDATE_HTML: păstrează răspunsurile XHR/FETCH/document de tip HTML care au
#   extensie de pagina/stream (ex. .htm/.m3u8) — caz DIGI SPORT 1.
# Ambele sunt doar OBSERVAȚIE: nu aleg streamul, nu suprascriu catalogul, nu descarc corpuri.
LOG_CANDIDATE_MEDIA = True
LOG_CANDIDATE_HTML = True

# Pas 2: observare CDP pe pagina Chrome existentă (fără al doilea browser).
# - USE_CDP_OBSERVER: deschide o sesiune CDP (Network.enable) pentru a extrage
#   initiator URL și metadate pe care Playwright le pierde. Dacă CDP nu e
#   disponibil (Firefox, context non-Chromium, browser vechi), `False` la
#   nivel de flag iese elegant, Playwright singur acoperă.
USE_CDP_OBSERVER = True

# Verificarea în fundal a candidaților cu FFprobe/FFmpeg.
VERIFY_CANDIDATES = True
PROBE_WORKERS = 2   # verificări simultane, pentru toate capturile la un loc
# O verificare poate dura 35 s (15 FFprobe + 20 FFmpeg). 5 pe captură = cel mult ~90 s
# cu 2 workeri; 20 în total (în lucru + în așteptare) = o coadă de cel mult ~6 minute.
MAX_PROBES_PER_CAPTURE = 5
MAX_PENDING_PROBES = 20
# Cât așteaptă o captură cu tab propriu un playlist VALID. Sub marja de 30 s pe care
# o lasă interfața peste timeout-ul capturii.
REFRESH_VERIFY_WAIT_S = 25.0
# Captura de pe pagina Embed: cât rămâne activă și după cât timp fără manifest
# se verifică și ceilalți candidați.
EMBED_CAPTURE_MAX_S = 600
EMBED_FALLBACK_S = 12
XHR_FETCH_SKIP_RE = re.compile(
    r"google|gstatic|doubleclick|googletagmanager|analytics|adsystem|prebid|rubicon|pubmatic|criteo|openx|tiktokcdn",
    re.IGNORECASE,
)

# La deschiderea unui canal apasă automat Play (click în centrul playerului,
# dacă streamul nu pornește singur; reclamele/popup-urile sunt închise).
AUTO_PLAY_ON_OPEN = True
CENTER_CLICK_ATTEMPTS = 3
CENTER_CLICK_WAIT_MS = 2500

# Același mesaj nu este afișat de mai multe ori de atâtea ori.
MAX_REPEATS = 3

PLAY_SELECTORS = (
    "#tvt-play",
    "button[aria-label*='play' i]",
    "button[title*='play' i]",
    ".vjs-big-play-button",
    ".jw-icon-playback",
    ".plyr__control--overlaid",
)

# UI
POLL_MS = 100
MAX_LOG_LINES = 3000
SHUTDOWN_WAIT_S = 8.0
