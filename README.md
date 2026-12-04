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
`gpu-lease-apps`.

## Status

The v1 control plane is implemented and live-verified on Hyperstack. Historical
design and acceptance records are kept in the private archive repository, not in
this public control-plane repository.

## Language

Python 3.12. The HTTP edge is FastAPI + Pydantic; the worker is plain Python and
SQLite.

## Quick start

```sh
python3 -m virtualenv .venv
.venv/bin/pip install -e '.[test]'

cp .env.example .env
# Edit .env, then load it in your shell:
set -a; . ./.env; set +a

# Read-only capacity probe for an installed workload.
.venv/bin/gpu-lease capacity --workload <workload-id>

# Run API + worker.
.venv/bin/gpu-lease serve
```

The API is at `http://127.0.0.1:8090`. It requires
`Authorization: Bearer $GPU_LEASE_API_TOKEN`. OpenAPI is disabled by default;
set `GPU_LEASE_ENABLE_DOCS=1` to expose `/docs` and `/openapi.json` on a trusted
network.

## Workload plugins

GPU Lease discovers workloads through the `gpu_lease.workloads` entry-point
group. A plugin provides:

```python
def build(environ) -> Workload: ...
```

The returned workload exposes `name`, GPU/image/volume policy, `provision`,
`readiness`, and the shutdown safety gate. A broken plugin is logged and
skipped; a missing plugin does not stop the control plane.

Install the desktop and app packages in the same environment as GPU Lease:

```sh
pip install -e ../desktop-provision
pip install -e ../gpu-lease-apps
gpu-lease capacity --workload <workload-id>
```

## Container build

The control-plane image installs the desktop and app plugin wheels:

```sh
./scripts/build-image.sh
```

The script builds `desktop-provision` and `gpu-lease-apps` from sibling
checkouts, then builds `gpu-lease:local`. The wheels are build artifacts and are
not committed.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | liveness, no auth |
| GET | `/v1/providers` | configured providers, no secrets |
| GET | `/v1/capacity` | cheapest-first offers |
| POST | `/v1/sessions` | reserve and launch |
| GET | `/v1/sessions` | list sessions |
| GET | `/v1/sessions/{id}` | session + shutdown + events |
| POST | `/v1/sessions/{id}/mark-safe` | workspace safe to delete |
| POST | `/v1/sessions/{id}/shutdown` | request shutdown; `force` is explicit |
| GET | `/v1/sessions/{id}/shutdown` | shutdown state |
| POST | `/v1/sessions/{id}/shutdown/cancel` | cancel before deletion |
| POST | `/v1/sessions/{id}/shutdown/resolve` | resolve a `cleanup_uncertain` shutdown |
| POST | `/v1/sessions/{id}/reconcile` | requeue a create reconciliation |
| POST | `/v1/sessions/{id}/resolve-create` | select or release an unbound create |
| POST | `/v1/sessions/{id}/abandon` | release a session with no remote resource |
| GET | `/v1/events` | durable event log |

## Client boundary

This service is AGPL-3.0. The proprietary studio manager must not import
`gpu_lease` or run it in-process. It talks to the HTTP API only. Keep the two in
separate processes and separate source trees; see the manager's
`docs/LICENSING-BOUNDARY.md`.

## License

AGPL-3.0-only. See [LICENSE](LICENSE).

Because the service is offered over a network, users interacting with it are
entitled to the Corresponding Source, including your modifications.
