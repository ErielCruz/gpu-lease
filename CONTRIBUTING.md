# Contributing to GPU Lease

## What this project is

GPU Lease is a generic, self-hostable control plane for short-lived GPU
machines. It owns provider access, capacity selection, launch/adopt/reconcile,
machine readiness, lease renewal and expiry, shutdown safety, storage deletion,
and local lifecycle telemetry. Any client that can speak its HTTP API can use
it.

The studio manager in the maintainer's installation is the reference client,
not a required part of the product. Other deployments may use a different
client, a different workload plugin set, or only the built-in `gpu-base`
workload.

## Copyright and licensing

By contributing you agree that:

1. You assign copyright in your contribution to the project owner, Eriel Cruz.
   This project is published under AGPL-3.0-only, and the owner also maintains
   a proprietary client implementation in the reference installation (the
   studio manager, see `docs/OWNERSHIP.md`). Copyright assignment is what
   allows improvements to move between the AGPL service and that proprietary
   client without infringing either license.
2. Your contribution is licensed under AGPL-3.0-only, the project's license.
3. You have the right to make the contribution (it is your original work, or
   you have cleared any employer/contractor assignment).

If you cannot assign copyright, say so in your pull request: such patches can
still be accepted under a permissive inbound license (MIT/Apache-2.0) that
permits relicensing, but they can never be copied into the proprietary client.

## Why assignment is required here

Some provider modules are dual-use: the same adapters can run inside the AGPL
service and inside the proprietary reference client (which is the original home
of that code; see `docs/OWNERSHIP.md`). Unassigned AGPL contributions to those
modules could not be mirrored into the proprietary client, and the two would
silently fork. Assignment keeps one canonical implementation.

## Scope

Machine lifecycle only: providers, capacity, launch/adopt/reconcile,
provisioning hooks, readiness, shutdown safety, TTL, deletion evidence, and
local telemetry.

The built-in workload, `gpu-base`, is deliberately generic. Client-specific
concerns — workflow content, job scheduling, editor bridges, dashboards,
shoot/cull vocabulary, or any other application logic — belong in a client or a
separate workload plugin. Contributions that make the core or the built-in
workload depend on a particular client's vocabulary will not be accepted.

The studio manager is the reference client for the maintainer's installation.
It is not part of this repository and is not required for a generic deployment.
See `docs/OWNERSHIP.md` for the boundary.
