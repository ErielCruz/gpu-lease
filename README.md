# GPU Lease

A small, single-owner control plane for short-lived GPU sessions.

GPU Lease owns the machine lifecycle:

- provider credentials and SSH keys;
- capacity and cheapest-first GPU selection;
- reservations and the global session cap;
- launch and uncertain-create reconciliation;
- SSH host-key pinning;
- workload provisioning and readiness hooks;
- fail-closed shutdown with storage inventory and absence confirmation;
- TTL expiry and session termination.

It does **not** own desktops or applications. A desktop (X11, Sunshine,
Tailscale) belongs in `desktop-provision`; app install/launch recipes belong in
`desktop-app-recipes`.

## Features

- Provider adapters for Hyperstack, Runpod and OpenRelay; configure only the
  providers you use. Capacity queries filter available, supported GPUs and
  sort comparable offers by price.
- The current GPU allowlist is Hyperstack RTX A4000 (NORWAY-1) and RTX A6000
  (CANADA-1), Runpod RTX 2000 Ada, RTX 4000 Ada and L4, and OpenRelay L4.
  Availability and prices depend on the provider; other models are not supported.
- Session reservation, configurable concurrency cap, idempotent launch
  intents, resource adoption, and reconciliation of uncertain creates.
- SSH host-key enrollment and pinning, workload provisioning and readiness
  checks; the built-in `studio-gpu` prepares a GPU job machine. Additional
  trusted workload packages can register via Python entry points.
- Renewable time-limited leases, persistent session state and events in SQLite,
  restart recovery, and a worker lock for one worker per data directory.
- Explicit workspace safety checks, storage inventory and confirmation,
  shutdown cancellation, provider deletion and absence checks. TTL expiry
  uses the same safety gate unless explicitly configured otherwise.
- CLI and bearer-token HTTP API, health endpoint, optional OpenAPI docs and
  configurable CORS. Bind defaults to loopback; a Tailscale address is also
  supported.

These features have different provider coverage and operational limits; see
[setup](docs/SETUP.md) and lifecycle notes below. Provider-side billing and
remaining resources should always be checked after a test.

## Status

The v1 control plane is implemented and live-verified on Hyperstack. Historical
design and acceptance records are kept in the private archive repository, not in
this public control-plane repository.

## Language

Python 3.12. The HTTP edge is FastAPI + Pydantic; the worker is plain Python and
SQLite.

## Quick start

See the [installation and provider setup guide](docs/SETUP.md) for a fresh
clone, Hyperstack and Runpod prerequisites, and a first session. Python 3.12,
OpenSSH and network access to the selected provider are required. The built-in
`studio-gpu` workload needs no sibling repositories.

The API defaults to `http://127.0.0.1:8090` and requires
`Authorization: Bearer $GPU_LEASE_API_TOKEN`. OpenAPI is disabled by default;
set `GPU_LEASE_ENABLE_DOCS=1` to expose `/docs` on a trusted network.

## Workloads

GPU Lease ships one built-in workload, **`studio-gpu`**, the final machine
readiness step for a studio job machine (driver sanity, base tools, a job user,
a job root, a base venv, `/workspace`) — nothing studio-specific. On a root SSH
login it creates the dedicated `worker` user; on a non-root login (Hyperstack's
`ubuntu`) the job tree is owned by the login user, because jobs run as that user.
The venv is owned by that unprivileged owner and is owner-only, so the client
installs and runs the workflow environment as the owner, never as root. The
workload reports the effective `owner`, `privilege` (`direct` or `runuser`),
`venv`, `python`, `job_root`, and a `layout_version` on the session, and the
client consumes those instead of choosing its own paths.

Additional workloads are discovered through the `gpu_lease.workloads`
entry-point group. A plugin provides:

```python
def build(environ) -> Workload: ...
```

The returned workload exposes `name`, GPU/image/volume policy, `provision`,
`readiness`, and the shutdown safety gate. A broken plugin is logged and
skipped; a missing plugin does not stop the control plane.

