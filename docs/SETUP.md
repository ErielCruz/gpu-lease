# Installation and provider setup

GPU Lease is a single-owner service that creates billable remote machines and
can delete their storage. Keep it running for lease expiry and shutdown work;
check the provider console for remaining machines and storage after testing.
Use one service instance per data directory. Provider availability, prices and
account limits are controlled by the provider.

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
to the created machines.

## 2. Configure at least one provider

### Hyperstack

1. Activate billing and add credit; create an API key in the console. See the
   [Hyperstack quickstart](https://docs.hyperstack.cloud/docs/api-reference/quickstart/).
2. Create an environment in NORWAY-1 for RTX A4000 and, optionally, one in CANADA-1 for RTX A6000. The current adapter maps those two models to those regions; arbitrary regions and GPUs are not supported. Import the contents of
   `~/.ssh/gpu-lease.pub` as a keypair in that environment; record its name.
   If using a fallback environment, import the same public key there under the
   same name. [Keys are scoped to an environment](https://docs.hyperstack.cloud/docs/network/ssh/).
3. Set `HYPERSTACK_API_KEY`, `GPU_LEASE_HYPERSTACK_ENVIRONMENT`,
   `GPU_LEASE_HYPERSTACK_REGION`, `GPU_LEASE_HYPERSTACK_SSH_KEY_NAME`, and
   `GPU_LEASE_HYPERSTACK_SSH_PRIVATE_KEY` in `.env`. Set
   `GPU_LEASE_HYPERSTACK_SSH_CIDR` to the public IPv4 address from which this
   service connects, followed by `/32` (or an authorized CIDR no broader than
   `/24`). Replace the example address. Ensure it remains current.
4. Configure the fallback environment and region only if you have prepared
   them; otherwise clear both fallback values. For `studio-gpu`, the workload
   defaults to `Ubuntu Server 24.04 LTS R570 CUDA 12.8`; override with
   `GPU_LEASE_STUDIO_HYPERSTACK_IMAGE` if needed. Image availability and GPU
   capacity vary by region.

### Runpod

1. Activate billing and create an API key with access to the account, GPU
   catalog, pods and storage operations used by this service.
2. Add the contents of `~/.ssh/gpu-lease.pub` to the account's SSH public keys.
   Set `RUNPOD_API_KEY` and `GPU_LEASE_RUNPOD_SSH_PRIVATE_KEY` in `.env`.
3. Set `GPU_LEASE_STUDIO_RUNPOD_IMAGE` to a Runpod-compatible CUDA Ubuntu
   container image with `/bin/bash`, Python 3, OpenSSH server and Runpod
   `startSsh` support. It must support the workload's apt/sudo provisioning and
   expose direct TCP SSH. Image compatibility has not been live-verified here;
   test a short session before relying on it. The service uses Secure Cloud,
   pod-local persistent storage and a host-key HTTP endpoint.

## 3. Start and check

Load your edited file in the same shell and start the API and worker:

```sh
set -a; . ./.env; set +a
.venv/bin/gpu-lease capacity --workload studio-gpu
.venv/bin/gpu-lease serve
```

Check the capacity output's `errors` as well as `offers`: an empty offer list
is not proof of working launch access. In another shell, load `.env` again and
check `curl http://127.0.0.1:8090/healthz`. For API calls, pass the bearer token.
For a real billable test, while the service is running:

```sh
.venv/bin/gpu-lease launch --workload studio-gpu --purpose 'setup test' --providers hyperstack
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
