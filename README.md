# GPU Lease

A small, single-owner control plane for short-lived GPU machines.

GPU Lease turns provider credentials and capacity into ready-to-use machines.
It does **not** run your code, schedule jobs, or decide what a machine is for.
When a session is `running`, the client receives SSH facts and the machine is
theirs for the lease window. The client installs and runs whatever its workflow
needs over that connection.

It does not own desktops, applications, or client content. Those belong in a
client or workload plugin.

## Features

- Provider adapters for Hyperstack, Runpod, and OpenRelay; configure only the
  providers you use. Offers are filtered, sorted cheapest-first. Supported
  models: Hyperstack RTX A4000/A6000 (discovered in any account environment
  whose region offers the flavor with stock), Runpod RTX 2000 Ada/RTX 4000
  Ada/L4, OpenRelay L4; `gpu-lease capacity` shows current stock and prices.
- Session reservation, configurable concurrency cap, idempotent launch intents,
  adoption of operator-created resources, and create reconciliation.
- SSH host-key enrollment and pinning; generic machine readiness through the
  built-in `gpu-base` workload and optional trusted plugins.
- Renewable time-limited leases (the client renews while active; the window is a
  fail-closed backstop), durable SQLite state, restart recovery, and a worker
  lock for one worker per data directory.
- Fail-closed shutdown with workspace safety, storage inventory, deletion
  evidence, and absence confirmation.
- Local lifecycle telemetry with structured, allowlisted data and retention.
- A bounded boot watchdog: a machine that never publishes SSH, or whose
  provider reports a terminal state, is released with a recorded reason. A
  terminal pre-SSH failure is retried on the same candidate up to 3 boots
  before the cheapest-first plan moves to the next GPU.
- CLI and bearer-token HTTP API; OpenAPI docs and CORS are opt-in. Bind defaults
  to loopback; any private interface works, and Tailscale is optional.
- A separate stdio MCP server for AI clients, a thin HTTP client that never
  holds provider credentials.

Provider coverage, prices, and limits vary. Always check the provider console
after a test.

## Status

The V1 control plane is implemented and live-verified on Hyperstack and Runpod,
including the native pipeline path. OpenRelay is implemented but not yet
live-verified here.

## Language

Python 3.12. HTTP edge: FastAPI + Pydantic. Worker: plain Python and SQLite.

## Documentation

- [Installation and provider setup](docs/SETUP.md)
- [Client quickstart](docs/CLIENT-QUICKSTART.md)
- [MCP for AI clients](docs/MCP.md)
- [Upgrading and database schema V1](docs/UPGRADING.md)
- [Workloads and the plugin protocol](docs/WORKLOADS.md)
- [Telemetry, retention, and privacy](docs/TELEMETRY.md)
- [Ownership and the client boundary](docs/OWNERSHIP.md)
- [Security policy](SECURITY.md)
- [Architecture decisions](docs/adr/)

## Quick start

Minimum: a Linux host (or the container), Python 3.12 + venv/pip for a source
install, Git, an OpenSSH client, a provider account with billing/credit and an
imported SSH key, a writable data directory, and a trusted network for the API.
No local GPU is required; the service itself is small. See
[setup](docs/SETUP.md) for provider details and a first session. `gpu-base`
needs no sibling repositories.

After configuring a provider, `gpu-lease check` verifies API access, SSH-key
registration, image configuration, and current offers without creating
anything.

Using an already-running deployment? You only need the API URL and bearer
token. SSH needs no setup: the service host already holds the key pair, its
public key is imported at the provider, and session facts publish the private
key path and pinned host key; see the
[client quickstart](docs/CLIENT-QUICKSTART.md).

The API defaults to `http://127.0.0.1:8090` and requires
`Authorization: Bearer $GPU_LEASE_API_TOKEN`. Upgrading an existing
installation? Back up SQLite and read [upgrading](docs/UPGRADING.md); schema
migrations are forward-only.

## Workloads

`gpu-base` is the built-in readiness workload: driver sanity, base tools, an
unprivileged job owner, a job root, an owner-only venv, and `/workspace`. It
installs no workflow content. It publishes `owner`, `privilege`, `venv`,
`python`, `job_root`, and `layout_version`; clients consume those facts instead
of assuming paths. Configure it with `GPU_LEASE_BASE_*`.

Additional workloads register through the `gpu_lease.workloads` entry-point
group. A broken plugin is logged and skipped. See
[workloads and plugins](docs/WORKLOADS.md).

## Container build

```sh
git clone https://github.com/ErielCruz/gpu-lease.git
cd gpu-lease
docker build -t gpu-lease .
```

Optional plugin wheels in `wheels/` are installed during the build. A minimal
run, with paths adjusted to your setup:

```sh
docker run -d --name gpu-lease --restart unless-stopped \
  --user 1000:1000 --env-file .env \
  -v /srv/gpu-lease/data:/var/lib/gpu-lease \
  -v /srv/gpu-lease/ssh:/etc/gpu-lease/ssh:ro \
  -p 127.0.0.1:8090:8090 gpu-lease
```

