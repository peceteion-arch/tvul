"""Garda de snapshot gol: un payload cu 0 canale nu se trimite dacă store-ul local
are intrări sau dacă sursa a trimis anterior > 0 canale.

Scenariile:
1. Store gol + payload gol → se trimite (snapshot legitim: sursa nu are canale).
2. Store plin + payload gol → NU se trimite, log WARNING.
3. Store plin + payload plin → se trimite normal, se înregistrează numărul de canale.
4. A doua execuție: store plin + payload gol, dar anterior s-a trimis > 0 → NU se trimite.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("TVTESTER_HOME", tempfile.mkdtemp(prefix="tvtester-test-"))

from central_sync.integration.service import CentralSyncService  # noqa: E402
from central_sync.tests.test_integration import FakeApp, CANALE, TVTUN, WAIT, join_workers  # noqa: E402


class _GuardTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = FakeApp(Path(self.tmp.name))
        self._sends: list[dict] = []

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)

        # Instrumentăm clientul pentru a număra trimiterea efectivă
        self.service._client.send_sync_payload = self._instrumented_send

        self.addCleanup(self._join)

    def _instrumented_send(self, payload: dict) -> dict:
        self._sends.append(payload)
        return {}

    def _join(self) -> None:
        self.service.mark_closing()
        join_workers(self.service)

    def sync_and_drain(self, source: str = CANALE):
        self.service.sync_source(source)
        join_workers(self.service)
        return self.service.drain_logs()

    def warning_logs(self, logs: list[tuple[str, str]]) -> list[str]:
        return [msg for lvl, msg in logs if lvl == "WARNING"]


class TestEmptySnapshotGuard(_GuardTestBase):

    def test_store_empty_and_payload_empty_sends(self):
        """Nicio intrare în store → snapshot gol legitim, se trimite."""
        # FakeApp pornește fără canale; nu adăugăm niciunul
        logs = self.sync_and_drain(CANALE)
        self.assertEqual(len(self._sends), 1, "snapshot gol cu store gol trebuie trimis")
        self.assertEqual(self.warning_logs(logs), [], "fără avertisment la snapshot legitim")

    def test_store_full_and_payload_empty_does_not_send(self):
        """Store are intrări, dar adaptorul produce 0 canale → nu se trimite."""
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
        # Forțăm adaptorul să producă un payload gol
        adapter = self.service._registry.get(CANALE)
        original_collect = adapter.collect_channels
        adapter.collect_channels = lambda: []

        logs = self.sync_and_drain(CANALE)

        self.assertEqual(len(self._sends), 0, "snapshot gol cu store plin NU se trimite")
        self.assertTrue(
            any("anulată" in msg for msg in self.warning_logs(logs)),
            f"avertismentul de snapshot gol lipsă din loguri: {logs}",
        )

    def test_store_full_and_payload_full_sends(self):
        """Store plin + payload plin → se trimite normal, se înregistrează numărul."""
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")
        self.app.add_canale_channel("ch2", "https://cdn.example/ch2.m3u8")

        logs = self.sync_and_drain(CANALE)

        self.assertEqual(len(self._sends), 1, "payload plin se trimite")
        self.assertEqual(len(self._sends[0]["channels"]), 2)
        self.assertEqual(self.warning_logs(logs), [], "fără avertisment la payload plin")

    def test_previous_send_blocks_empty_snapshot(self):
        """După ce s-a trimis > 0, un payload gol nu se trimite (marcă totul missing)."""
        self.app.add_canale_channel("ch1", "https://cdn.example/ch1.m3u8")

        # Prima execuție: trimite 1 canal
        self.sync_and_drain(CANALE)
        self.assertEqual(len(self._sends), 1)

        # A doua execuție: forțăm payload gol. Resetăm rate-limiting-ul ca triggerul
        # să nu fie blocat de intervalul minim de 60s (Pas 5).
        adapter = self.service._registry.get(CANALE)
        adapter.collect_channels = lambda: []
        self.service._last_sync_completed_at.clear()
        logs = self.sync_and_drain(CANALE)

        self.assertEqual(len(self._sends), 1, "al doilea payload gol nu se trimite")
        self.assertTrue(
            any("anulată" in msg for msg in self.warning_logs(logs)),
            f"avertismentul de snapshot gol (anterior >0) lipsă: {logs}",
        )

    def test_tvtun_store_full_payload_empty_does_not_send(self):
        """Pentru sursa TvTun: store plin + payload gol → nu se trimite."""
        self.app.add_tvtun_live("tv1", "https://cdn.example/tv1.m3u8")
        adapter = self.service._registry.get(TVTUN)
        adapter.collect_channels = lambda: []

        logs = self.sync_and_drain(TVTUN)
        self.assertEqual(len(self._sends), 0, "TvTun snapshot gol cu store plin NU se trimite")
        self.assertTrue(any("tvtun" in msg for msg in self.warning_logs(logs)))


if __name__ == "__main__":
    unittest.main()
