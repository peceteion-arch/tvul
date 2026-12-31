"""Persistența catalogului (channels.json) și a streamurilor (streams.json)."""

from __future__ import annotations

import copy
import itertools
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import CHANNELS_FILE, PACKAGE_DATA_DIR, STREAMS_FILE
from ..util import norm_name_variants, now_iso
from .entries import (
    EPG_MODES,
    EPG_NONE,
    ST_OK,
    ST_UNKNOWN,
    CatalogEntry,
    StreamRecord,
    ensure_source_channel_id,
    new_source_channel_id,
)
from .workflow import validate_workflow

FORMAT_VERSION = 1

log = logging.getLogger(__name__)


def read_json(path: Path) -> Any | None:
    """Citește un JSON; dacă e corupt îl păstrează ca .corrupt-<ts> și întoarce None."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None

    try:
        return json.loads(text)
    except ValueError:
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
        return None


def write_json_atomic(path: Path, payload: Any) -> None:
    """Scriere atomică: un crash în timpul salvării nu lasă fișier pe jumătate scris."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def make_key(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned or "canal"


class Catalog:
    """Șablonul de canale: ordine, nume, EPG, grup. Folosit doar din thread-ul UI."""

    def __init__(self, path: Path = CHANNELS_FILE, default_path: Path | None = None) -> None:
        self.path = path
        self.default_path = default_path or (PACKAGE_DATA_DIR / "channels.default.json")
        self.entries: list[CatalogEntry] = []

    # ---------- încărcare / salvare ----------

    def load(self) -> None:
        raw = read_json(self.path)
        seeded = False

        if raw is None:
            raw = read_json(self.default_path)
            seeded = True

        self.entries = []
        rows = raw.get("entries") if isinstance(raw, dict) else None
        seen: set[str] = set()
        seen_ids: set[str] = set()
        migrated = False

        for item in rows if isinstance(rows, list) else []:
            entry = CatalogEntry.from_dict(item)
            if entry is None:
                continue
            entry.key = self._dedupe(entry.key, seen)  # cheile existente rămân neschimbate
            seen.add(entry.key)
            migrated |= ensure_source_channel_id(entry, item, seen_ids)
            self.entries.append(entry)

        if seeded and self.entries:
            self.save()
        elif migrated and not seeded:
            # Se rescrie JSON-ul citit, nu `self.entries`: rândurile și câmpurile
            # necunoscute rămân în fișier.
            write_json_atomic(self.path, raw)

    def save(self) -> None:
        write_json_atomic(
            self.path,
            {"version": FORMAT_VERSION, "entries": [e.to_dict() for e in self.entries]},
        )

    # ---------- acces ----------

    def get(self, key: str) -> CatalogEntry | None:
        for entry in self.entries:
            if entry.key == key:
                return entry
        return None

    def find(self, url: str = "", *names: str) -> CatalogEntry | None:
        """Găsește intrarea după slug-ul URL-ului, apoi după nume normalizat."""
        slug = urlparse(url).path.rstrip("/").split("/")[-1].lower() if url else ""
        if slug:
            for entry in self.entries:
                if entry.slug == slug:
                    return entry

        wanted: set[str] = set()
        for name in names:
            if name:
                wanted |= norm_name_variants(name)
        if not wanted:
            return None

        for entry in self.entries:
            if entry.name_keys() & wanted:
                return entry
        return None

    # ---------- modificări ----------

    @staticmethod
    def _dedupe(key: str, used: set[str]) -> str:
        candidate, n = key, 2
        while candidate in used:
            candidate = f"{key}-{n}"
            n += 1
        return candidate

    def add(self, entry: CatalogEntry) -> CatalogEntry:
        """Adaugă la sfârșit; cheia se generează din nume dacă lipsește și e făcută unică."""
        base = make_key(entry.key or entry.label or entry.source_label)
        entry.key = self._dedupe(base, {e.key for e in self.entries})
        self.entries.append(entry)
        return entry

    def remove(self, key: str) -> bool:
        before = len(self.entries)
        self.entries = [e for e in self.entries if e.key != key]
        return len(self.entries) != before

    def move(self, key: str, delta: int) -> bool:
        """Mută intrarea cu `delta` poziții (negativ = mai sus). True dacă s-a mutat."""
        index = next((i for i, e in enumerate(self.entries) if e.key == key), -1)
        if index < 0:
            return False
        target = max(0, min(len(self.entries) - 1, index + delta))
        if target == index:
            return False
        self.entries.insert(target, self.entries.pop(index))
        return True

    def set_epg(self, key: str, tvg_id: str, mode: str) -> None:
        entry = self.get(key)
        if entry is None or mode not in EPG_MODES:
            return
        entry.epg_mode = mode
        entry.tvg_id = "" if mode == EPG_NONE else tvg_id


