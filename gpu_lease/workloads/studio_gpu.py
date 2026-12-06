"""Built-in workload: a GPU machine ready to take studio jobs.

Machine readiness only — driver sanity, base tools, a job user, a job root, a
base venv, and a writable /workspace. Workflow content (ComfyUI, models, native
libraries) is installed by the client per session and is deliberately absent, so
every GPU stays lean.

This is the lease's final step after launch; the client (the studio manager)
installs the workflow environment over SSH once the session reaches ``running``.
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

# The non-Docker Ubuntu CUDA image schedules reliably on Hyperstack (see the
# manager's live-test notes); the Docker variant did not.
DEFAULT_HYPERSTACK_IMAGE = "Ubuntu Server 24.04 LTS R570 CUDA 12.8"

DEFAULT_JOB_USER = "worker"
DEFAULT_JOB_ROOT = "/opt/studio-jobs"
DEFAULT_VENV = "/opt/studio-venv"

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
# Generic tools any workflow environment needs (git to fetch sources, curl to
# download assets, a Python venv/pip to install into, exiftool to copy camera
# and lens EXIF onto denoise DNGs). Workflow-specific packages are the client's
# concern.
if command -v apt-get >/dev/null 2>&1; then
    sudo -n apt-get update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \\
        git curl ca-certificates python3-venv python3-pip libimage-exiftool-perl
fi

# --- job user and job root --------------------------------------------
# A root SSH login gets a dedicated unprivileged job user. A non-root login
# (for example Hyperstack's `ubuntu`) owns the job tree directly: on that
# provider jobs run as the login user, so a separate owner would lock it out.
if [ "$(id -u)" -eq 0 ]; then
    if ! id -u "$STUDIO_JOB_USER" >/dev/null 2>&1; then
        useradd -r -m -s /usr/sbin/nologin "$STUDIO_JOB_USER" || \\
            useradd -m -s /bin/bash "$STUDIO_JOB_USER"
    fi
    JOB_OWNER="$STUDIO_JOB_USER"
    STUDIO_PRIVILEGE="runuser"
else
    JOB_OWNER="$(id -un)"
    STUDIO_PRIVILEGE="direct"
fi
sudo -n mkdir -p "$STUDIO_JOB_ROOT"
sudo -n chown "$JOB_OWNER:$JOB_OWNER" "$STUDIO_JOB_ROOT"
sudo -n chmod 0700 "$STUDIO_JOB_ROOT"

# --- writable workspace for the connected user -------------------------
sudo -n mkdir -p /workspace
sudo -n chown "$(id -un):$(id -gn)" /workspace 2>/dev/null || true

# --- base venv; the client installs workflow environments into it ------
# Owned by the unprivileged job owner and owner-only, so the client installs and
# runs the workflow environment as that user, never as root.
if [ ! -x "$STUDIO_VENV/bin/python" ]; then
    if python3 -c 'import torch' >/dev/null 2>&1; then
        sudo -n python3 -m venv --system-site-packages "$STUDIO_VENV"
    else
        sudo -n python3 -m venv "$STUDIO_VENV"
    fi
fi
sudo -n chown -R "$JOB_OWNER":"$JOB_OWNER" "$STUDIO_VENV"
sudo -n chmod -R u+rwX,go-rwx "$STUDIO_VENV"
"$STUDIO_VENV/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'
echo "STUDIO_OWNER=$JOB_OWNER"
echo "STUDIO_PRIVILEGE=$STUDIO_PRIVILEGE"
echo "studio-gpu machine ready"
"""