To add the optional desktop and app workloads, obtain those separate projects and install them in the same environment:

```sh
pip install -e ../desktop-provision
pip install -e ../desktop-app-recipes
gpu-lease capacity --workload <workload-id>
```

## Container build

Anyone with access to the repository can build the standalone image locally;
the GitHub container package is not required:

```sh
git clone https://github.com/ErielCruz/gpu-lease.git
cd gpu-lease
docker build -t gpu-lease .
```

Optional plugin wheels placed in `wheels/` before the build are installed too. The
`scripts/build-wheels.sh` helper assumes sibling `desktop-provision` and
`desktop-app-recipes` checkouts; they are not required for `studio-gpu`.
Mount persistent data and the SSH key into the container, supply an environment
file, and publish port 8090 only on a trusted interface. The container runs as
root unless the operator supplies `--user`; mounted files must be accessible to
that user. The included systemd unit is an example and must be customized.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | liveness, no auth |
| GET | `/v1/providers` | configured providers, no secrets |
| GET | `/v1/capacity` | cheapest-first offers |
| POST | `/v1/sessions` | reserve and launch |
| POST | `/v1/sessions/adopt` | bind an operator-created remote resource |
| GET | `/v1/sessions` | list sessions |
| GET | `/v1/sessions/{id}` | session + ssh facts + shutdown + events |
| POST | `/v1/sessions/{id}/renew` | slide the lease window (client keepalive) |
| POST | `/v1/sessions/{id}/mark-safe` | workspace safe to delete |
| POST | `/v1/sessions/{id}/shutdown` | request shutdown; `force` is explicit |
| GET | `/v1/sessions/{id}/shutdown` | shutdown state |
| POST | `/v1/sessions/{id}/shutdown/cancel` | cancel before deletion |
| POST | `/v1/sessions/{id}/shutdown/confirm-inventory` | accept the storage inventory of a blocked shutdown |
| POST | `/v1/sessions/{id}/shutdown/resolve` | resolve a `cleanup_uncertain` shutdown |
| POST | `/v1/sessions/{id}/reconcile` | requeue a create reconciliation |
| POST | `/v1/sessions/{id}/resolve-create` | select or release an unbound create |
| POST | `/v1/sessions/{id}/abandon` | release a session with no remote resource |
| GET | `/v1/events` | durable event log; `after_id` cursor for polling clients |

## Lifecycle notes

- The lease window is enforced by this service: it starts when the session
  becomes ready, slides forward on `/renew`, and auto-releases through the
  fail-closed shutdown when renewals stop — even if the client is gone.
- Clients follow state changes by polling `GET /v1/events?after_id=`: events
  are durable and replay what a disconnected client missed.

- Replaying a launch `intent_id` returns the same session while it is live.
  Replaying the intent of a failed or deleted session returns `409`: issue a
  new `intent_id`.
- TTL expiry requests a shutdown; the workspace safety gate still applies
  unless `GPU_LEASE_TTL_FORCE=1` is set. The TTL window is a usage window: the
  clock starts when the session becomes ready, so queue and provisioning time
  do not consume it. A session that never becomes ready expires from the moment
  its provider resource was bound, and reservations that never bound a provider
  resource are abandoned at TTL so a stuck launch cannot hold a session slot
  forever.
- A shutdown blocked on an empty or partial storage inventory stays in
  `collecting` until the provider reports a complete inventory or the owner
  calls `shutdown/confirm-inventory`. `force` never bypasses the inventory
  gate; it only bypasses the workspace safety gate.

## Client boundary

This service is AGPL-3.0. The proprietary studio manager must not import
`gpu_lease` or run it in-process. It talks to the HTTP API only. Keep the two in
separate processes and separate source trees; see the manager's
`docs/LICENSING-BOUNDARY.md`. What each side owns is defined in
[docs/OWNERSHIP.md](docs/OWNERSHIP.md); contributions are governed by
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

AGPL-3.0-only. See [LICENSE](LICENSE).

Because the service is offered over a network, users interacting with it are
entitled to the Corresponding Source, including your modifications.
