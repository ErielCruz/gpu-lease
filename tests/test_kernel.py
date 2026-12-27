from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gpu_lease.config import Settings
from gpu_lease.kernel import Kernel, KernelError
from gpu_lease.models import LaunchRequest, ProviderSettings
from gpu_lease.providers.base import CapacityItem
from gpu_lease.ssh import SSHError
from gpu_lease.store import IntentConflict, Store
from tests.fakes import FakeProvider, FakeWorkload


def make_settings(root: Path) -> Settings:
    return Settings(
        data_root=root,
        database_path=root / "gpu-lease.sqlite3",
        bind_host="127.0.0.1",
        port=8090,
        api_token="test-token",
        max_sessions=2,
        default_ttl_minutes=180,
        worker_interval_seconds=0.2,
        ssh_private_key=None,
        ssh_known_hosts=root / "known_hosts",
        providers={
            "hyperstack": ProviderSettings(
                kind="hyperstack",
                account_ref="default",
                image="fake-image",
                api_key="test",
                ssh_cidr="203.0.113.10/32",
            )
        },
    )


def make_kernel(
    root: Path,
    provider: FakeProvider,
    workload: FakeWorkload,
    *,
    provision_timeout_seconds: int | None = None,
    clock=None,
    settings: Settings | None = None,
):
    settings = settings or make_settings(root)
    if provision_timeout_seconds is not None:
        settings = replace(
            settings, provision_timeout_seconds=provision_timeout_seconds
        )
    store = Store(settings.database_path, max_sessions=settings.max_sessions)
    store.initialize()
    kernel = Kernel(
        store=store,
        settings=settings,
        providers={"hyperstack": provider},
        workloads={workload.name: workload},
        transport_factory=lambda *_: object(),
        clock=clock,
    )
    return store, kernel


def launch(kernel: Kernel, workload: str = "fake-desktop"):
    return kernel.launch(
        LaunchRequest(
            workload=workload,
            purpose="test session",
            intent_id=str(uuid.uuid4()),
            gpu="auto",
        )
    )


