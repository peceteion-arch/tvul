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


@dataclass(frozen=True)
class SyncConfig:
    """Configurație pentru clientul de sincronizare."""
    api_url: str
    bearer_token: str
    http_allowed: bool = False  # Strict: false în producție, poate fi transformat prin test config


class CentralSyncClient:
    """Client local pentru transmiterea payload-ului către API-ul central."""
    
    # Endpoint-ul standard pentru sincronizare
    SYNC_ENDPOINT = "/api/scanner/sync"
    
    def __init__(self, config: SyncConfig):
        if not config.api_url:
            raise ValueError("api_url must be provided")
        if not config.bearer_token:
            raise ValueError("bearer_token must be provided")
        
        # Validăm doar HTTPS în modul normal (HttpAllowed = False)
        if not config.http_allowed:
            parsed = urlparse(config.api_url)
            if parsed.scheme != "https":
                raise ValueError(f"Only HTTPS is allowed in production mode. Got: {config.api_url}")
        
        self.config = config
        logger.debug("CentralSyncClient initialized with API URL: %s", self.config.api_url)
    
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
            ValueError: Când răspunsul nu este JSON valid
        """
        if not isinstance(payload_dict, dict):
            raise TypeError("payload_dict must be a dictionary")
        
        url = urljoin(self.config.api_url, self.SYNC_ENDPOINT)
        
        # Preparam datele prin JSON encoding dezamorsat la momentul trimiteri
        payload_str = json.dumps(payload_dict, ensure_ascii=False)
        
        logger.info("Sending sync payload for scan_id=%s", payload_dict.get("scan_id"))
        
        try:
            headers = {
                "Authorization": f"Bearer {self.config.bearer_token}",
                "Content-Type": "application/json",
                "User-Agent": get_user_agent(SCANNER_VERSION)
            }
            
            with httpx.Client(timeout=30.0) as client:
                response = client.post(
                    url,
                    headers=headers,
                    content=payload_str
                )
                
                # Verificăm statusul HTTP
                response.raise_for_status()
                
                # Decodăm răspunsul JSON
                response_data = response.json()
                
                logger.info("Sync payload received with status: %s", response.status_code)
                return response_data
            
        except httpx.TimeoutException as e:
            logger.error("Request timeout")
            raise TimeoutError(f"Request to {self.SYNC_ENDPOINT} timed out after 30 seconds") from e
            
        except httpx.ConnectError as e:
            logger.error("Connection error")
            raise ConnectionError(f"Failed to connect to {url}") from e
            
        except httpx.HTTPStatusError as e:
            logger.error("HTTP error: %s", e.response.status_code)
            raise HTTPError(
                status_code=e.response.status_code,
                message=f"Server returned status {e.response.status_code}",
                response_body=e.response.text
            ) from e
            
        except json.JSONDecodeError as e:
            logger.error("Invalid JSON response")
            raise ValueError(f"Invalid JSON response from server: {str(e)}") from e
            
        except httpx.HTTPError as e:
            logger.error("HTTP error")
            raise ConnectionError(f"HTTP request failed") from e


def get_user_agent(scanner_version: str) -> str:
    """Generăm User-Agent standard pentru test clienti."""
    return f"TVChannelTester/{scanner_version} +https://github.com/peceteion-arch/tvtester"


# Alias pentru erorile HTTP
class HTTPError(Exception):
    """Exceptie pentru erori HTTP (4xx/5xx)."""
    def __init__(self, status_code: int, message: str, response_body: str | None = None):
        self.status_code = status_code
        self.message = message
        self.response_body = response_body
        super().__init__(f"HTTP {status_code}: {message}")
