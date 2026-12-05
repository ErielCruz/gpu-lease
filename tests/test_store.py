from __future__ import annotations

import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gpu_lease.models import LaunchCandidate
from gpu_lease.store import (
    CapacityExceeded,
    IntentConflict,
    StateConflict,
    Store,
    USED_INTENT_MESSAGE,
)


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

    def test_ttl_window_starts_when_the_session_is_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", clock=now)
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="ready clock",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            clock[0] = clock[0] + timedelta(seconds=30)
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
            )
            clock[0] = clock[0] + timedelta(seconds=15)
            self.assertTrue(
                store.set_session_running(
                    intent.session_id, connection_info={"kind": "fake"}
                )
            )
            # Queue and provisioning time must not consume the window: the
            # clock started at ready (00:00:45), so the deadline is 00:01:45.
            clock[0] = datetime(2026, 12, 4, 0, 1, 44, tzinfo=timezone.utc)
            self.assertEqual(store.expire_ttl(), [])
            clock[0] = datetime(2026, 12, 4, 0, 1, 46, tzinfo=timezone.utc)
            self.assertEqual(len(store.expire_ttl()), 1)

    def test_ttl_safety_net_uses_bind_time_when_never_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", clock=now)
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="never ready",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            clock[0] = clock[0] + timedelta(seconds=20)
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
            )
            # The session never becomes ready: the clock runs from the bind
            # (billing start) so the VM cannot run forever. Deadline 00:01:20.
            clock[0] = datetime(2026, 12, 4, 0, 1, 19, tzinfo=timezone.utc)
            self.assertEqual(store.expire_ttl(), [])
            clock[0] = datetime(2026, 12, 4, 0, 1, 21, tzinfo=timezone.utc)
            self.assertEqual(len(store.expire_ttl()), 1)

    def test_renew_lease_slides_the_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", clock=now)
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="renewable",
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
            clock[0] = clock[0] + timedelta(seconds=40)
            expires_at = store.renew_lease(intent.session_id)
            self.assertEqual(expires_at, "2026-12-04T00:01:40+00:00")
            clock[0] = datetime(2026, 12, 4, 0, 1, 30, tzinfo=timezone.utc)
            self.assertEqual(store.expire_ttl(), [])
            clock[0] = datetime(2026, 12, 4, 0, 1, 41, tzinfo=timezone.utc)
            self.assertEqual(len(store.expire_ttl()), 1)

    def test_renew_refuses_sessions_that_are_not_renewable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="stopping",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            with self.assertRaises(StateConflict):
                store.renew_lease(intent.session_id)  # not bound yet
            store.bind_session(
                intent.session_id,
                remote_id="vm-1",
                hourly_rate=0.15,
                currency="USD",
                storage_size_gb=100,
                state="running",
            )
            store.request_shutdown(
                intent.session_id, reason="owner", force=False, forced_by=None
            )
            with self.assertRaises(StateConflict):
                store.renew_lease(intent.session_id)

    def test_adopt_session_binds_and_respects_the_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3", max_sessions=1)
            store.initialize()
            session_id = store.adopt_session(
                provider_kind="hyperstack",
                account_ref="default",
                remote_id="vm-console",
                workload="demo-desktop",
                purpose="console vm",
                volume_gb=100,
                ttl_seconds=3600,
                hourly_rate=0.5,
                currency="USD",
                storage_size_gb=100,
            )
            session = store.get_session(session_id)
            self.assertEqual(session["state"], "starting")
            self.assertEqual(session["remote_id"], "vm-console")
            self.assertIsNotNone(session["ttl_started_at"])
            with self.assertRaises(StateConflict):
                store.adopt_session(
                    provider_kind="hyperstack",
                    account_ref="default",
                    remote_id="vm-console",
                    workload="demo-desktop",
                    purpose="duplicate",
                    volume_gb=100,
                    ttl_seconds=3600,
                )
            with self.assertRaises(CapacityExceeded):
                store.adopt_session(
                    provider_kind="hyperstack",
                    account_ref="default",
                    remote_id="vm-other",
                    workload="demo-desktop",
                    purpose="over cap",
                    volume_gb=100,
                    ttl_seconds=3600,
                )

    def test_events_cursor_replays_missed_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            store.add_event(session_id="s-1", kind="one", detail="first")
            store.add_event(session_id="s-1", kind="two", detail="second")
            store.add_event(session_id="s-2", kind="three", detail="third")

            replay = store.list_events(after_id=0)
            self.assertEqual([event["kind"] for event in replay], ["one", "two", "three"])
            scoped = store.list_events(after_id=0, session_id="s-1")
            self.assertEqual([event["kind"] for event in scoped], ["one", "two"])
            cursor = replay[-1]["id"]
            self.assertEqual(store.list_events(after_id=cursor), [])

    def test_schema_v1_databases_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            store = Store(path)
            store.initialize()
            with store._connect() as connection:
                connection.execute("ALTER TABLE sessions DROP COLUMN ttl_started_at")
                connection.execute("PRAGMA user_version = 1")

            migrated = Store(path)
            migrated.initialize()
            with migrated._connect() as connection:
                columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(sessions)")
                }
                self.assertIn("ttl_started_at", columns)
                self.assertEqual(
                    connection.execute("PRAGMA user_version").fetchone()[0], 2
                )
            intent = migrated.reserve_launch(
                workload="demo-desktop",
                purpose="migrated",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            self.assertIsNotNone(migrated.get_session(intent.session_id))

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

    def test_intent_replay_after_abandon_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3", max_sessions=2)
            store.initialize()
            intent_id = str(uuid.uuid4())
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=intent_id,
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            store.abandon_session(intent.session_id)
            with self.assertRaises(IntentConflict) as caught:
                store.reserve_launch(
                    workload="demo-desktop",
                    purpose="test",
                    intent_id=intent_id,
                    candidates=[candidate()],
                    ttl_seconds=3600,
                    volume_gb=100,
                )
            self.assertEqual(str(caught.exception), USED_INTENT_MESSAGE)

    def test_ttl_force_creates_a_forced_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", clock=now)
            store.initialize()
            intent = store.reserve_launch(
                workload="demo-desktop",
                purpose="ttl force",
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
            created = store.expire_ttl(force=True)
            self.assertEqual(len(created), 1)
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertTrue(bool(shutdown["force"]))
            self.assertEqual(shutdown["forced_by"], "ttl")

    def test_unbound_ttl_abandons_expired_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = [datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)]

            def now():
                return clock[0]

            store = Store(Path(tmp) / "db.sqlite3", max_sessions=3, clock=now)
            store.initialize()
            expired = store.reserve_launch(
                workload="demo-desktop",
                purpose="stuck",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            fresh = store.reserve_launch(
                workload="demo-desktop",
                purpose="fresh",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            uncertain = store.reserve_launch(
                workload="demo-desktop",
                purpose="uncertain",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=60,
                volume_gb=100,
            )
            store.mark_create_uncertain(uncertain.session_id, reason="lost response")
            clock[0] = clock[0] + timedelta(seconds=61)

            swept = store.expire_unbound_ttl()
            self.assertEqual(swept, [expired.session_id])
            self.assertEqual(store.get_session(expired.session_id)["state"], "failed")
            with store._connect() as connection:
                row = connection.execute(
                    "SELECT state FROM reservations WHERE session_id = ?",
                    (expired.session_id,),
                ).fetchone()
            self.assertEqual(row["state"], "released")
            # The fresh session keeps its reservation; the uncertain one is
            # never swept because a provider resource may exist.
            self.assertEqual(store.get_session(fresh.session_id)["state"], "reserved")
            self.assertEqual(
                store.get_session(uncertain.session_id)["state"], "create_uncertain"
            )
            with self.assertRaises(StateConflict):
                store.abandon_session(uncertain.session_id)

    def test_release_stale_claims_recovers_dead_worker_claims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "db.sqlite3")
            store.initialize()
            store.reserve_launch(
                workload="demo-desktop",
                purpose="test",
                intent_id=str(uuid.uuid4()),
                candidates=[candidate()],
                ttl_seconds=3600,
                volume_gb=100,
            )
            stolen = store.claim_command("dead-worker", lease_seconds=3600)
            self.assertIsNotNone(stolen)
            self.assertIsNone(store.claim_command("next-worker", lease_seconds=3600))

            self.assertEqual(store.release_stale_claims(), 1)
            reclaim = store.claim_command("next-worker", lease_seconds=3600)
            self.assertIsNotNone(reclaim)
            self.assertEqual(reclaim.command_id, stolen.command_id)
            self.assertEqual(reclaim.payload.get("create_attempted"), None)

    def test_confirm_inventory_accepts_empty_inventory(self) -> None:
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
                state="running",
            )
            shutdown_id = store.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            store.persist_inventory(
                shutdown_id, resources=[], complete=False, expected=0
            )
            store.confirm_inventory(shutdown_id, note="checked the console")
            shutdown = store.get_shutdown(shutdown_id)
            self.assertTrue(bool(shutdown["inventory_complete"]))
            self.assertEqual(shutdown["inventory_expected"], 0)
            with self.assertRaises(StateConflict):
                store.confirm_inventory("missing-shutdown", note="nope")


if __name__ == "__main__":
    unittest.main()