class KernelTests(unittest.TestCase):
    def test_launch_provisions_and_shutdown_requires_mark_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)

            self.assertTrue(kernel.run_once())
            self.assertTrue(kernel.run_once())
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "running")
            self.assertEqual(workload.provisioned, 1)
            self.assertEqual(session["connection_json"], '{"host":"100.64.0.10","kind":"fake"}')

            kernel.request_shutdown(
                intent.session_id, reason="owner", force=False, forced_by=None
            )
            kernel.request_shutdown(
                intent.session_id, reason="idle_default", force=False, forced_by=None
            )
            kernel.run_once()
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["state"], "awaiting_safety")
            self.assertFalse(provider.terminated)

            self.assertTrue(kernel.mark_safe(intent.session_id, "synced"))
            kernel.run_once()
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["state"], "completed")
            self.assertTrue(provider.terminated)
            self.assertEqual(workload.shutdown_completed, 1)
            self.assertEqual(store.get_session(intent.session_id)["state"], "deleted")
            with store._connect() as connection:
                row = connection.execute(
                    "SELECT state FROM reservations WHERE session_id = ?",
                    (intent.session_id,),
                ).fetchone()
            self.assertEqual(row["state"], "released")

            events = store.list_events(session_id=intent.session_id)
            kinds = [event["kind"] for event in events]
            for kind in (
                "session_reserved",
                "launch_succeeded",
                "provisioned",
                "shutdown_requested",
                "shutdown_request_repeated",
                "safe_to_delete_marked",
                "shutdown_completed",
            ):
                self.assertIn(kind, kinds)
            for event in events:
                for forbidden in ("purpose", "remote_id", "host", "path", "note"):
                    self.assertNotIn(forbidden, event["data"])
            provisioned = next(
                event for event in events if event["kind"] == "provisioned"
            )
            self.assertIn("provision_seconds", provisioned["data"])
            completed = next(
                event for event in events if event["kind"] == "shutdown_completed"
            )
            self.assertIs(completed["data"]["absence_confirmed"], True)
            self.assertIs(completed["data"]["storage_deleted"], True)
            self.assertIn("lifetime_seconds", completed["data"])
            self.assertNotIn("provision_seconds", completed["data"])

    def test_legacy_workload_name_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            workload = FakeWorkload()
            workload.name = "gpu-base"
            settings = make_settings(root)
            store = Store(settings.database_path, max_sessions=settings.max_sessions)
            store.initialize()
            kernel = Kernel(
                store=store,
                settings=settings,
                providers={"hyperstack": provider},
                workloads={"gpu-base": workload},
                transport_factory=lambda *_: object(),
            )
            with self.assertRaises(KernelError):
                launch(kernel, workload="studio-gpu")

    def test_force_bypasses_safety_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            kernel.run_once()
            kernel.run_once()

            kernel.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            kernel.run_once()
            self.assertEqual(
                store.get_shutdown_for_session(intent.session_id)["state"], "completed"
            )
            self.assertTrue(provider.terminated)

    def test_uncertain_create_reconciles_by_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            provider.uncertain_once = True
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)

            kernel.run_once()
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "create_uncertain")
            command = store.get_latest_command(intent.session_id, "launch")
            self.assertEqual(command["state"], "reconciliation_required")

            result = kernel.reconcile(intent.session_id)
            self.assertEqual(result["state"], "queued")
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "running")

    def test_incomplete_storage_inventory_blocks_deletion(self) -> None:
        class IncompleteProvider(FakeProvider):
            complete = False

            def list_storage(self, pod_id: str):
                resources = super().list_storage(pod_id)
                return [
                    type(resources[0])(
                        provider_id=resources[0].provider_id,
                        kind=resources[0].kind,
                        size_gb=resources[0].size_gb,
                        attached_resource_ids=resources[0].attached_resource_ids,
                        shared=resources[0].shared,
                        deleted_with_pod=resources[0].deleted_with_pod,
                        billing_note=resources[0].billing_note,
                        inventory_complete=self.complete,
                        inventory_note=None if self.complete else "provider lag",
                    )
                ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = IncompleteProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            kernel.run_once()
            kernel.run_once()
            kernel.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            kernel.run_once()
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["state"], "collecting")
            self.assertFalse(provider.terminated)
            provider.complete = True
            kernel.run_once()
            self.assertEqual(
                store.get_shutdown_for_session(intent.session_id)["state"], "completed"
            )
            self.assertTrue(provider.terminated)

    def test_abandon_cancels_pending_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            kernel.abandon(intent.session_id)
            kernel.run_once()
            self.assertEqual(provider.created, [])
            self.assertEqual(store.get_session(intent.session_id)["state"], "failed")
            with store._connect() as connection:
                row = connection.execute(
                    "SELECT state FROM commands WHERE session_id = ?",
                    (intent.session_id,),
                ).fetchone()
            self.assertEqual(row["state"], "cancelled")

    def test_empty_storage_inventory_blocks_deletion(self) -> None:
        class EmptyStorageProvider(FakeProvider):
            def list_storage(self, pod_id: str):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = EmptyStorageProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            kernel.run_once()
            kernel.run_once()
            kernel.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            kernel.run_once()
            self.assertEqual(
                store.get_shutdown_for_session(intent.session_id)["state"], "collecting"
            )
            self.assertFalse(provider.terminated)

    def test_mismatched_create_is_bound_for_review(self) -> None:
        class WrongProvider(FakeProvider):
            def create(self, spec, *, idempotency_key=None):
                pod = super().create(spec, idempotency_key=idempotency_key)
                return type(pod)(
                    provider_id=pod.provider_id,
                    name=pod.name,
                    state=pod.state,
                    raw_status=pod.raw_status,
                    gpu_model="RTX A6000",
                    gpu_count=1,
                    volume_gb=pod.volume_gb,
                    hourly_rate=pod.hourly_rate,
                    currency=pod.currency,
                    created_at=pod.created_at,
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = WrongProvider()
            store, kernel = make_kernel(root, provider, FakeWorkload())
            intent = launch(kernel)
            kernel.run_once()
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "needs_attention")
            self.assertEqual(session["remote_id"], "vm-1")

    def test_failed_pod_is_bound_not_released(self) -> None:
        class FailedPodProvider(FakeProvider):
            def create(self, spec, *, idempotency_key=None):
                pod = super().create(spec, idempotency_key=idempotency_key)
                return type(pod)(
                    provider_id=pod.provider_id,
                    name=pod.name,
                    state="failed",
                    raw_status="ERROR",
                    gpu_model=pod.gpu_model,
                    gpu_count=pod.gpu_count,
                    volume_gb=pod.volume_gb,
                    hourly_rate=pod.hourly_rate,
                    currency=pod.currency,
                    created_at=pod.created_at,
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FailedPodProvider()
            store, kernel = make_kernel(root, provider, FakeWorkload())
            intent = launch(kernel)
            kernel.run_once()
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "needs_attention")
            self.assertEqual(session["remote_id"], "vm-1")

    def test_pre_create_failure_releases_reservation(self) -> None:
        class NoCapacityProvider(FakeProvider):
            def create(self, spec, *, idempotency_key=None):
                from gpu_lease.providers.base import ProviderError, ProviderErrorKind

                raise ProviderError(
                    ProviderErrorKind.CAPACITY, "no capacity", retryable=False
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, kernel = make_kernel(root, NoCapacityProvider(), FakeWorkload())
            intent = launch(kernel)
            kernel.run_once()
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "failed")
            with store._connect() as connection:
                row = connection.execute(
                    "SELECT state FROM reservations WHERE session_id = ?",
                    (intent.session_id,),
                ).fetchone()
            self.assertEqual(row["state"], "released")

    def test_create_retries_the_a4000_until_stock_returns(self) -> None:
        from datetime import datetime, timedelta

        from gpu_lease.kernel import CREATE_RETRY_DELAYS
        from gpu_lease.providers.base import (
            CapacityItem,
            ProviderError,
            ProviderErrorKind,
        )

        class TwoGpuProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.a4000_attempts = 0

            def capacity(self):
                return [
                    CapacityItem(
                        gpu_model="RTX A4000", available=True, availability="1",
                        hourly_rate=0.15, currency="USD", provider_model_id="a4000",
                    ),
                    CapacityItem(
                        gpu_model="RTX A6000", available=True, availability="1",
                        hourly_rate=0.50, currency="USD", provider_model_id="a6000",
                    ),
                ]

            def create(self, spec, *, idempotency_key=None):
                if spec.gpu_model == "RTX A4000":
                    self.a4000_attempts += 1
                    if self.a4000_attempts <= 2:
                        raise ProviderError(
                            ProviderErrorKind.CAPACITY, "not enough stock", retryable=True
                        )
                return super().create(spec, idempotency_key=idempotency_key)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = TwoGpuProvider()
            store, kernel = make_kernel(root, provider, FakeWorkload())
            clock = {"now": "2026-12-07T00:00:00+00:00"}
            kernel._now = lambda: clock["now"]  # type: ignore[method-assign]
            intent = launch(kernel)

            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "reserved")
            clock["now"] = (
                datetime.fromisoformat(clock["now"]) + timedelta(seconds=120)
            ).isoformat()
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "reserved")
            clock["now"] = (
                datetime.fromisoformat(clock["now"]) + timedelta(seconds=120)
            ).isoformat()
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")

            self.assertEqual(provider.a4000_attempts, 3)
            self.assertEqual(provider.created[-1].gpu_model, "RTX A4000")
            command = store.get_latest_command(intent.session_id, "launch")
            payload = json.loads(command["payload"])
            self.assertEqual(
                [item["gpu_model"] for item in payload["candidates"]], ["RTX A4000"]
            )
            self.assertEqual(payload["candidate_retries"]["hyperstack/RTX A4000"], 2)

    def test_create_retry_budget_is_bounded_without_other_gpus(self) -> None:
        from datetime import datetime, timedelta

        from gpu_lease.kernel import CREATE_RETRY_DELAYS
        from gpu_lease.providers.base import (
            CapacityItem,
            ProviderError,
            ProviderErrorKind,
        )

        class TwoGpuProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.a4000_attempts = 0

            def capacity(self):
                return [
                    CapacityItem(
                        gpu_model="RTX A4000", available=True, availability="1",
                        hourly_rate=0.15, currency="USD", provider_model_id="a4000",
                    ),
                    CapacityItem(
                        gpu_model="RTX A6000", available=True, availability="1",
                        hourly_rate=0.50, currency="USD", provider_model_id="a6000",
                    ),
                ]

            def create(self, spec, *, idempotency_key=None):
                if spec.gpu_model == "RTX A4000":
                    self.a4000_attempts += 1
                raise ProviderError(
                    ProviderErrorKind.CAPACITY, "not enough stock", retryable=True
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = TwoGpuProvider()
            store, kernel = make_kernel(root, provider, FakeWorkload())
            clock = {"now": "2026-12-07T00:00:00+00:00"}
            kernel._now = lambda: clock["now"]  # type: ignore[method-assign]
            intent = launch(kernel)
            for _ in range(len(CREATE_RETRY_DELAYS) + 3):
                clock["now"] = (
                    datetime.fromisoformat(clock["now"]) + timedelta(seconds=120)
                ).isoformat()
                kernel.run_once()

            self.assertEqual(provider.a4000_attempts, len(CREATE_RETRY_DELAYS))
            self.assertEqual(provider.created, [])
            self.assertEqual(store.get_session(intent.session_id)["state"], "failed")

    def test_replay_of_released_intent_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            request = LaunchRequest(
                workload="fake-desktop",
                purpose="test session",
                intent_id=str(uuid.uuid4()),
                gpu="auto",
            )
            first = kernel.launch(request)
            kernel.abandon(first.session_id)
            with self.assertRaises(IntentConflict):
                kernel.launch(request)
            # A replay of a live intent is still idempotent.
            live = kernel.launch(
                LaunchRequest(
                    workload="fake-desktop",
                    purpose="live",
                    intent_id=str(uuid.uuid4()),
                    gpu="auto",
                )
            )
            replay = kernel.launch(
                LaunchRequest(
                    workload="fake-desktop",
                    purpose="live",
                    intent_id=live.intent_id,
                    gpu="auto",
                )
            )
            self.assertFalse(replay.created)
            self.assertEqual(replay.session_id, live.session_id)

    def test_owner_can_confirm_an_empty_inventory(self) -> None:
        class EmptyStorageProvider(FakeProvider):
            def list_storage(self, pod_id: str):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = EmptyStorageProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            kernel.run_once()
            kernel.run_once()
            kernel.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            kernel.run_once()
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["state"], "collecting")
            self.assertFalse(provider.terminated)

            confirmed = kernel.confirm_inventory(
                intent.session_id, "checked the provider console"
            )
            self.assertTrue(confirmed["inventory_complete"])
            kernel.run_once()
            self.assertEqual(
                store.get_shutdown_for_session(intent.session_id)["state"], "completed"
            )
            self.assertTrue(provider.terminated)

    def test_owner_can_confirm_a_partial_inventory(self) -> None:
        class IncompleteProvider(FakeProvider):
            def list_storage(self, pod_id: str):
                resources = super().list_storage(pod_id)
                return [
                    type(resources[0])(
                        provider_id=resources[0].provider_id,
                        kind=resources[0].kind,
                        size_gb=resources[0].size_gb,
                        attached_resource_ids=resources[0].attached_resource_ids,
                        shared=resources[0].shared,
                        deleted_with_pod=resources[0].deleted_with_pod,
                        billing_note=resources[0].billing_note,
                        inventory_complete=False,
                        inventory_note="provider lag",
                    )
                ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = IncompleteProvider()
            store, kernel = make_kernel(root, provider, FakeWorkload())
            intent = launch(kernel)
            kernel.run_once()
            kernel.run_once()
            kernel.request_shutdown(
                intent.session_id, reason="owner", force=True, forced_by="test"
            )
            kernel.run_once()
            self.assertFalse(provider.terminated)
            kernel.confirm_inventory(intent.session_id, "the root disk is all there is")
            kernel.run_once()
            self.assertEqual(
                store.get_shutdown_for_session(intent.session_id)["state"], "completed"
            )
            self.assertTrue(provider.terminated)

    def test_stale_claims_are_released_at_worker_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            stolen = store.claim_command("dead-worker", lease_seconds=3600)
            self.assertIsNotNone(stolen)
            self.assertEqual(kernel.recover_stale_claims(), 1)
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")

    def test_crash_after_definite_failure_resumes_the_candidate_loop(self) -> None:
        from gpu_lease.providers.base import (
            CapacityItem,
            ProviderError,
            ProviderErrorKind,
        )

        class TwoGpuProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.reject_a4000_once = True

            def capacity(self):
                return [
                    CapacityItem(
                        gpu_model="RTX A4000",
                        available=True,
                        availability="1 available",
                        hourly_rate=0.15,
                        currency="USD",
                        provider_model_id="flavor-a",
                    ),
                    CapacityItem(
                        gpu_model="RTX A6000",
                        available=True,
                        availability="1 available",
                        hourly_rate=0.5,
                        currency="USD",
                        provider_model_id="flavor-b",
                    ),
                ]

            def create(self, spec, *, idempotency_key=None):
                if self.reject_a4000_once and spec.gpu_model == "RTX A4000":
                    self.reject_a4000_once = False
                    raise ProviderError(
                        ProviderErrorKind.CAPACITY, "no capacity", retryable=True
                    )
                return super().create(spec, idempotency_key=idempotency_key)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = TwoGpuProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)

            # Simulate a worker crash right after the first candidate was
            # definitely rejected and before the next candidate is attempted.
            # The crash hits the third payload write: candidate one's attempt,
            # candidate one's definite-failure record, then candidate two's
            # pre-create write (which must not persist).
            original = store.update_command_payload
            calls = {"count": 0}

            def crash_on_third_write(*args, **kwargs):
                calls["count"] += 1
                if calls["count"] >= 3:
                    raise RuntimeError("simulated worker crash")
                return original(*args, **kwargs)

            store.update_command_payload = crash_on_third_write
            with self.assertRaises(RuntimeError):
                kernel.run_once()
            store.update_command_payload = original

            payload = store.get_launch_payload(intent.intent_id)
            self.assertFalse(payload["create_attempted"])
            self.assertIn("create_definite_failure", payload)

            # Restart: the claim is stale and the attempt definitely failed,
            # so the launch resumes the candidate loop instead of parking in
            # reconciliation.
            kernel.recover_stale_claims()
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "running")

    def test_adopt_provisions_and_reports_machine_facts(self) -> None:
        from gpu_lease.providers.base import ProviderPod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            provider.pods = [
                ProviderPod(
                    provider_id="vm-console",
                    name="console-vm",
                    state="running",
                    raw_status="ACTIVE",
                    gpu_model="RTX A4000",
                    gpu_count=1,
                    volume_gb=100,
                    hourly_rate=0.5,
                    currency="USD",
                    created_at="2026-12-05T00:00:00+00:00",
                )
            ]
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)

            result = kernel.adopt(
                provider_kind="hyperstack",
                remote_id="vm-console",
                workload="fake-desktop",
                purpose="console vm",
                ttl_minutes=60,
            )
            self.assertTrue(result["created"])
            session_id = result["session_id"]
            self.assertEqual(store.get_session(session_id)["state"], "starting")
            self.assertEqual(store.get_latest_command(session_id, "provision")["state"], "pending")

            kernel.run_once()
            self.assertEqual(store.get_session(session_id)["state"], "running")
            self.assertEqual(workload.provisioned, 1)

            status = kernel.status(session_id)
            self.assertEqual(status["ssh"]["host"], "203.0.113.10")
            self.assertEqual(status["ssh"]["port"], 22)
            self.assertEqual(status["ssh"]["username"], "ubuntu")
            self.assertEqual(status["ssh"]["host_key_alias"], "hyperstack-vm-console")
            self.assertTrue(status["ssh"]["host_key"].startswith("ssh-ed25519 "))
            self.assertIsNone(status["ssh"]["private_key"])
            self.assertIsNotNone(status["session"]["lease_expires_at"])

            renewed = kernel.renew(session_id)
            self.assertEqual(renewed["state"], "running")
            self.assertIsNotNone(renewed["lease_expires_at"])
            self.assertEqual(
                kernel.status(session_id)["session"]["lease_expires_at"],
                renewed["lease_expires_at"],
            )

    def test_status_publishes_the_configured_private_key_path(self) -> None:
        from gpu_lease.providers.base import ProviderPod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            provider.pods = [
                ProviderPod(
                    provider_id="vm-console",
                    name="console-vm",
                    state="running",
                    raw_status="ACTIVE",
                    gpu_model="RTX A4000",
                    gpu_count=1,
                    volume_gb=100,
                    hourly_rate=0.5,
                    currency="USD",
                    created_at="2026-12-05T00:00:00+00:00",
                )
            ]
            settings = make_settings(root)
            settings = replace(
                settings,
                providers={
                    "hyperstack": replace(
                        settings.providers["hyperstack"],
                        ssh_private_key="/home/tester/.ssh/gpu-lease",
                    )
                },
            )
            store, kernel = make_kernel(
                root, provider, FakeWorkload(), settings=settings
            )
            session_id = kernel.adopt(
                provider_kind="hyperstack",
                remote_id="vm-console",
                workload="fake-desktop",
                purpose="console vm",
                ttl_minutes=60,
            )["session_id"]
            kernel.run_once()

            status = kernel.status(session_id)
            self.assertEqual(
                status["ssh"]["private_key"], "/home/tester/.ssh/gpu-lease"
            )

    def test_adopt_rejects_a_machine_with_the_wrong_gpu(self) -> None:
        from gpu_lease.providers.base import ProviderPod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            provider.pods = [
                ProviderPod(
                    provider_id="vm-big",
                    name="console-vm",
                    state="running",
                    raw_status="ACTIVE",
                    gpu_model="H100",
                    gpu_count=1,
                    volume_gb=100,
                    hourly_rate=5.0,
                    currency="USD",
                    created_at="2026-12-05T00:00:00+00:00",
                )
            ]
            store, kernel = make_kernel(root, provider, FakeWorkload())
            with self.assertRaises(KernelError):
                kernel.adopt(
                    provider_kind="hyperstack",
                    remote_id="vm-big",
                    workload="fake-desktop",
                    purpose="wrong gpu",
                )
            with self.assertRaises(KernelError):
                kernel.adopt(
                    provider_kind="hyperstack",
                    remote_id="vm-missing",
                    workload="fake-desktop",
                    purpose="missing",
                )

    def test_disabled_provider_is_not_launched(self) -> None:
        from gpu_lease.kernel import NoCapacity

        class OpenRelayWorkload(FakeWorkload):
            supported_providers = ("openrelay", "hyperstack")

        class OpenRelayFake(FakeProvider):
            kind = "openrelay"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            settings = type(settings)(
                **{
                    **settings.__dict__,
                    "providers": {
                        "hyperstack": ProviderSettings(
                            kind="hyperstack",
                            account_ref="default",
                            image="fake-image",
                            api_key="test",
                            ssh_cidr=None,
                        ),
                        "openrelay": ProviderSettings(
                            kind="openrelay",
                            account_ref="default",
                            image=None,
                            api_key="test",
                        ),
                    },
                }
            )
            store = Store(settings.database_path, max_sessions=2)
            store.initialize()
            kernel = Kernel(
                store=store,
                settings=settings,
                providers={"hyperstack": FakeProvider(), "openrelay": OpenRelayFake()},
                workloads={"fake-desktop": OpenRelayWorkload()},
                transport_factory=lambda *_: object(),
            )
            with self.assertRaises(NoCapacity):
                kernel.launch(
                    LaunchRequest(
                        workload="fake-desktop",
                        purpose="openrelay only",
                        intent_id=str(uuid.uuid4()),
                        gpu="auto",
                        providers=("openrelay",),
                    )
                )

    def test_provider_error_relaunches_the_same_candidate(self) -> None:
        class FlakyBootProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.create_count = 0
                self.terminated_ids: list[str] = []

            def create(self, spec, *, idempotency_key=None):
                pod = super().create(spec, idempotency_key=idempotency_key)
                self.create_count += 1
                pod = replace(
                    pod,
                    provider_id=f"vm-{self.create_count}",
                    state="starting",
                    raw_status="CREATING",
                    ssh=None,
                )
                self.pods = [pod]
                self.created[-1] = pod
                return pod

            def inspect(self, pod_id: str):
                pod = super().inspect(pod_id)
                if pod is None:
                    return None
                number = int(pod.provider_id.rsplit("-", 1)[1])
                if number == 1:
                    return replace(
                        pod, state="failed", raw_status="ERROR", ssh=None
                    )
                return replace(
                    pod, state="running", raw_status="ACTIVE", ssh=None
                )

            def terminate(self, pod_id: str):
                self.terminated_ids.append(pod_id)
                return super().terminate(pod_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FlakyBootProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            for _ in range(12):
                kernel.run_once()

            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "running")
            self.assertEqual(provider.create_count, 2)
            self.assertEqual(provider.terminated_ids, ["vm-1"])
            self.assertEqual(session["remote_id"], "vm-2")
            events = store.list_events(session_id=intent.session_id)
            retries = [event for event in events if event["kind"] == "launch_retry"]
            self.assertEqual(len(retries), 1)
            self.assertEqual(retries[0]["data"]["attempt"], 1)
            self.assertEqual(retries[0]["data"]["attempt_limit"], 3)
            self.assertIn("provisioned", [event["kind"] for event in events])

    def test_boot_failures_retry_a4000_then_fail_without_fallback(self) -> None:
        class TwoGpuFlakyProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.create_count = 0
                self.terminated_ids: list[str] = []

            def capacity(self):
                return [
                    CapacityItem(
                        gpu_model="RTX A4000",
                        available=True,
                        availability="1 available",
                        hourly_rate=0.10,
                        currency="USD",
                        provider_model_id="a4000",
                    ),
                    CapacityItem(
                        gpu_model="RTX A6000",
                        available=True,
                        availability="1 available",
                        hourly_rate=0.50,
                        currency="USD",
                        provider_model_id="a6000",
                    ),
                ]

            def create(self, spec, *, idempotency_key=None):
                pod = super().create(spec, idempotency_key=idempotency_key)
                self.create_count += 1
                pod = replace(
                    pod,
                    provider_id=f"vm-{self.create_count}",
                    state="starting",
                    raw_status="CREATING",
                    ssh=None,
                )
                self.pods = [pod]
                self.created[-1] = pod
                return pod

            def inspect(self, pod_id: str):
                pod = super().inspect(pod_id)
                if pod is None:
                    return None
                if pod.gpu_model == "RTX A4000":
                    return replace(
                        pod, state="failed", raw_status="ERROR", ssh=None
                    )
                return replace(
                    pod, state="running", raw_status="ACTIVE", ssh=None
                )

            def terminate(self, pod_id: str):
                self.terminated_ids.append(pod_id)
                return super().terminate(pod_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = TwoGpuFlakyProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            for _ in range(40):
                kernel.run_once()

            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "failed")
            self.assertEqual(provider.create_count, 3)
            self.assertEqual(provider.terminated_ids, ["vm-1", "vm-2", "vm-3"])
            self.assertEqual(provider.created[-1].gpu_model, "RTX A4000")
            self.assertEqual(workload.provisioned, 0)
            events = store.list_events(session_id=intent.session_id)
            retries = [event for event in events if event["kind"] == "launch_retry"]
            retries.reverse()
            self.assertEqual(len(retries), 3)
            self.assertEqual(
                [event["data"]["attempt"] for event in retries], [1, 2, 3]
            )
            self.assertEqual(
                retries[-1]["detail"],
                "boot attempts exhausted; trying the next candidate",
            )
            command = store.get_latest_command(intent.session_id, "launch")
            payload = json.loads(command["payload"])
            self.assertIn(
                "hyperstack/RTX A4000", payload["exhausted_candidates"]
            )
            self.assertEqual(
                payload["boot_attempts"]["hyperstack/RTX A4000"], 3
            )

    def test_boot_attempts_exhausted_fails_session_with_reason(self) -> None:
        class AlwaysFailProvider(FakeProvider):
            def __init__(self) -> None:
                super().__init__()
                self.create_count = 0
                self.terminated_ids: list[str] = []

            def create(self, spec, *, idempotency_key=None):
                pod = super().create(spec, idempotency_key=idempotency_key)
                self.create_count += 1
                pod = replace(
                    pod,
                    provider_id=f"vm-{self.create_count}",
                    state="starting",
                    raw_status="CREATING",
                    ssh=None,
                )
                self.pods = [pod]
                self.created[-1] = pod
                return pod

            def inspect(self, pod_id: str):
                pod = super().inspect(pod_id)
                if pod is None:
                    return None
                return replace(
                    pod, state="failed", raw_status="ERROR", ssh=None
                )

            def terminate(self, pod_id: str):
                self.terminated_ids.append(pod_id)
                return super().terminate(pod_id)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = AlwaysFailProvider()
            workload = FakeWorkload()
            store, kernel = make_kernel(root, provider, workload)
            intent = launch(kernel)
            for _ in range(30):
                kernel.run_once()

            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "failed")
            self.assertIsNone(session["remote_id"])
            self.assertIn("ERROR before SSH became ready", session["failure_reason"])
            self.assertEqual(provider.create_count, 3)
            self.assertEqual(provider.terminated_ids, ["vm-1", "vm-2", "vm-3"])
            self.assertIsNone(store.get_shutdown_for_session(intent.session_id))
            with store._connect() as connection:
                row = connection.execute(
                    "SELECT state FROM reservations WHERE session_id = ?",
                    (intent.session_id,),
                ).fetchone()
            self.assertEqual(row["state"], "released")

    def test_stuck_boot_times_out_with_provider_status_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = [datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)]
            provider = FakeProvider()
            provider.connection_ready = False
            workload = FakeWorkload()
            store, kernel = make_kernel(
                root,
                provider,
                workload,
                provision_timeout_seconds=600,
                clock=lambda: clock[0],
            )
            intent = launch(kernel)
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")

            provider.pods[0] = replace(
                provider.pods[0],
                state="starting",
                raw_status="BUILD",
                ssh=None,
                evidence={"floating_ip_status": "ATTACHING"},
            )
            kernel.run_once()
            command = store.get_latest_command(intent.session_id, "provision")
            self.assertEqual(command["state"], "pending")
            self.assertIn("BUILD", command["last_error"])
            self.assertIn("ATTACHING", command["last_error"])

            clock[0] += timedelta(seconds=601)
            kernel.run_once()

            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "stopping")
            self.assertIn("600 seconds", session["failure_reason"])
            self.assertIn("BUILD", session["failure_reason"])
            shutdown = store.get_shutdown_for_session(intent.session_id)
            self.assertEqual(shutdown["reason"], "provision_timeout")

    def test_transient_ssh_failure_is_retried_within_the_deadline(self) -> None:
        class FlakyWorkload(FakeWorkload):
            attempts = 0

            def provision(self, ctx, transport):
                self.attempts += 1
                if self.attempts == 1:
                    raise SSHError("remote command timed out after 300s")
                return super().provision(ctx, transport)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = [datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)]
            provider = FakeProvider()
            workload = FlakyWorkload()
            store, kernel = make_kernel(root, provider, workload, clock=lambda: clock[0])
            intent = launch(kernel)
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "starting")

            # sshd can lag RUNNING; the first SSH attempt fails. That must be
            # a retryable state, not a permanent provisioning failure.
            kernel.run_once()
            session = store.get_session(intent.session_id)
            self.assertEqual(session["state"], "starting")
            command = store.get_latest_command(intent.session_id, "provision")
            self.assertEqual(command["state"], "pending")
            self.assertIn("SSHError", command["last_error"])

            clock[0] += timedelta(seconds=31)
            kernel.run_once()
            self.assertEqual(store.get_session(intent.session_id)["state"], "running")
            self.assertEqual(workload.provisioned, 1)

    def test_hyperstack_misconfig_blocks_hyperstack_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            settings = type(settings)(
                **{
                    **settings.__dict__,
                    "providers": {
                        "hyperstack": ProviderSettings(
                            kind="hyperstack",
                            account_ref="default",
                            image="fake-image",
                            api_key="test",
                            ssh_cidr=None,
                        )
                    },
                }
            )
            store = Store(settings.database_path, max_sessions=2)
            store.initialize()
            kernel = Kernel(
                store=store,
                settings=settings,
                providers={"hyperstack": FakeProvider()},
                workloads={"fake-desktop": FakeWorkload()},
                transport_factory=lambda *_: object(),
            )
            with self.assertRaises(KernelError):
                kernel.launch(
                    LaunchRequest(
                        workload="fake-desktop",
                        purpose="blocked",
                        intent_id=str(uuid.uuid4()),
                        gpu="auto",
                    )
                )


if __name__ == "__main__":
    unittest.main()
