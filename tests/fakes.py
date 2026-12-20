"""Small fake provider and workload used by the unit tests."""

from __future__ import annotations

from typing import Any

from gpu_lease.models import ProvisionContext, SafetyDecision, SessionContext
from gpu_lease.providers.base import (
    CapacityItem,
    DeletionResult,
    LaunchSpec,
    ProviderError,
    ProviderErrorKind,
    ProviderPod,
    SSHConnection,
    StorageResource,
)


class FakeProvider:
    kind = "hyperstack"

    def __init__(self, *, rate: float = 0.15, gpu: str = "RTX A4000") -> None:
        self.rate = rate
        self.gpu = gpu
        self.created: list[ProviderPod] = []
        self.pods: list[ProviderPod] = []
        self.uncertain_once = False
        self.terminated = False
        self.deleted_storage: list[str] = []
        self.connection_ready = True
        self.connection_override = None

    def capacity(self):
        return [
            CapacityItem(
                gpu_model=self.gpu,
                available=True,
                availability="1 available",
                hourly_rate=self.rate,
                currency="USD",
                provider_model_id="flavor",
            )
        ]

    def create(self, spec: LaunchSpec, *, idempotency_key: str | None = None):
        pod = ProviderPod(
            provider_id="vm-1",
            name=spec.marked_name(50),
            state="running",
            raw_status="ACTIVE",
            gpu_model=spec.gpu_model,
            gpu_count=1,
            volume_gb=spec.volume_gb,
            hourly_rate=self.rate,
            currency="USD",
            created_at="2026-12-04T00:00:00+00:00",
        )
        if self.uncertain_once:
            self.uncertain_once = False
            self.pods = [pod]
            raise ProviderError(
                ProviderErrorKind.TRANSIENT,
                "create response was lost",
                outcome_uncertain=True,
            )
        self.created.append(pod)
        self.pods = [pod]
        return pod

    def list_pods(self):
        return list(self.pods)

    def inspect(self, pod_id: str):
        return next((pod for pod in self.pods if pod.provider_id == pod_id), None)

    def connection(self, pod_id: str):
        if self.connection_override is not None:
            return self.connection_override
        return SSHConnection(
            host="203.0.113.10",
            port=22,
            username="ubuntu",
            ready=self.connection_ready,
            host_key_alias=f"hyperstack-{pod_id}",
        )

    def ssh_host_public_key(self, pod_id: str, *, timeout_seconds: float = 90.0) -> str:
        return "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTests"

    def terminate(self, pod_id: str):
        self.terminated = True
        self.pods = []
        return DeletionResult(pod_id, True, True, "not found after deletion")

    def list_storage(self, pod_id: str):
        return [
            StorageResource(
                provider_id=f"hyperstack-root-disk:{pod_id}",
                kind="local_root_disk",
                size_gb=100,
                attached_resource_ids=(f"vm:{pod_id}",),
                shared=False,
                deleted_with_pod=True,
                billing_note="deleted with VM",
            )
        ]

    def delete_storage(self, storage_id: str):
        self.deleted_storage.append(storage_id)
        return DeletionResult(storage_id, True, True, "deleted with VM")


class FakeWorkload:
    name = "fake-desktop"
    supported_providers = ("hyperstack",)

    def __init__(self) -> None:
        self.provisioned = 0
        self.shutdown_completed = 0
        self.safe = False

    def gpu_models(self, provider_kind: str):
        return ("RTX A4000", "RTX A6000")

    def image_for(self, provider_kind: str):
        return "fake-image" if provider_kind in self.supported_providers else None

    def normalize_volume(self, provider_kind: str, requested: int | None) -> int:
        return 100

    def provision(self, ctx: ProvisionContext, transport: Any):
        self.provisioned += 1
        return {"kind": "fake", "host": "100.64.0.10"}

    def readiness(self, ctx: SessionContext, transport: Any) -> bool:
        return True

    def collect_before_shutdown(self, ctx: SessionContext, *, force: bool):
        if force or ctx.safe_to_delete_at:
            return SafetyDecision(True, "safe")
        return SafetyDecision(False, "not marked safe")

    def on_shutdown_complete(self, ctx: SessionContext) -> None:
        self.shutdown_completed += 1
