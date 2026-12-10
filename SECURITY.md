# Security policy

GPU Lease is a single-owner control plane. It creates billable remote machines,
holds provider credentials, and can delete provider storage. It is not a
multi-tenant service, has no user login, and assumes a trusted operator and a
trusted client network.

## Supported versions

V1 is the supported release line. Pre-V1 databases are not migrated; see
[upgrading](docs/UPGRADING.md).

## Reporting a vulnerability

Use the repository's private security advisory / vulnerability reporting
feature on GitHub. Do not open a public issue for a vulnerability that exposes
credentials, host-key verification, provider access, or destructive capability.

Include:

- affected version or commit
- deployment details needed to reproduce
- the smallest safe reproduction
- whether provider credentials or storage could be exposed or deleted

Never include live API keys, private SSH keys, bearer tokens, or provider
console screenshots in a report.

## Deployment assumptions

- One owner controls the service, its data directory, and its clients.
- The API is reachable only from a trusted network. The default is loopback
  (same host); remote clients need a private VPN/Tailscale, an SSH tunnel, or a
  TLS reverse proxy. Tailscale is optional. Do not expose port 8090 publicly.
- Clients are trusted. There is no per-user authorization, tenancy isolation,
  or rate limiting beyond the session cap.
- Workload plugins are trusted code. They run with the service's privileges and
  can execute commands over SSH on leased machines. Do not install untrusted
  plugins.

## Secrets

- Keep `.env` owner-only (`0600`) and out of version control.
- Keep provider API keys, SSH private keys, the API bearer token, and
  `known_hosts` protected. The database and its backups also need restricted
  permissions.
- Use a dedicated `GPU_LEASE_API_TOKEN` with high entropy, for example
  `openssl rand -hex 32`; rotate it if it is exposed.
- Provider keys should be scoped to the account and permissions the service
  actually needs.
- Do not put secrets in session `purpose` or notes; they are stored and may be
  displayed. Do not bake secrets into workload scripts or images.

## Network and API

- Default to `GPU_LEASE_BIND_HOST=127.0.0.1`. For remote access, bind a private
  interface (for example Tailscale) or keep loopback and use an SSH tunnel or a
  TLS reverse proxy. `GPU_LEASE_ALLOW_ANY_BIND=1` is an explicit unsafe opt-in
  and is only appropriate behind a trusted firewall.
- If a reverse proxy terminates TLS, keep the upstream private and restrict
  access to the trusted network.
- CORS is disabled by default. Allow only origins you control.
- The OpenAPI docs endpoint is disabled by default; enable it only on a trusted
  network.
- All `/v1` routes require the bearer token except `/healthz`.

## SSH and provider trust

- GPU Lease pins provider-attested SSH host keys in `GPU_LEASE_KNOWN_HOSTS`.
  Keep strict host-key checking enabled in clients.
- Hyperstack SSH is restricted by `GPU_LEASE_HYPERSTACK_SSH_CIDR`; keep it as
  narrow as your operator address allows.
- Do not disable host-key verification or share `known_hosts` between unrelated
  installations.
- Provider-side console access, billing, and account security remain the
  provider's responsibility.

## Shutdown and storage safety

- `mark-safe` is the client's statement that durable outputs are collected.
- `shutdown force` bypasses the workspace safety gate, not the provider storage
  inventory or absence check. Always confirm the provider console after testing.
- TTL expiry uses the same safety gate unless `GPU_LEASE_TTL_FORCE=1` is set.
  Treat that setting as destructive.
- The TTL is a backstop for an unrenewed lease, not an idle policy. A client
  that is still working must renew; a client that is done should shut down
  explicitly.

## Containers

Run the service as a non-root UID. The reference GPU Lease stack uses
`no-new-privileges`; harden further with a read-only root filesystem, a tmpfs
for `/tmp`, and `cap_drop: ALL` where your deployment allows. Mount data, keys,
and workflow files explicitly. The reference stack uses host networking, so bind
the API deliberately and do not publish provider ports broadly.

## Telemetry and personal data

Lifecycle telemetry is local-only and allowlisted. It is not sent to a remote
analytics service. See [telemetry](docs/TELEMETRY.md) for the exact fields,
retention, and privacy caveats.

## Dependencies and disclosure

Keep the service, Python dependencies, and container base image patched. Review
provider SDK changes and pinned images before upgrading. Security fixes belong
in this repository first; see `CONTRIBUTING.md`.
