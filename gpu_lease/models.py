"""Small domain types shared by the store, planner, kernel, and workloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class LaunchCandidate:
    """One cheapest-first launch option persisted with a launch command."""

    provider_kind: str
    account_ref: str
    gpu_model: str
    hourly_rate: float | None
    currency: str
    storage_size_gb: int
    image: str
    price_comparable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_kind": self.provider_kind,
            "account_ref": self.account_ref,
            "gpu_model": self.gpu_model,
            "hourly_rate": self.hourly_rate,
            "currency": self.currency,
            "storage_size_gb": self.storage_size_gb,
            "image": self.image,
            "price_comparable": self.price_comparable,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "LaunchCandidate":
        return cls(
            provider_kind=str(value["provider_kind"]),
            account_ref=str(value.get("account_ref") or "default"),
            gpu_model=str(value["gpu_model"]),
            hourly_rate=(
                float(value["hourly_rate"])
                if isinstance(value.get("hourly_rate"), (int, float))
                else None
            ),
            currency=str(value.get("currency") or "USD"),
            storage_size_gb=int(value["storage_size_gb"]),
            image=str(value["image"]),
            price_comparable=bool(value.get("price_comparable", True)),
        )


@dataclass(frozen=True)
class LaunchRequest:
    workload: str
    purpose: str
    intent_id: str
    gpu: str = "auto"
    providers: tuple[str, ...] = ()
    volume_gb: int | None = None
    ttl_minutes: int = 180


@dataclass(frozen=True)
class LaunchIntent:
    session_id: str
    reservation_id: str
    command_id: str
    intent_id: str
    created: bool


@dataclass(frozen=True)
class SessionContext:
    id: str
    provider_kind: str
    remote_id: str | None
    workload: str
    purpose: str
    state: str
    hourly_rate: float | None
    currency: str | None
    storage_size_gb: int | None
    ttl_seconds: int
    connection: Mapping[str, Any] | None
    safe_to_delete_at: str | None
    safe_to_delete_note: str | None


@dataclass(frozen=True)
class ProvisionContext:
    session: SessionContext
    purpose: str


@dataclass(frozen=True)
class SafetyDecision:
    ready: bool
    reason: str | None = None


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class RemoteTransport(Protocol):
    """The only transport a workload receives. No provider credentials."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: int = 300,
        input: bytes | None = None,
    ) -> CommandResult: ...

    def run_script(
        self,
        script: str,
        *,
        timeout: int = 300,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...

    def upload(self, local_path: str, remote_path: str) -> None: ...

    def upload_bytes(self, data: bytes, remote_path: str) -> None: ...

    def download(self, remote_path: str, local_path: str) -> None: ...


class Workload(Protocol):
    name: str
    supported_providers: tuple[str, ...]

    def gpu_models(self, provider_kind: str) -> tuple[str, ...]: ...

    def image_for(self, provider_kind: str) -> str | None: ...

    def normalize_volume(self, provider_kind: str, requested: int | None) -> int: ...

    def provision(
        self,
        ctx: ProvisionContext,
        transport: RemoteTransport,
    ) -> dict[str, Any]: ...

    def readiness(
        self,
        ctx: SessionContext,
        transport: RemoteTransport,
    ) -> bool: ...

    def collect_before_shutdown(
        self,
        ctx: SessionContext,
        *,
        force: bool,
    ) -> SafetyDecision: ...

    def on_shutdown_complete(self, ctx: SessionContext) -> None: ...


@dataclass(frozen=True)
class ProviderSettings:
    kind: str
    account_ref: str
    image: str | None
    api_key: str = field(repr=False)
    api_base_url: str | None = None
    ssh_private_key: str | None = None
    environment: str | None = None
    region: str | None = None
    fallback_environment: str | None = None
    fallback_region: str | None = None
    ssh_key_name: str | None = None
    ssh_cidr: str | None = None
    ssh_key_ids: tuple[str, ...] = ()
