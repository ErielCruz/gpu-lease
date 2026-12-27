# Installation and provider setup

GPU Lease is a single-owner service that creates billable remote machines and
can delete their storage. Keep it running for lease expiry and shutdown work;
check the provider console for remaining machines and storage after testing.
Use one service instance per data directory. Provider availability, prices and
account limits are controlled by the provider.

## Requirements

- Linux host, or the provided container. Source installs need Python 3.12,
  `venv`, `pip`, Git, `curl`, and the OpenSSH client.
- No local GPU. The GPU is created remotely; the service itself is small
  (tens of MB of RAM; the container image is about 150 MB).
- Outbound HTTPS to the provider APIs and SSH access to the leased machines.
- At least one provider account with billing/credit, an API key, and the
  service's SSH public key imported.
- A writable data directory, an owner-only environment file, and a strong API
  token.
- A trusted network path for the API. Loopback is enough when clients run on
  the same host. Remote clients need a private VPN/Tailscale, an SSH tunnel, or
  a TLS reverse proxy; Tailscale is optional, not required.

### Keys for beginners

Two different keys are involved:

- **Provider API key:** a secret password for the provider's API, not your
  console login. Create it in the provider console, copy it once, put it in
  `.env`, and never commit it.
- **SSH key pair:** the private key stays on your machine; the public key
  (`.pub`) is uploaded to the provider. The provider uses it to authorize SSH
  to the leased machine.

Generate the SSH key once:

```sh
ssh-keygen -t ed25519 -f "$HOME/.ssh/gpu-lease" -N ''
cat "$HOME/.ssh/gpu-lease.pub"
```

In the provider console, add the `.pub` contents under SSH keys / key pairs:

- **Hyperstack:** add it inside the same environment used for launch; record
  the key name.
- **Runpod:** add it to the account's SSH public keys.
- **OpenRelay:** add it and record the key IDs.

This is a one-time owner step. Clients and AI agents never generate, upload, or
register a key: `GET /v1/sessions/{id}` publishes `ssh.private_key` (the key
path) and the pinned host key. If a deployment runs the service in a container,
mount the key at a path the client also sees so the published path is usable.

Use the `.pub` that matches the private-key path in your `.env`; the key
name/ID identifies that uploaded public key. The provider only needs the public
key, never the private one. Then put the API key, private-key path, and provider
settings in `.env`, and run the read-only check:

```sh
.venv/bin/gpu-lease check
```

`check` verifies API access, SSH-key registration, image configuration, and
current offers. It does not create or delete anything. Run it in the same
environment as the service — a shell with `.env` loaded, or inside the
container — because provider key paths are resolved there.

### Operator vs client

| Need | Self-hosted operator | Client using a running lease |
| --- | --- | --- |
| Provider account, billing, API key | yes | no |
| GPU Lease host, `.env`, data directory | yes | no |
| Provider SSH public key imported | yes | no |
| API URL and bearer token | yes | yes |
| SSH private key and host-key trust | yes | yes |
| Outbound SSH to the leased machine | yes | yes |
| Inbound port 22 on the service host | no | no |

The service host needs outbound SSH to the GPU; it does not need its own
inbound SSH server. Inbound 22 on the leased machine is controlled by the
provider firewall (for Hyperstack, `GPU_LEASE_HYPERSTACK_SSH_CIDR`).

## 1. Install

On Linux, install Python 3.12 with venv and pip, Git, and the OpenSSH client.
Clone this repository and run from its directory:

```sh
python3.12 -m venv .venv
.venv/bin/pip install -e .
mkdir -p "$HOME/gpu-lease-data"
cp .env.example .env
chmod 600 .env
ssh-keygen -t ed25519 -f "$HOME/.ssh/gpu-lease" -N ''
```

This creates an unencrypted private key for unattended operation. Protect the
host and key; never upload the private key or commit `.env`. Use a dedicated
service account and restricted file permissions in production. If that key
already exists, choose another name and use that path below.

