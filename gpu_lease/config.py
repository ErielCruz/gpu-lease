"""Environment-backed configuration for one GPU Lease installation."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from gpu_lease.models import ProviderSettings
from gpu_lease.providers.base import provider_enabled
from gpu_lease.providers.hyperstack import HyperstackProvider
from gpu_lease.providers.openrelay import OpenRelayProvider
from gpu_lease.providers.runpod import RunpodProvider

DEFAULT_HYPERSTACK_IMAGE = "Ubuntu Server 24.04 LTS R570 CUDA 12.8 with Docker"
DEFAULT_TTL_MINUTES = 180
DEFAULT_PROVISION_TIMEOUT_SECONDS = 600
DEFAULT_EVENT_RETENTION_DAYS = 180
DEFAULT_MAX_SESSIONS = 2
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8090


@dataclass(frozen=True)
class Settings:
    data_root: Path
    database_path: Path
    bind_host: str
    port: int
    api_token: str = field(repr=False)
    max_sessions: int
    default_ttl_minutes: int
    worker_interval_seconds: float
    ssh_private_key: Path | None
    ssh_known_hosts: Path
    providers: Mapping[str, ProviderSettings] = field(repr=False)
    cors_origins: tuple[str, ...] = ()
    enable_docs: bool = False
    log_level: str = "INFO"
    ttl_force: bool = False
    event_retention_days: int = DEFAULT_EVENT_RETENTION_DAYS
    provision_timeout_seconds: int = DEFAULT_PROVISION_TIMEOUT_SECONDS

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        home = Path(env.get("HOME", str(Path.home()))).expanduser()
        data_root = _path(
            env.get("GPU_LEASE_DATA_ROOT"),
            home / "gpu-lease-data",
            relative_to=home,
        )
        database_path = _path(
            env.get("GPU_LEASE_DATABASE_PATH"),
            data_root / "gpu-lease.sqlite3",
            relative_to=data_root,
        )
        bind_host = env.get("GPU_LEASE_BIND_HOST", DEFAULT_BIND).strip() or DEFAULT_BIND
        _validate_bind_host(bind_host, env)
        port = _int(env.get("GPU_LEASE_PORT"), DEFAULT_PORT, lower=1, upper=65535)
        api_token = env.get("GPU_LEASE_API_TOKEN", "").strip()
        max_sessions = _int(
            env.get("GPU_LEASE_MAX_SESSIONS"), DEFAULT_MAX_SESSIONS, lower=1, upper=16
        )
        ttl = _int(
            env.get("GPU_LEASE_DEFAULT_TTL_MINUTES"),
            DEFAULT_TTL_MINUTES,
            lower=15,
            upper=1440,
        )
        interval = _float(env.get("GPU_LEASE_WORKER_INTERVAL_SECONDS"), 2.0, lower=0.2, upper=60.0)
        known_hosts = _path(
            env.get("GPU_LEASE_KNOWN_HOSTS"),
            data_root / "known_hosts",
            relative_to=data_root,
        )
        default_ssh_key = _path(
            env.get("GPU_LEASE_SSH_PRIVATE_KEY"),
            home / ".ssh" / "id_ed25519_hyperstack",
            relative_to=home,
        )

        providers: dict[str, ProviderSettings] = {}
        if provider_enabled("openrelay") and env.get("OPENRELAY_API_KEY"):
            providers["openrelay"] = ProviderSettings(
                kind="openrelay",
                account_ref=env.get("GPU_LEASE_OPENRELAY_ACCOUNT_REF", "default"),
                image=env.get("GPU_LEASE_OPENRELAY_IMAGE"),
                api_key=env["OPENRELAY_API_KEY"],
                api_base_url=env.get("GPU_LEASE_OPENRELAY_API_BASE_URL"),
                ssh_private_key=env.get("GPU_LEASE_OPENRELAY_SSH_PRIVATE_KEY"),
                ssh_key_ids=tuple(
                    item.strip()
                    for item in env.get("GPU_LEASE_OPENRELAY_SSH_KEY_IDS", "").split(",")
                    if item.strip()
                ),
            )
        if provider_enabled("runpod") and env.get("RUNPOD_API_KEY"):
            providers["runpod"] = ProviderSettings(
                kind="runpod",
                account_ref=env.get("GPU_LEASE_RUNPOD_ACCOUNT_REF", "default"),
                image=env.get("GPU_LEASE_RUNPOD_IMAGE"),
                api_key=env["RUNPOD_API_KEY"],
                api_base_url=env.get("GPU_LEASE_RUNPOD_API_BASE_URL"),
                ssh_private_key=env.get("GPU_LEASE_RUNPOD_SSH_PRIVATE_KEY"),
            )
        if provider_enabled("hyperstack") and env.get("HYPERSTACK_API_KEY"):
            providers["hyperstack"] = ProviderSettings(
                kind="hyperstack",
                account_ref=env.get("GPU_LEASE_HYPERSTACK_ACCOUNT_REF", "default"),
                image=env.get("GPU_LEASE_HYPERSTACK_IMAGE")
                or DEFAULT_HYPERSTACK_IMAGE,
                api_key=env["HYPERSTACK_API_KEY"],
                api_base_url=env.get("GPU_LEASE_HYPERSTACK_API_BASE_URL"),
                ssh_private_key=env.get("GPU_LEASE_HYPERSTACK_SSH_PRIVATE_KEY"),
                environment=env.get("GPU_LEASE_HYPERSTACK_ENVIRONMENT"),
                region=env.get("GPU_LEASE_HYPERSTACK_REGION") or "NORWAY-1",
                fallback_environment=env.get(
                    "GPU_LEASE_HYPERSTACK_FALLBACK_ENVIRONMENT"
                ),
                fallback_region=env.get("GPU_LEASE_HYPERSTACK_FALLBACK_REGION")
                or "CANADA-1",
                ssh_key_name=env.get("GPU_LEASE_HYPERSTACK_SSH_KEY_NAME"),
                ssh_cidr=env.get("GPU_LEASE_HYPERSTACK_SSH_CIDR"),
            )

        cors = tuple(
            item.strip()
            for item in env.get("GPU_LEASE_CORS_ORIGINS", "").split(",")
            if item.strip()
        )
        return cls(
            data_root=data_root,
            database_path=database_path,
            bind_host=bind_host,
            port=port,
            api_token=api_token,
            max_sessions=max_sessions,
            default_ttl_minutes=ttl,
            worker_interval_seconds=interval,
            ssh_private_key=default_ssh_key if default_ssh_key.is_file() else None,
            ssh_known_hosts=known_hosts,
            providers=providers,
            cors_origins=cors,
            enable_docs=_bool(env.get("GPU_LEASE_ENABLE_DOCS")),
            log_level=env.get("GPU_LEASE_LOG_LEVEL", "INFO").upper(),
            ttl_force=_bool(env.get("GPU_LEASE_TTL_FORCE")),
            event_retention_days=_int(
                env.get("GPU_LEASE_EVENT_RETENTION_DAYS"),
                DEFAULT_EVENT_RETENTION_DAYS,
                lower=0,
                upper=3650,
            ),
            provision_timeout_seconds=_int(
                env.get("GPU_LEASE_PROVISION_TIMEOUT_SECONDS"),
                DEFAULT_PROVISION_TIMEOUT_SECONDS,
                lower=60,
                upper=3600,
            ),
        )

    def provider_connectors(self, *, transport=None) -> dict[str, object]:
        """Build only configured connectors. Never return credentials."""
        result: dict[str, object] = {}
        for kind, settings in self.providers.items():
            if kind == "openrelay":
                options = {
                    "api_key": settings.api_key,
                    "ssh_key_ids": settings.ssh_key_ids,
                }
                if settings.api_base_url:
                    options["base_url"] = settings.api_base_url
                if transport is not None:
                    options["transport"] = transport
                result[kind] = OpenRelayProvider(**options)
            elif kind == "runpod":
                options = {"api_key": settings.api_key}
                if settings.api_base_url:
                    options["base_url"] = settings.api_base_url
                if transport is not None:
                    options["transport"] = transport
                result[kind] = RunpodProvider(**options)
            elif kind == "hyperstack":
                options = {
                    "api_key": settings.api_key,
                    "environment": settings.environment,
                    "region": settings.region,
                    "fallback_environment": settings.fallback_environment,
                    "fallback_region": settings.fallback_region,
                    "ssh_key_name": settings.ssh_key_name,
                    "ssh_cidr": settings.ssh_cidr,
                    "image": settings.image,
                }
                if settings.api_base_url:
                    options["base_url"] = settings.api_base_url
                if transport is not None:
                    options["transport"] = transport
                result[kind] = HyperstackProvider(**options)
        return result

    def ssh_key_for(self, provider_kind: str) -> Path | None:
        provider = self.providers.get(provider_kind)
        if provider is not None and provider.ssh_private_key:
            return Path(provider.ssh_private_key).expanduser()
        return self.ssh_private_key


def _bool(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _path(raw: str | None, default: Path, *, relative_to: Path) -> Path:
    if not raw:
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else relative_to / path


def _int(raw: str | None, default: int, *, lower: int, upper: int) -> int:
    try:
        value = int(raw) if raw is not None and raw != "" else default
    except (TypeError, ValueError):
        value = default
    if not lower <= value <= upper:
        raise ValueError(f"value must be between {lower} and {upper}")
    return value


def _float(raw: str | None, default: float, *, lower: float, upper: float) -> float:
    try:
        value = float(raw) if raw is not None and raw != "" else default
    except (TypeError, ValueError):
        value = default
    if not lower <= value <= upper:
        raise ValueError(f"value must be between {lower} and {upper}")
    return value


def _validate_bind_host(value: str, env: Mapping[str, str]) -> None:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise ValueError("GPU_LEASE_BIND_HOST must be an IP address") from exc
    if address.is_unspecified:
        if env.get("GPU_LEASE_ALLOW_ANY_BIND") == "1":
            return
        raise ValueError("GPU_LEASE_BIND_HOST must not be 0.0.0.0 or ::")
    if address.is_loopback:
        return
    if address.version == 4 and address in ipaddress.ip_network("100.64.0.0/10"):
        return
    if address.version == 6 and address in ipaddress.ip_network("fd7a:115c:a1e0::/48"):
        return
    raise ValueError("GPU_LEASE_BIND_HOST must be loopback or a Tailscale address")
