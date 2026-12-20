"""Built-in workload: a GPU machine ready to take generic jobs.

Machine readiness only — driver sanity, base tools, an unprivileged job owner, a
job root, a base venv, and a writable ``/workspace``. Workflow content
(applications, models, native libraries) is installed by the client per session
and is deliberately absent, so every GPU stays lean.

This is the lease's final step after launch; the client installs its workflow
environment over SSH once the session reaches ``running``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Mapping

from gpu_lease.models import (
    ProvisionContext,
    RemoteTransport,
    SafetyDecision,
    SessionContext,
)
from gpu_lease.providers.base import permitted_gpu_models
from gpu_lease.workloads.base import require_ok

# The two current Hyperstack flavors include this root disk, and the adapter
# refuses a launch whose requested volume does not match the flavor.
HYPERSTACK_ROOT_DISK_GB = 100

# The non-Docker Ubuntu CUDA image is the known-good Hyperstack base; the
# Docker variant did not schedule reliably in testing.
DEFAULT_HYPERSTACK_IMAGE = "Ubuntu Server 24.04 LTS R570 CUDA 12.8"

DEFAULT_JOB_USER = "worker"
DEFAULT_JOB_ROOT = "/srv/gpu/jobs"
DEFAULT_VENV = "/srv/gpu/venv"

BOOTSTRAP = """\
# --- GPU driver sanity -------------------------------------------------
if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "nvidia-smi is missing; the GPU driver is not ready" >&2
    exit 1
fi
nvidia-smi >/dev/null
for tool in bash tar sha256sum free setsid runuser python3; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "required tool is missing: $tool" >&2
        exit 1
    fi
done

# --- base packages ----------------------------------------------------
# Generic tools a workflow environment is likely to need (git to fetch sources,
# curl to download assets, a Python venv/pip to install into). Workflow-specific
# packages are the client's concern.
#
# Fresh cloud images often start unattended-upgrades before the first SSH, and
# that process can hold the dpkg frontend lock for a minute or two. A single
# apt-get call used to fail provisioning with "Could not get lock"; wait for the
# lock instead of treating it as a permanent machine failure.
if command -v apt-get >/dev/null 2>&1; then
    apt_get() {
        local output
        for attempt in 1 2 3 4 5 6; do
            if output=$(sudo -n env DEBIAN_FRONTEND=noninteractive apt-get "$@" 2>&1); then
                return 0
            fi
            case "$output" in
                *"Could not get lock"*|*"Unable to acquire the dpkg frontend lock"*|*"is another process using it"*)
                    sleep 10
                    ;;
                *)
                    printf '%s\\n' "$output" >&2
                    return 1
                    ;;
            esac
        done
        printf '%s\\n' "apt-get is still waiting for the package lock" >&2
        return 1
    }
    apt_get update -qq
    apt_get install -y -qq git curl ca-certificates python3-venv python3-pip
fi

# --- job owner and job root -------------------------------------------
# A root SSH login gets a dedicated unprivileged job user. A non-root login
# (for example a provider's default user) owns the job tree directly: on that
# provider jobs run as the login user, so a separate owner would lock it out.
if [ "$(id -u)" -eq 0 ]; then
    if ! id -u "$BASE_JOB_USER" >/dev/null 2>&1; then
        useradd -r -m -s /usr/sbin/nologin "$BASE_JOB_USER" || \\
            useradd -m -s /bin/bash "$BASE_JOB_USER"
    fi
    JOB_OWNER="$BASE_JOB_USER"
    GPU_LEASE_PRIVILEGE="runuser"
else
    JOB_OWNER="$(id -un)"
    GPU_LEASE_PRIVILEGE="direct"
fi
sudo -n mkdir -p "$BASE_JOB_ROOT"
sudo -n chown "$JOB_OWNER:$JOB_OWNER" "$BASE_JOB_ROOT"
sudo -n chmod 0700 "$BASE_JOB_ROOT"

# --- writable workspace for the connected user -------------------------
sudo -n mkdir -p /workspace
sudo -n chown "$(id -un):$(id -gn)" /workspace 2>/dev/null || true

# --- base venv; the client installs workflow environments into it ------
# Owned by the unprivileged job owner and owner-only, so the client installs and
# runs the workflow environment as that user, never as root.
if [ ! -x "$BASE_VENV/bin/python" ]; then
    if python3 -c 'import torch' >/dev/null 2>&1; then
        sudo -n python3 -m venv --system-site-packages "$BASE_VENV"
    else
        sudo -n python3 -m venv "$BASE_VENV"
    fi
