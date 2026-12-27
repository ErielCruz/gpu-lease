# MCP for AI clients

GPU Lease ships a separate local stdio MCP server. It is a client of the HTTP
API, not a second control plane: it holds only the API URL and bearer token,
never provider API keys or SSH private keys. It can read capacity and session
state (including the path of the already-provisioned SSH key), launch or adopt a
machine, renew the lease, and request release.

The server is optional because it needs the MCP SDK:

```sh
.venv/bin/pip install -e '.[mcp]'
```

## Configuration

| Variable | Meaning |
| --- | --- |
| `GPU_LEASE_API_URL` | API base URL (default `http://127.0.0.1:8090`). |
| `GPU_LEASE_API_TOKEN` | The same bearer token the API requires. |

Start it over stdio:

```sh
GPU_LEASE_API_URL=http://127.0.0.1:8090 \
GPU_LEASE_API_TOKEN="$GPU_LEASE_API_TOKEN" \
.venv/bin/gpu-lease-mcp
```

Or, from the container image (which installs the `mcp` extra):

```sh
docker run --rm -i --network host --user 1000:1000 \
  --env GPU_LEASE_API_URL=http://127.0.0.1:8090 \
  --env GPU_LEASE_API_TOKEN="$GPU_LEASE_API_TOKEN" \
  gpu-lease:local gpu-lease-mcp
```

An MCP client configuration looks like:

```jsonc
{
  "mcp": {
    "servers": {
      "gpu-lease": {
        "type": "local",
        "command": ["/path/to/gpu-lease/.venv/bin/gpu-lease-mcp"],
        "environment": {
          "GPU_LEASE_API_URL": "http://127.0.0.1:8090",
          "GPU_LEASE_API_TOKEN": "same-token-as-the-service"
        }
      }
    }
  }
}
```

Keep the token out of world-readable files. The service token is not a provider
credential, but it can launch and delete billable machines.

## Tools

Read-only:

- `health`, `list_providers`, `get_capacity`
- `list_sessions`, `get_session`, `list_events`, `get_shutdown`

Lifecycle:

- `launch_session` — reserve and launch. Reuse `intent_id` for a safe retry; a
  consumed intent is rejected instead of launching a second machine.
- `adopt_session` — bind an operator-created provider resource.
- `renew_session` — slide the lease window while work is active.
- `request_shutdown`, `cancel_shutdown`, `mark_safe`
- `retry_provision`, `reconcile_session`, `resolve_create`, `abandon_session`
- `confirm_inventory`, `resolve_cleanup`

`request_shutdown` deletes the machine and inventoried attached storage after
the workload safety check. `resolve_create`, `abandon_session`, and
`resolve_cleanup` are recovery actions for uncertain or orphaned resources.

`adopt_session` requires the machine to publish its SSH host key through the
provider's authenticated channel. A Hyperstack console VM only qualifies when
its serial console contains the cloud-init host-key block (`BEGIN SSH HOST KEY
KEYS` or the GPU Lease marker); a VM booted without cloud-init, or whose boot
logs have scrolled out of the retained console buffer, cannot be pinned and
will fail provisioning with a host-key error.

## Reaching the machine

SSH is already set up. The key pair lives on the service host and its public
key is imported at every provider, so an agent never generates, uploads, or
registers a key. `get_session` publishes everything needed to connect:

| Field | Meaning |
| --- | --- |
| `ssh.private_key` | Path to the private key on the service host, or `null` if none is configured. |
| `ssh.host`, `ssh.port`, `ssh.username` | Login target. |
| `ssh.host_key`, `ssh.host_key_alias` | Provider-attested host key to pin before connecting. |

A `null` `ssh.private_key` is a configuration gap to report to the owner, not a
prompt to create a key. Key material itself is never returned; only the path.
The agent enrolls `ssh.host_key` under `ssh.host_key_alias` in its own trust
store and connects with `ssh -i <ssh.private_key>`.

## Stuck boots

A session that never becomes SSH-ready is no longer `starting` forever. The
service inspects the provider state on every provisioning pass:

- `ERROR`, `TERMINATED`, or `STOPPED` releases that machine and relaunches the
  same candidate, up to **3 boot attempts**. After the third failure the
  candidate is exhausted and the cheapest-first plan moves to the next GPU.
  The pre-create stock retries are separate and still happen first.
- A machine that disappears before SSH is treated the same way.
- A machine still building after `GPU_LEASE_PROVISION_TIMEOUT_SECONDS` (default
  600) fails at the deadline without a retry.
- Once the boot budget is exhausted, the session records `failure_reason`,
  emits `launch_failed`, and releases the reservation; no machine is left
  behind.

Poll `get_session` and stop when the state is `running`, `needs_attention`,
`stopping`, or a terminal state. A long `starting` now means a retry is in
progress, not an indefinite hang; watch `launch_retry` events for attempt
progress.
