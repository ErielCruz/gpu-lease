from __future__ import annotations

import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gpu_lease.models import LaunchCandidate
from gpu_lease.store import CapacityExceeded, StateConflict, Store


def candidate() -> LaunchCandidate:
    return LaunchCandidate(
        provider_kind="hyperstack",
        account_ref="default",
        gpu_model="RTX A4000",
        hourly_rate=0.15,
        currency="USD",
        storage_size_gb=100,
        image="image",
    )


class StoreTests(unittest.TestCase):
    def test_cap_and_idempotent_intent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3", max_sessions=1)
            store.initialize()
            intent = str(uuid.uuid4())
            first = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=intent,
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            replay = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=intent,
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            self.assertFalse(replay.created)
            self.assertEqual(first.session_id, replay.session_id)
            with self.assertRaises(CapacityExceeded):
                store.reserve_launch(
                    workload="demo-desktop",
                    purpose="second",
                    intent_id=str(uuid.uuid4()),
                    candidates=[candidate()],
                    ttl_seconds=3600,
                    volume_gb=100,
                )

    def test_one_active_shutdown_per_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
            )
            first = store.request_shutdown(
                intent.session_id, reason="owner", force=False, forced_by=None
            )
            second = store.request_shutdown(
                intent.session_id, reason="owner", force=False, forced_by=None
            )
            self.assertEqual(first, second)
            forced = store.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            self.assertEqual(forced, first)
            self.assertTrue(bool(store.get_shutdown(first)["force"]))

    def test_ttl_requests_shutdown_but_does_not_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", clock=now)
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="ttl",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
                state="running",
            )
            clock[0] = clock[0] + timedelta(seconds=61)
            created = store.expire_ttl()
            self.assertEqual(len(created), 1)
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["state"], "pending")
            self.assertEqual(shutdown["reason"], "ttl")
            self.assertFalse(bool(shutdown["force"]))

    def test_abandon_rejects_claimed_launch_and_bind_rejects_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            claim = store.claim_command("worker")
            self.assertIsNotNone(claim)
            with self.assertRaises(StateConflict):
                store.abandon_session(intent.session_id)
            store.finish_command(
                claim.command_id, claim.claim_token, outcome="failed", error="test"
            )
            store.abandon_session(intent.session_id)
            with self.assertRaises(StateConflict):
                store.bind_session(
                    intent.session_id,
                    remote_id="vm-late",
                    hourly_rate=0.15,
                    currency="USD",
                    storage_size_gb=100,
                )

    def test_mark_safe_only_while_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            self.assertFalse(store.mark_safe_to_delete(intent.session_id, "too early"))
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
                state="running",
            )
            self.assertTrue(store.mark_safe_to_delete(intent.session_id, "synced"))


if __name__ == "__main__":
    unittest.main()
