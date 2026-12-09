# ADR 0002 — The built-in workload is generic `gpu-base`

* **Status:** Accepted
* **Date:** 2026-12-09

## Context

The built-in workload prepares a launched machine: driver sanity, base tools,
an unprivileged job owner, a job root, a base venv, and `/workspace`. That work
is machine readiness, not studio work, but the workload was named
`studio-gpu` and its defaults were labelled `/opt/studio-*`. A user whose
workflows have nothing to do with the studio would see another product's name
throughout the repo and the public workload id.

The studio manager is proprietary and may only use this service over HTTP. It
cannot own this readiness step as a workload plugin, because plugins are loaded
into the AGPL-licensed control plane. Readiness must therefore stay here, and
the studio must be one consumer of it rather than the reason for it.

## Decision

Ship one generic built-in workload, `gpu-base`:

- it installs no workflow content and carries no consumer's brand;
- a root login gets a dedicated unprivileged job owner; a non-root login keeps
  the login user as owner, because jobs run as that user;
- the venv is owner-only and owned by that unprivileged owner;
- the reported `layout_version: 1` fact shape is unchanged;
- the rename is a clean break: there is no `studio-gpu` alias and no legacy
  `GPU_LEASE_STUDIO_*` environment fallback;
- the configuration names are `GPU_LEASE_BASE_*`;
- the default layout moves to `/srv/gpu/jobs` and `/srv/gpu/venv`.

Clients — including the studio manager — consume the published `owner`,
`privilege`, `venv`, `python`, and `job_root` facts instead of assuming paths.
Studio-specific packages and environments remain the client's responsibility.

## Consequences

- A new user can adopt the repository without adopting the studio vocabulary.
- The studio manager only changes its workload id and continues to read the
  same layout facts.
- GPU Lease and its clients must be upgraded together: `studio-gpu` is rejected
  and the old service does not know `gpu-base`.
- A deployment must upgrade GPU Lease before a client starts requesting
  `gpu-base`; the old service does not know the new name.

## Revisit when

- The alias is removed at 1.0.
- A consumer needs a base layout that differs materially from `gpu-base`; that
  belongs in a workload plugin, not in a consumer-specific branch of the
  built-in.
