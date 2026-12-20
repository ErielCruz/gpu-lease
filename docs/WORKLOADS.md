# Workloads and plugins

A workload is the lease's machine-readiness adapter. It decides which provider
images and GPUs are acceptable, prepares a launched machine, and answers the
shutdown safety gate. The lease itself never installs application or client
workflow content.

## Built-in `gpu-base`

`gpu-base` is the only built-in workload and is deliberately generic:

- checks the GPU driver and required tools
- installs base OS tooling (git, curl, CA certificates, Python venv/pip), waiting
  out the first-boot dpkg lock that `unattended-upgrades` can hold
- creates an unprivileged job owner
- creates a job root and an owner-only base venv
- makes `/workspace` writable

On a root SSH login it creates the configured `worker` user. On a non-root
login the login user owns the job tree, because jobs run as that user. The venv
is always owned by the unprivileged owner and is owner-only.

The workload publishes these facts on the session:

| Fact | Meaning |
| --- | --- |
| `owner` | Effective unprivileged owner |
| `privilege` | `direct` or `runuser` |
| `venv` | Base virtual-environment path |
| `python` | Python executable inside the venv |
| `job_root` | Job workspace root |
| `layout_version` | Contract version; currently `1` |

Clients must consume these facts instead of assuming paths. Configure the
layout with `GPU_LEASE_BASE_JOB_USER`, `GPU_LEASE_BASE_JOB_ROOT`,
`GPU_LEASE_BASE_VENV`, `GPU_LEASE_BASE_VOLUME_GB`, and the per-provider
`GPU_LEASE_BASE_<PROVIDER>_IMAGE` overrides.

The built-in workload has no client vocabulary: no workflow names, shoot names,
file formats, or application policy. Those belong in a client or a separate
workload plugin.

## Plugin discovery

Additional workloads are discovered through the Python entry-point group
`gpu_lease.workloads`:

```toml
[project.entry-points."gpu_lease.workloads"]
my-workload = "my_package:build"
```

Each entry point must resolve to:

```python
def build(environ) -> Workload: ...
```

The loader adds the built-in first, then plugins. A broken plugin is logged and
skipped; a duplicate workload name keeps the first registration; the built-in
name always wins. A missing plugin never stops the control plane.

## Workload protocol

The protocol is in `gpu_lease/models.py`. A workload provides:

| Member | Purpose |
| --- | --- |
| `name` | Stable workload id used by `launch`, `adopt`, and `capacity` |
| `supported_providers` | Provider kinds this workload can run on |
| `gpu_models(provider_kind)` | Permitted GPU models for capacity filtering |
| `image_for(provider_kind)` | Base image for the provider, or `None` |
| `normalize_volume(provider_kind, requested)` | Validate/normalize storage size |
| `provision(ctx, transport)` | Prepare the machine; return the published layout facts |
| `readiness(ctx, transport)` | Cheap, idempotent health check |
| `collect_before_shutdown(ctx, force)` | Return a `SafetyDecision` for the workspace |
| `on_shutdown_complete(ctx)` | Best-effort post-deletion hook |

`provision` is called after launch or adoption and may be retried; keep it
idempotent. The current worker treats a successful `provision` as ready.
`readiness` is part of the protocol for callers that probe it; keep it cheap.

`ctx` is a `ProvisionContext` or `SessionContext`; it contains public session
facts, not provider credentials. `transport` is a `RemoteTransport` over SSH
with `run`, `run_script`, `upload`, `upload_bytes`, and `download`. Workloads
must never receive or persist provider API keys.

## Minimal plugin shape

```python
from typing import Any, Mapping

from gpu_lease.models import (
    ProvisionContext,
    RemoteTransport,
    SafetyDecision,
    SessionContext,
)


class MyWorkload:
    name = "my-workload"
    supported_providers = ("hyperstack", "runpod", "openrelay")

    def gpu_models(self, provider_kind: str) -> tuple[str, ...]: ...
    def image_for(self, provider_kind: str) -> str | None: ...
    def normalize_volume(self, provider_kind: str, requested: int | None) -> int: ...
    def provision(
        self, ctx: ProvisionContext, transport: RemoteTransport
    ) -> dict[str, Any]: ...
    def readiness(
        self, ctx: SessionContext, transport: RemoteTransport
    ) -> bool: ...
    def collect_before_shutdown(
        self, ctx: SessionContext, *, force: bool
    ) -> SafetyDecision: ...
    def on_shutdown_complete(self, ctx: SessionContext) -> None: ...


def build(environ: Mapping[str, str] | None = None) -> MyWorkload:
    return MyWorkload()
```

Start from `gpu_lease/workloads/gpu_base.py` for a complete implementation.
Return the layout facts your script actually created. If the fact shape changes,
bump `layout_version` and update clients rather than changing meanings silently.
`image_for` must return an image for each supported provider; the planner
refuses a provider with no image.

## Safety and telemetry

- `collect_before_shutdown` is the last gate before deletion. Returning
  `SafetyDecision(False, reason)` blocks automatic deletion until the workspace
  is marked safe or an operator overrides it.
- Workloads receive no provider credentials; keep provider API access in the
  lease.
- The lease's event telemetry is allowlisted and local-only. Do not put client
  content, personal data, hostnames, paths, or free-form error text into events.
- Workload-specific system packages belong in the client or plugin, not in
  `gpu-base`. The reference studio manager declares them in `studio.json` under
  `system_packages`.

See [telemetry](TELEMETRY.md) and [ownership](OWNERSHIP.md) for the boundaries.