The container user must be able to read the SSH key and write the data
directory. Publish port 8090 only on a trusted interface. The image binds inside
the container; the host port mapping is what limits exposure. The systemd unit
is an example and must be customized.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | liveness, no auth |
| GET | `/v1/providers` | configured providers, no secrets |
| GET | `/v1/capacity` | cheapest-first offers |
| POST | `/v1/sessions` | reserve and launch |
| POST | `/v1/sessions/adopt` | bind an operator-created resource |
| GET | `/v1/sessions` | list sessions |
| GET | `/v1/sessions/{id}` | session, SSH facts, layout, shutdown, events |
| POST | `/v1/sessions/{id}/renew` | slide the lease window |
| POST | `/v1/sessions/{id}/mark-safe` | workspace safe to delete |
| POST | `/v1/sessions/{id}/shutdown` | request shutdown; `force` is explicit |
| GET | `/v1/sessions/{id}/shutdown` | shutdown state |
| POST | `/v1/sessions/{id}/shutdown/cancel` | cancel before deletion |
| POST | `/v1/sessions/{id}/shutdown/confirm-inventory` | accept a blocked inventory |
| POST | `/v1/sessions/{id}/shutdown/resolve` | resolve `cleanup_uncertain` |
| POST | `/v1/sessions/{id}/reconcile` | requeue create reconciliation |
| POST | `/v1/sessions/{id}/resolve-create` | select or release an unbound create |
| POST | `/v1/sessions/{id}/abandon` | release a session with no remote resource |
| GET | `/v1/events` | durable lifecycle events; `after_id` cursor |

## MCP

The repository ships a local stdio MCP server in a separate process. It is a
thin HTTP client: it needs only the API URL and bearer token, never provider
credentials or SSH keys.

```sh
.venv/bin/pip install -e '.[mcp]'
GPU_LEASE_API_URL=http://127.0.0.1:8090 \
GPU_LEASE_API_TOKEN="$GPU_LEASE_API_TOKEN" \
.venv/bin/gpu-lease-mcp
```

Tools cover health, providers, capacity, sessions, SSH facts, events, launch,
adopt, renew, mark-safe, and the shutdown/recovery operations. Point any MCP
client at the command, scoped to a trusted network. See [MCP](docs/MCP.md).

## Telemetry and privacy

Events are stored locally with an allowlist: resource facts, durations, costs,
and failure classes only. No purpose text, provider IDs, hosts, paths,
usernames, notes, filenames, or free-form errors. Retention defaults to 180
days. See [telemetry](docs/TELEMETRY.md).

## Lifecycle notes

**The workload owns liveness.** A client renews while it is active and requests
`shutdown` when it is done or idle. The lease window is a **fail-closed
backstop** for a client that died, wedged, or stopped renewing; it is not an idle
policy and not the intended way to end normal work. `GPU_LEASE_DEFAULT_TTL_MINUTES`
is a safety cap, not a recommended session length. GPU Lease is
workflow-agnostic: only the client knows whether a photo pipeline, editor,
training job, or any other process is still in use.

- The lease window starts when the session is ready, slides on `/renew`, and
  auto-releases through the fail-closed shutdown when renewals stop.
- A bound machine must become SSH-ready within
  `GPU_LEASE_PROVISION_TIMEOUT_SECONDS` (default 600). If the provider reports
  `ERROR`, `TERMINATED`, or `STOPPED`, or the resource disappears, the lease
  releases that machine and retries the same candidate, up to **3 boot
  attempts**. The pre-create stock retries are separate: a candidate gets its
  cheapest-first create-retry budget, then up to 3 boots, before it is marked
  exhausted and the plan moves to the next candidate. A boot that stays
  `BUILD`/`CREATING` past the deadline fails without a retry. This prevents a
  provider-side stuck boot from leaving a client waiting in `starting`. Healthy
  Hyperstack boots have taken up to about six minutes; adjust the timeout for
  slower providers.
- Replaying a live launch `intent_id` returns the same session. Replaying a
  consumed intent returns `409`; issue a new one.
- TTL expiry requests shutdown; the safety gate still applies unless
  `GPU_LEASE_TTL_FORCE=1`. TTL starts when the session is ready. A reservation
  that never binds is abandoned at TTL.
- A shutdown blocked on an incomplete storage inventory stays in `collecting`
  until the inventory completes or the owner confirms it. `force` never
  bypasses the inventory gate.

## Client boundary

This service is AGPL-3.0. A proprietary client must not import `gpu_lease` or
run it in-process; it talks over HTTP only. Keep client and service in separate
processes and source trees. See [ownership](docs/OWNERSHIP.md) and
[contributing](CONTRIBUTING.md).

## License

AGPL-3.0-only. See [LICENSE](LICENSE).
