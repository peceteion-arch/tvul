"""Verifică ordinea efectivelor operații în CentralSyncService:

    1. adapter.build_payload()
    2. client.send_sync_payload(payload)
    3. înregistrarea mesajului în coada de log (INFO de succes sau ERROR la eșec)

Se instrumentează metodele REALE existente (build_payload prin înfășurarea adaptorului,
send prin suprascrierea clientului) într-o listă protejată de lock, iar `threading.Event`
controlează momentul exact al terminării trimiterii. Nicio buclă de polling cu `sleep()`.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from central_sync.integration.service import CentralSyncService
from central_sync.tests.test_integration import FakeApp, CANALE, WAIT, join_workers


class OrderTracker:
    """Listă de operații protejată de un lock + un Condition pentru așteptare deterministă."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.ops: list[str] = []

    def record(self, op: str) -> None:
        with self.cv:
            self.ops.append(op)
            self.cv.notify_all()

    def wait_ops(self, expected: int, timeout: float = WAIT) -> None:
        with self.cv:
            assert self.cv.wait_for(lambda: len(self.ops) >= expected, timeout), \
                f"nu s-au înregistrat {expected} operații (avem {len(self.ops)})"

    def snapshot(self) -> list[str]:
        with self.lock:
            return list(self.ops)


class TestServiceOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.app = FakeApp(self.folder)
        self.app.add_canale_channel("ch1", "https://cdn.example/old.m3u8")

        env = {CentralSyncService.ENV_API_URL: "https://api.example",
               CentralSyncService.ENV_BEARER_TOKEN: "token"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.service = CentralSyncService(self.app)
        self.addCleanup(self.service.mark_closing)

    def _gate_send(self, fail: bool) -> tuple[OrderTracker, threading.Event, threading.Event]:
        """Blochează trimiterea între «porneală» și «terminare», înregistrând ordinea."""
        tracker = OrderTracker()

        # Instrumentăm build_payload (operația #1)
        for adapter in self.service._registry.list_adapters():
            real_build = adapter.build_payload
            def build(started_at, finished_at, scan_id=None, _real=real_build, _key=adapter.source_key):
                payload = _real(started_at, finished_at, scan_id)
                tracker.record(f"build:{_key}")
                return payload
            adapter.build_payload = build

        send_started = threading.Event()
        send_released = threading.Event()

        # Instrumentăm send_sync_payload (operația #2)
        def gated_send(payload):
            tracker.record("send_start")
            send_started.set()
            assert send_released.wait(WAIT), "trimiterea nu a fost eliberată de test"
            if fail:
                raise RuntimeError("API down")
            tracker.record("send_done")
            return {}

        self.service._client.send_sync_payload = gated_send
        return tracker, send_started, send_released

    def test_order_build_send_log_success(self):
        """build -> send -> log INFO, în această ordine exactă."""
        tracker, send_started, send_released = self._gate_send(fail=False)

        self.service.sync_source(CANALE)

        # Ne oprim chiar în timpul trimiterii
        assert send_started.wait(WAIT), "send_sync_payload nu a fost apelat"
        snapshot_mid = tracker.snapshot()

        # build a precedat startul trimiterii
        self.assertIn(f"build:{CANALE}", snapshot_mid)
        self.assertLess(
            snapshot_mid.index(f"build:{CANALE}"),
            snapshot_mid.index("send_start"),
            "build_payload trebuie să precede trimiterea",
        )

        # Logul de succes nu a apărut încă (trimiterea nu s-a terminat)
        self.assertFalse(
            any(lvl == "INFO" and "finalizată" in msg for lvl, msg in self.service.drain_logs()),
            "log de succes înregistrat înainte de terminarea trimiterii",
        )

        # Eliberăm trimiterea și așteptăm finalizarea completă
        send_released.set()
        join_workers(self.service)

        logs = self.service.drain_logs()
        self.assertTrue(
            any(lvl == "INFO" and "finalizată" in msg for lvl, msg in logs),
            "log-ul INFO de succes nu a fost înregistrat după trimitere",
        )

        # Ordinea finală: build < send_start < send_done
        final = tracker.snapshot()
        self.assertEqual(final, [f"build:{CANALE}", "send_start", "send_done"])

    def test_order_build_send_log_failure(self):
        """La eșecul trimiterii: log ERROR, fără log INFO de succes."""
        tracker, send_started, send_released = self._gate_send(fail=True)

        self.service.sync_source(CANALE)
        assert send_started.wait(WAIT), "send_sync_payload nu a fost apelat"
        send_released.set()
        join_workers(self.service)

        logs = self.service.drain_logs()
        self.assertTrue(
            any(lvl == "ERROR" for lvl, _ in logs),
            "ERROR nu a fost înregistrat la eșecul trimiterii",
        )
        self.assertFalse(
            any(lvl == "INFO" and "finalizată" in msg for lvl, _ in logs),
            "log INFO de succes apărut în ciuda eșecului",
        )

        # trimiterii nu i s-a completat partea de succes
        self.assertNotIn("send_done", tracker.snapshot())


if __name__ == "__main__":
    unittest.main()