READINESS = """\
command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null
if [ "$(id -u)" -eq 0 ]; then STUDIO_OWNER="$STUDIO_JOB_USER"; else STUDIO_OWNER="$(id -un)"; fi
test -d "$STUDIO_JOB_ROOT"
test -x "$STUDIO_VENV/bin/python"
runuser -u "$STUDIO_OWNER" -- test -w "$STUDIO_VENV" 2>/dev/null || test -w "$STUDIO_VENV"
runuser -u "$STUDIO_OWNER" -- test -w "$STUDIO_JOB_ROOT" 2>/dev/null || test -w "$STUDIO_JOB_ROOT"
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
class StudioGpuSettings:
    job_user: str
    job_root: str
    venv: str
    volume_gb: int
    images: Mapping[str, str | None]

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> "StudioGpuSettings":
        env = os.environ if environ is None else environ

        def pick(*names: str) -> str | None:
            for name in names:
                value = (env.get(name) or "").strip()
                if value:
                    return value
            return None

        job_user = (env.get("GPU_LEASE_STUDIO_JOB_USER") or DEFAULT_JOB_USER).strip()
        if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", job_user):
            raise ValueError(
                "GPU_LEASE_STUDIO_JOB_USER must be a lower-case Unix user name"
            )
        if job_user in {"root", "0"}:
            raise ValueError("GPU_LEASE_STUDIO_JOB_USER must not be root")
        job_root = (env.get("GPU_LEASE_STUDIO_JOB_ROOT") or DEFAULT_JOB_ROOT).strip()
        venv = (env.get("GPU_LEASE_STUDIO_VENV") or DEFAULT_VENV).strip()
        for label, value in (
            ("GPU_LEASE_STUDIO_JOB_ROOT", job_root),
            ("GPU_LEASE_STUDIO_VENV", venv),
        ):
            path = PurePosixPath(value)
            if not path.is_absolute() or ".." in path.parts or value.rstrip("/") in {"", "/"}:
                raise ValueError(f"{label} must be a non-root absolute path")
        try:
            volume_gb = int(env.get("GPU_LEASE_STUDIO_VOLUME_GB") or HYPERSTACK_ROOT_DISK_GB)
        except ValueError as exc:
            raise ValueError("GPU_LEASE_STUDIO_VOLUME_GB must be an integer") from exc
        if not 10 <= volume_gb <= 10_000:
            raise ValueError("GPU_LEASE_STUDIO_VOLUME_GB must be between 10 and 10000")

        return cls(
            job_user=job_user,
            job_root=job_root,
            venv=venv,
            volume_gb=volume_gb,
            images={
                "hyperstack": pick(
                    "GPU_LEASE_STUDIO_HYPERSTACK_IMAGE", "STUDIO_HYPERSTACK_IMAGE"
                )
                or DEFAULT_HYPERSTACK_IMAGE,
                "runpod": pick("GPU_LEASE_STUDIO_RUNPOD_IMAGE", "STUDIO_RUNPOD_IMAGE"),
                "openrelay": pick(
                    "GPU_LEASE_STUDIO_OPENRELAY_IMAGE", "STUDIO_OPENRELAY_IMAGE"
                ),
            },
        )


class StudioGpuWorkload:
    """Make a GPU machine ready to take jobs; install nothing studio-specific."""

    supported_providers = ("hyperstack", "runpod", "openrelay")

    def __init__(self, settings: StudioGpuSettings) -> None:
        self.settings = settings

    @property
    def name(self) -> str:
        return "studio-gpu"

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
            "STUDIO_JOB_USER": self.settings.job_user,
            "STUDIO_JOB_ROOT": self.settings.job_root,
            "STUDIO_VENV": self.settings.venv,
        }

    def provision(
        self, ctx: ProvisionContext, transport: RemoteTransport
    ) -> dict[str, Any]:
        result = require_ok(
            transport.run_script(BOOTSTRAP, timeout=900, env=self._env()),
            action="studio GPU machine readiness",
        )
        owner = _marker(result.stdout, "STUDIO_OWNER")
        privilege = _marker(result.stdout, "STUDIO_PRIVILEGE")
        if not owner or privilege not in {"direct", "runuser"}:
            raise ValueError(
                "studio-gpu bootstrap did not report the effective owner/privilege"
            )
        return {
            "kind": "studio-gpu",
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


def build(environ: Mapping[str, str] | None = None) -> StudioGpuWorkload:
    return StudioGpuWorkload(StudioGpuSettings.from_environment(environ))
