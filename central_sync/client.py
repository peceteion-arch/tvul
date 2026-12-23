"""
Client pentru sincronizarea scannerului cu API-ul central.

Această clasă trimite payload-urile generate de PayloadBuilder către endpoint-ul 
/api/scanner/sync unde va fi implementat backend-ul PHP.

Șinețuințe de configurare:
- În producție doar HTTPS este permis (în producție HTTP este rejectat).
- Tokenul de autentificare se trimite prin headerul Authorization: Bearer ... nu în URL.
- Nu apare în loguri sau traceback-urile interne.
- Certificatul TLS se verifică strict.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from tvtester import __version__ as SCANNER_VERSION


logger = logging.getLogger(__name__)

# Hostname-uri locale pe care e permis HTTP (fără TLS) pentru testare locală.
# Orice alt host rămâne obligatoriu HTTPS (cerința de securitate a proiectului).
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_local_host(hostname: str | None) -> bool:
    """True doar pentru hostname-uri locale cunoscute; folosit la validarea schemei."""
    if not hostname:
        return False
    return hostname.lower() in _LOCAL_HOSTS


@dataclass(frozen=True)
class SyncConfig:
    """Configurație pentru clientul de sincronizare."""
    api_url: str
    bearer_token: str


class CentralSyncClient:
    """Client local pentru transmiterea payload-ului către API-ul central."""

    # Endpoint-ul standard pentru sincronizare
    SYNC_ENDPOINT = "/api/scanner/sync"
    # Endpoint pentru coada de «wanted» (canale cerute cu stream expirat/lipsă).
    WANTED_ENDPOINT = "/api/scanner/wanted"

    def __init__(self, config: SyncConfig):
        if not isinstance(config.api_url, str) or not config.api_url.strip():
            raise ValueError("api_url must be a non-empty string")
        if not isinstance(config.bearer_token, str) or not config.bearer_token.strip():
            raise ValueError("bearer_token must be a non-empty string")

        parsed = urlparse(config.api_url)
        # Doar HTTPS, EXCEPTAND pentru localhost/127.0.0.1/::1 (test local, fără TLS).
        if parsed.scheme not in ("http", "https"):
            raise ValueError("Only HTTP/HTTPS schemes are allowed.")
        if parsed.scheme == "http" and not _is_local_host(parsed.hostname):
            raise ValueError(
                "HTTP is only allowed for localhost/127.0.0.1/::1; "
                "all other hosts must use HTTPS."
            )
        if not parsed.hostname:
            raise ValueError("API URL must have a hostname.")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("API URL cannot contain credentials, query parameters or fragments.")

        self.config = config
        logger.debug("CentralSyncClient initialized for %s", parsed.hostname)
    
    def send_sync_payload(self, payload_dict: dict[str, Any]) -> dict[str, Any]:
        """
        Transmite un payload către endpoint-ul de sincronizare.
        
        Args:
            payload_dict: Dicționarul Python generat de PayloadBuilder.build_dict()
            
        Returns:
            Dict cu răspunsul JSON din server, decodificat
        
        Raises:
            TimeoutError: Când cererea expiră
            ConnectionError: Când conexiunea eșuează
            HTTPError: Când serverul returnează un cod gresit (4xx sau 5xx)
            ValueError: Când răspunsul nu este JSON valid sau nu este un obiect
        """
        if not isinstance(payload_dict, dict):
            raise TypeError("payload_dict must be a dictionary")
        
        url = urljoin(self.config.api_url, self.SYNC_ENDPOINT)
        
        # Preparam datele prin JSON encoding
        payload_str = json.dumps(payload_dict, ensure_ascii=False)
        
        logger.info("Sending sync payload for scan_id=%s", payload_dict.get("scan_id"))
        
        try:
            headers = {
                "Authorization": f"Bearer {self.config.bearer_token}",
                "Content-Type": "application/json",
                "User-Agent": get_user_agent(SCANNER_VERSION)
            }
            
            with httpx.Client(timeout=30.0, verify=True) as client:
                response = client.post(
                    url,
                    headers=headers,
                    content=payload_str
                )
                
                # Verificăm statusul HTTP
                response.raise_for_status()
                
                # Decodăm răspunsul JSON
                try:
                    response_data = response.json()
                except json.JSONDecodeError as e:
                    raise ValueError("Server response is not valid JSON") from e

                if not isinstance(response_data, dict):
                    raise ValueError(f"Server response is not a JSON object (got {type(response_data).__name__})")
                
                logger.info("Sync payload successfully received by server")
                return response_data
            
        except httpx.TimeoutException as e:
            logger.error("Request timeout during sync")
            raise TimeoutError("The request to the central API timed out.") from e
            
        except httpx.ConnectError as e:
            logger.error("Connection error during sync")
            raise ConnectionError("Failed to connect to the central API.") from e
            
        except httpx.HTTPStatusError as e:
            logger.error("HTTP error: %s", e.response.status_code)
            # Nu includem corpul răspunsului în mesajul excepției pentru siguranță
            raise HTTPError(
                status_code=e.response.status_code,
                message=f"Server returned HTTP {e.response.status_code}"
            ) from e
            
        except httpx.HTTPError as e:
            logger.error("Unexpected HTTP error during sync")
            raise ConnectionError("An unexpected HTTP error occurred.") from e


def get_user_agent(scanner_version: str) -> str:
    """Generăm User-Agent standard pentru test clienti."""
    return f"TVChannelTester/{scanner_version} +https://github.com/peceteion-arch/tvul"


# Alias pentru erorile HTTP
class HTTPError(Exception):
    """Exceptie pentru erori HTTP (4xx/5xx)."""
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(f"HTTP {status_code}: {message}")