fi
sudo -n chown -R "$JOB_OWNER":"$JOB_OWNER" "$BASE_VENV"
sudo -n chmod -R u+rwX,go-rwx "$BASE_VENV"
"$BASE_VENV/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'
echo "GPU_LEASE_OWNER=$JOB_OWNER"
echo "GPU_LEASE_PRIVILEGE=$GPU_LEASE_PRIVILEGE"
echo "gpu-base machine ready"
"""

READINESS = """\
command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null
if [ "$(id -u)" -eq 0 ]; then GPU_LEASE_OWNER="$BASE_JOB_USER"; else GPU_LEASE_OWNER="$(id -un)"; fi
test -d "$BASE_JOB_ROOT"
test -x "$BASE_VENV/bin/python"
runuser -u "$GPU_LEASE_OWNER" -- test -w "$BASE_VENV" 2>/dev/null || test -w "$BASE_VENV"
runuser -u "$GPU_LEASE_OWNER" -- test -w "$BASE_JOB_ROOT" 2>/dev/null || test -w "$BASE_JOB_ROOT"
"""


def _marker(stdout: str, key: str) -> str:
    """Return the value of a ``KEY=value`` line the bootstrap printed."""
    prefix = f"{key}="
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped[len(prefix):].strip()
    return ""


@dataclass(frozen=True)
class GpuBaseSettings:
    job_user: str
    job_root: str
    venv: str
    volume_gb: int
    images: Mapping[str, str | None]

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> "GpuBaseSettings":
        env = os.environ if environ is None else environ

        def pick(*names: str) -> str | None:
            for name in names:
                value = (env.get(name) or "").strip()
                if value:
                    return value
            return None

        job_user = (pick("GPU_LEASE_BASE_JOB_USER") or DEFAULT_JOB_USER).strip()
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", job_user):
            raise ValueError(
                "GPU_LEASE_BASE_JOB_USER must be a lower-case Unix user name"
            )
        if job_user in {"root", "0"}:
            raise ValueError("GPU_LEASE_BASE_JOB_USER must not be root")
        job_root = (pick("GPU_LEASE_BASE_JOB_ROOT") or DEFAULT_JOB_ROOT).strip()
        venv = (pick("GPU_LEASE_BASE_VENV") or DEFAULT_VENV).strip()
        for label, value in (
            ("GPU_LEASE_BASE_JOB_ROOT", job_root),
            ("GPU_LEASE_BASE_VENV", venv),
        ):
            path = PurePosixPath(value)
            if not path.is_absolute() or ".." in path.parts or value.rstrip("/") in {"", "/"}:
                raise ValueError(f"{label} must be a non-root absolute path")
        volume_raw = pick("GPU_LEASE_BASE_VOLUME_GB")
        try:
            volume_gb = int(volume_raw or HYPERSTACK_ROOT_DISK_GB)
        except ValueError as exc:
            raise ValueError("GPU_LEASE_BASE_VOLUME_GB must be an integer") from exc
        if not 10 <= volume_gb <= 10_000:
            raise ValueError("GPU_LEASE_BASE_VOLUME_GB must be between 10 and 10000")

        return cls(
            job_user=job_user,
            job_root=job_root,
            venv=venv,
            volume_gb=volume_gb,
            images={
                "hyperstack": pick("GPU_LEASE_BASE_HYPERSTACK_IMAGE")
                or DEFAULT_HYPERSTACK_IMAGE,
                "runpod": pick("GPU_LEASE_BASE_RUNPOD_IMAGE"),
                "openrelay": pick("GPU_LEASE_BASE_OPENRELAY_IMAGE"),
            },
        )


class GpuBaseWorkload:
    """Make a GPU machine ready to take jobs; install nothing workflow-specific."""

    supported_providers = ("hyperstack", "runpod", "openrelay")

    def __init__(self, settings: GpuBaseSettings) -> None:
        self.settings = settings

    @property
    def name(self) -> str:
        return "gpu-base"

    def gpu_models(self, provider_kind: str) -> tuple[str, ...]:
        return permitted_gpu_models(provider_kind)

    def image_for(self, provider_kind: str) -> str | None:
        return self.settings.images.get(provider_kind)

    def normalize_volume(self, provider_kind: str, requested: int | None) -> int:
        if provider_kind == "hyperstack":
            if requested is not None and requested != HYPERSTACK_ROOT_DISK_GB:
                raise ValueError(
                    "Hyperstack flavors include a fixed "
                    f"{HYPERSTACK_ROOT_DISK_GB} GB root disk; leave volume_gb unset"
                )
            return HYPERSTACK_ROOT_DISK_GB
        if requested is None:
            return self.settings.volume_gb
        if not 10 <= requested <= 10_000:
            raise ValueError("volume_gb must be between 10 and 10000")
        return requested

    def _env(self) -> dict[str, str]:
        return {
            "BASE_JOB_USER": self.settings.job_user,
            "BASE_JOB_ROOT": self.settings.job_root,
            "BASE_VENV": self.settings.venv,
        }

    def provision(
        self, ctx: ProvisionContext, transport: RemoteTransport
    ) -> dict[str, Any]:
        result = require_ok(
            transport.run_script(BOOTSTRAP, timeout=900, env=self._env()),
            action="GPU machine readiness",
        )
        owner = _marker(result.stdout, "GPU_LEASE_OWNER")
        privilege = _marker(result.stdout, "GPU_LEASE_PRIVILEGE")
        if not owner or privilege not in {"direct", "runuser"}:
            raise ValueError(
                "gpu-base bootstrap did not report the effective owner/privilege"
            )
        return {
            "kind": "gpu-base",
            "owner": owner,
            "venv": self.settings.venv,
            "python": f"{self.settings.venv}/bin/python",
            "job_root": self.settings.job_root,
            "privilege": privilege,
            "layout_version": 1,
        }

    def readiness(self, ctx: SessionContext, transport: RemoteTransport) -> bool:
        result = transport.run_script(READINESS, timeout=60, env=self._env())
        return result.returncode == 0

    def collect_before_shutdown(
        self, ctx: SessionContext, *, force: bool
    ) -> SafetyDecision:
        """Job workspaces on this machine are scratch.

        Durable outputs are collected and verified by the client before it
        requests release, and the lease window only lapses when the client has
        stopped renewing. Destroying the workspace is therefore always safe
        from this workload's point of view — that is what makes unattended
        auto-release possible. The client remains the collection authority.
        """
        if ctx.safe_to_delete_at:
            note = ctx.safe_to_delete_note or "client confirmed"
            return SafetyDecision(True, f"marked safe: {note}")
        return SafetyDecision(
            True, "job workspaces are scratch; outputs are collected by the client"
        )

    def on_shutdown_complete(self, ctx: SessionContext) -> None:
        return None


def build(environ: Mapping[str, str] | None = None) -> GpuBaseWorkload:
    return GpuBaseWorkload(GpuBaseSettings.from_environment(environ))