def _migrate_fallbacks(record: StreamRecord, raw: dict, used: set[str]) -> bool:
    """La încărcare: face ID-urile surselor unice și le trece în rândul JSON `raw`.

    True dacă `raw` s-a schimbat (format vechi sau ID nou), deci fișierul trebuie rescris.
    """
    for source in record.fallback_sources:
        if source.id.lower() in used:
            source.id = new_source_channel_id()
        used.add(source.id.lower())

    stored = raw.get("fallback_sources")
    stored_ids = [r.get("id") if isinstance(r, dict) else None
                  for r in (stored if isinstance(stored, list) else [])]
    if "fallback_urls" not in raw and stored_ids == [s.id for s in record.fallback_sources]:
        return False
    if "fallback_urls" not in raw and not record.fallback_sources:
        return False  # nimic de migrat; rândurile invalide rămân până la prima salvare
    raw.pop("fallback_urls", None)
    raw["fallback_sources"] = record.to_dict()["fallback_sources"]
    return True


class StreamStore:
    """Streamurile găsite, cu starea ultimei verificări (streams.json)."""

    def __init__(self, path: Path = STREAMS_FILE, seed_path: Path | None = None) -> None:
        self.path = path
        self.seed_path = seed_path or (PACKAGE_DATA_DIR / "streams.seed.json")
        self.records: dict[str, StreamRecord] = {}
        self._backup_pending = False  # fișier în format vechi, încă fără backup

    def _backup_original(self) -> None:
        """Copiază fișierul dinaintea migrării, fără să suprascrie alt backup.

        Copierea se face într-un fișier temporar; numele de backup apare doar după ce
        ea a reușit. OSError dacă nu reușește.
        """
        name = f"{self.path.name}.pre-fallback-{int(time.time())}"
        temp: Path | None = None
        try:
            handle, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
            os.close(handle)
            temp = Path(temp_name)
            shutil.copy2(self.path, temp)
            self._publish_backup(temp, name)
        except OSError as exc:
            raise OSError(
                f"backupul {name} nu a putut fi creat ({exc}); "
                f"{self.path.name} rămâne nemodificat"
            ) from exc
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)  # după publicare nu mai există
                except OSError:
                    pass
        self._backup_pending = False

    def _publish_backup(self, temp: Path, name: str) -> None:
        """Mută copia completă sub primul nume liber: `name`, `name-1`, `name-2`…"""
        for number in itertools.count():
            backup = self.path.with_name(f"{name}-{number}" if number else name)
            try:
                backup.touch(exist_ok=False)  # rezervă numele; nu atinge un fișier existent
            except FileExistsError:
                continue
            try:
                os.replace(temp, backup)
            except OSError:
                backup.unlink(missing_ok=True)  # rezervarea goală nu e un backup
                raise
            return

    def load(self) -> None:
        raw = read_json(self.path)
        seeded = False

        if raw is None:
            raw = read_json(self.seed_path)
            seeded = True

        self.records = {}
        rows = raw.get("streams") if isinstance(raw, dict) else None

        used_ids: set[str] = set()
        migrated = False
        self._backup_pending = False

        if isinstance(rows, dict):
            for key, item in rows.items():
                record = StreamRecord.from_dict(item)
                if record is not None and isinstance(key, str):
                    self.records[key] = record
                    migrated |= _migrate_fallbacks(record, item, used_ids)

        if seeded and self.records:
            self.save()
        elif migrated and not seeded:
            # ID-urile noi trebuie scrise imediat, altfel s-ar schimba la următoarea pornire.
            # Originalul se păstrează; se rescrie JSON-ul citit, nu `self.records`.
            self._backup_pending = True
            try:
                self._backup_original()
            except OSError as exc:
                log.warning("Migrarea surselor fallback a fost amânată: %s. "
                            "Sursele sunt încărcate doar în memorie.", exc)
                return
            write_json_atomic(self.path, raw)

    def save(self) -> None:
        if self._backup_pending:
            self._backup_original()  # fără backup nu se suprascrie originalul
        write_json_atomic(
            self.path,
            {
                "version": FORMAT_VERSION,
                "streams": {k: r.to_dict() for k, r in self.records.items()},
            },
        )

    def get(self, key: str) -> StreamRecord | None:
        return self.records.get(key)

    def url_for(self, key: str) -> str:
        record = self.records.get(key)
        return record.url if record else ""

    def set_found(self, key: str, url: str, referer: str = "") -> bool:
        """Înregistrează un stream detectat. Un URL nou resetează starea verificării."""
        url = url.strip()
        if not url:
            return False

        current = self.records.get(key)
        if current is not None and current.url == url:
            if referer and referer != current.referer:
                current.referer = referer
                return True
            return False

        fresh = StreamRecord(url=url, referer=referer, status=ST_UNKNOWN, found_at=now_iso())
        if current is not None:
            # Un URL nou resetează verificarea, dar NU planificarea: altfel contorul de
            # încercări s-ar goli la fiecare captură și reîncercările n-ar mai avea limită.
            fresh.next_check = current.next_check
            fresh.refresh_due = current.refresh_due
            fresh.attempts = current.attempts
            fresh.giveups = current.giveups
            fresh.fallback_sources = copy.deepcopy(current.fallback_sources)
            fresh.errors = current.errors
        self.records[key] = fresh
        return True

    def adopt_fallback(self, key: str, found: dict) -> None:
        """Salvează în memorie streamul găsit de fallback; motorul l-a validat deja cu FFmpeg."""
        self.set_found(key, found["url"], found.get("referer", ""))
        self.apply_check(key, ST_OK, "decodat cu FFmpeg")

    def apply_check(self, key: str, status: str, detail: str = "") -> None:
        record = self.records.get(key)
        if record is None:
            return
        stamp = now_iso()
        record.status = status
        record.detail = detail
        record.last_check = stamp
        if status == ST_OK:
            record.last_ok = stamp

    def set_workflow(self, key: str, source_id: str, workflow: dict) -> bool:
        """Atașează un workflow complet sursei cu ID-ul dat. Celelalte rămân neatinse."""
        record = self.records.get(key)
        if record is None or validate_workflow(workflow):
            return False
        for source in record.fallback_sources:
            if source.id == source_id:
                source.workflow = copy.deepcopy(workflow)
                source.workflow_version = (source.workflow_version or 0) + 1
                source.workflow_url = source.url
                return True
        return False

    def drop(self, key: str) -> None:
        self.records.pop(key, None)

    def duplicates(self) -> list[list[str]]:
        """Grupuri de canale cu același stream (aceeași cale URL, indiferent de host)."""
        groups: dict[str, list[str]] = {}
        for key, record in self.records.items():
            path = urlparse(record.url).path
            if len(path) > 8:
                groups.setdefault(path, []).append(key)
        return [keys for keys in groups.values() if len(keys) > 1]