Edit `.env`: replace the `/var/lib/gpu-lease` paths with absolute writable paths
under your home directory (including `GPU_LEASE_KNOWN_HOSTS`), and replace the
API token with a long random value, for example from `openssl rand -hex 32`.
The example paths are literal; do not put `~` or shell expressions in an env
file intended for systemd or Docker. Set only the provider keys you intend to
use. The service must have outbound access to the provider APIs and SSH access
to the created machines. Lifecycle events are local only; set
`GPU_LEASE_EVENT_RETENTION_DAYS` if you need a different retention window
(default 180; `0` keeps events forever). See [telemetry](TELEMETRY.md).

`GPU_LEASE_DEFAULT_TTL_MINUTES` is the fail-closed backstop for a client that
stops renewing. It is not a recommended session length or an idle policy:
clients renew while active and request shutdown when done. See the
[lifecycle contract](../README.md#lifecycle-notes).

`GPU_LEASE_PROVISION_TIMEOUT_SECONDS` bounds each wait for SSH readiness
(default 600; 60–3600). A machine that reports `ERROR`, `TERMINATED`, `STOPPED`,
or disappears before SSH is released and the same GPU is retried, up to 3 boot
attempts, before the plan moves to the next candidate. A machine that stays
building past the deadline fails without a retry. A healthy Hyperstack boot has
taken up to about six minutes.

## 2. Configure at least one provider

Grant the API key only the capabilities listed below. If your provider supports
scoped keys, scope them to the project/environment used here; avoid account
administration and billing permissions. GPU Lease never calls billing or user
management APIs. If scopes are coarse, use a dedicated key and rotate it.

One-time manual steps: create the account and API key, import the public SSH
key, and configure the environment/image. GPU Lease uses the API key to create
and delete GPU resources; it does not create accounts, billing, or provider SSH
keys.

### Hyperstack

1. Activate billing and add credit; create an API key in the console. See the
   [Hyperstack quickstart](https://docs.hyperstack.cloud/docs/api-reference/quickstart/).
2. Create at least one environment in any region where RTX A4000 or RTX A6000
   is offered (for example NORWAY-1 or CANADA-1). The adapter discovers every
   account environment whose region lists the requested flavor and prefers one
   with current stock; the configured environment/region are hints only, and
   other GPUs are not supported. Import the contents of `~/.ssh/gpu-lease.pub`
   as a keypair under the same name in **every** environment that may launch a
   VM; record the name. [Keys are scoped to an environment](https://docs.hyperstack.cloud/docs/network/ssh/).
3. Set `HYPERSTACK_API_KEY`, `GPU_LEASE_HYPERSTACK_ENVIRONMENT`,
   `GPU_LEASE_HYPERSTACK_REGION`, `GPU_LEASE_HYPERSTACK_SSH_KEY_NAME`, and
   `GPU_LEASE_HYPERSTACK_SSH_PRIVATE_KEY` in `.env`. Set
   `GPU_LEASE_HYPERSTACK_SSH_CIDR` to the public IPv4 address from which this
   service connects, followed by `/32` (or an authorized CIDR no broader than
   `/24`). Replace the example address. Ensure it remains current.
4. The fallback environment and region are optional hints and are only tried
   as preferences; the account scan covers all environments. For `gpu-base`,
   the workload defaults to `Ubuntu Server 24.04 LTS R570 CUDA 12.8`; override
   with `GPU_LEASE_BASE_HYPERSTACK_IMAGE` if needed. The image must exist in the
   selected environment's region; image availability and GPU capacity vary by
   region.
5. Minimum API capabilities: read environments, flavors, images, keypairs,
   stocks, and pricebook; create, read, and delete virtual machines; read VM
   logs. If keys can be environment-scoped, scope to the environment(s) you
   configure.

### Runpod

1. Activate billing and create an API key with access to the account, GPU
   catalog, pods and storage operations used by this service.
2. Add the contents of `~/.ssh/gpu-lease.pub` to the account's SSH public keys.
   Set `RUNPOD_API_KEY` and `GPU_LEASE_RUNPOD_SSH_PRIVATE_KEY` in `.env`.
3. Set `GPU_LEASE_BASE_RUNPOD_IMAGE` to a Runpod-compatible CUDA Ubuntu
   container image with `/bin/bash`, Python 3, OpenSSH server and Runpod
   `startSsh` support. It must support the workload's apt/sudo provisioning and
   expose direct TCP SSH. The maintainer's installation has live-verified
   `runpod/pytorch:1.0.3-cu1281-torch291-ubuntu2404` on an RTX 2000 Ada; other
   images and account configurations still need a short verification session.
   The service uses Secure Cloud, pod-local persistent storage and a host-key
   HTTP endpoint.
4. Minimum API capabilities: read the GPU catalog and account SSH keys;
   read/create/delete Pods; read and delete network and global volumes; read
   Serverless endpoints for attachment checks. No registry, template, or user
   management is needed.

### OpenRelay

1. Activate billing, create an API key, and add `~/.ssh/gpu-lease.pub` to the
   account. Record the SSH key IDs.
2. Set `OPENRELAY_API_KEY`, `GPU_LEASE_OPENRELAY_SSH_PRIVATE_KEY`, and
   `GPU_LEASE_OPENRELAY_SSH_KEY_IDS` (comma-separated). Optionally set
   `GPU_LEASE_OPENRELAY_API_BASE_URL` and `GPU_LEASE_BASE_OPENRELAY_IMAGE`.
3. Minimum API capabilities: read pod capacity; read/create/delete pods; read
   VM detail and terminate VMs. The SSH key must already be registered; supply
   its IDs.
4. OpenRelay currently supports the L4 only. It is implemented but not yet
   live-verified here; run a short session and confirm deletion before relying
   on it.

## 3. Start and check

Load your edited file in the same shell and start the API and worker:

```sh
set -a; . ./.env; set +a
.venv/bin/gpu-lease check
.venv/bin/gpu-lease capacity --workload gpu-base
.venv/bin/gpu-lease serve
```

`check` is read-only; it reports API, SSH-key, image, and capacity status per
provider. The first real launch and shutdown exercise the write/delete
permissions.

Check the capacity output's `errors` as well as `offers`: an empty offer list
is not proof of working launch access. In another shell, load `.env` again and
check `curl http://127.0.0.1:8090/healthz`. For API calls, pass the bearer token.
For a real billable test, while the service is running:

```sh
.venv/bin/gpu-lease launch --workload gpu-base --purpose 'setup test' --providers hyperstack
.venv/bin/gpu-lease status SESSION_ID
.venv/bin/gpu-lease mark-safe SESSION_ID --note 'test complete'
.venv/bin/gpu-lease shutdown SESSION_ID
```

Replace `SESSION_ID` with the returned ID and use `runpod` if testing Runpod.
Poll status until running, then after shutdown until deletion is confirmed.
Investigate blocked inventory or cleanup in status and the provider console;
TTL shutdown can also wait for the workspace safety gate. Confirm all provider
resources and storage are gone before assuming charges have stopped.

For unattended operation, adapt `deploy/gpu-lease.service`: replace its user,
group, working directory, environment file and executable paths, ensure the
service account can read the key and write the data directory, then install and
start it using your system's systemd procedures. Protect the environment file
and keep backups of the SQLite database and known-hosts data.

## 4. Optional: MCP for AI clients

The MCP server is a separate stdio process and a thin HTTP client. Install the
optional SDK, then point an MCP client at the command:

```sh
.venv/bin/pip install -e '.[mcp]'
GPU_LEASE_API_URL=http://127.0.0.1:8090 \
GPU_LEASE_API_TOKEN="$GPU_LEASE_API_TOKEN" \
.venv/bin/gpu-lease-mcp
```

It needs only the API URL and token; provider keys and SSH private keys stay in
the service. See [MCP](MCP.md) for tools and client configuration.
