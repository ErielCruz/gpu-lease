from __future__ import annotations

import tempfile
import unittest
import uuid
from pathlib import Path

from gpu_lease.config import Settings
from gpu_lease.kernel import Kernel
from gpu_lease.models import LaunchRequest, ProviderSettings
from gpu_lease.store import Store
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


def make_kernel(root: Path, provider: FakeProvider, workload: FakeWorkload):
    settings = make_settings(root)
    store = Store(settings.database_path, max_sessions=settings.max_sessions)
    store.initialize()
    kernel = Kernel(
        store=store,
        settings=settings,
        providers={"hyperstack": provider},
        workloads={workload.name: workload},
        transport_factory=lambda *_: object(),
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
                    ProviderErrorKind.CAPACITY, "no capacity", retryable=True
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


if __name__ == "__main__":
    unittest.main()
