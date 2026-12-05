# Ownership: GPU Lease and the Studio Manager

This document is the canonical statement of what this repository owns. The
manager keeps its mirror statement in `studio-manager/docs/LICENSING-BOUNDARY.md`.

## Objective

GPU Lease is the single owner of **GPU machine lifecycle** for this
installation. It turns provider capacity into short-lived, safe-to-destroy GPU
machines and hands the client a provisioned, ready machine over HTTP.

The studio manager owns **the studio**: everything about using such a machine
to do photographic work.

## This repository owns

- provider adapters (OpenRelay, Runpod, Hyperstack), credentials, and API access
- capacity probing and cheapest-first GPU and model selection
- machine create, adopt, uncertain-create reconciliation, and termination
- SSH key handling, provider-attested host-key pinning, and machine provisioning
  (through workload plugins)
- reservations and the global session cap
- readiness hooks and the mark-safe shutdown safety gate; the built-in
  `studio-gpu` workload makes a launched machine ready to take jobs (the base
  layout: a job user, a job root, and an owner-only venv owned by the effective
  owner), and publishes that layout — `owner`, `privilege`, `venv`, `python`,
  `job_root`, `layout_version` — on the session for the client to consume
- storage inventory, deletion evidence, and absence confirmation
- the lease window: renewal, expiry, and **automatic release** — a machine is
  released on schedule even if the client is dead, wedged, or silent
- session termination (on window expiry or on client request)

## This repository never owns

- shoots, culls/selects, and output publishing
- workflow registration, version pinning, and code snapshots
- job queueing, dispatch, verification, and collection
- the ComfyUI editor bridge, pages, and the dashboard
- the meaning of activity: what counts as "in use" (jobs, editor heartbeats,
  activity leases) is studio knowledge. The manager reports it as window
  renewals; this service enforces the window and auto-releases unrenewed
  machines

## Client boundary

The manager is proprietary and talks to this service over HTTP/JSON only. It
must not import, vendor, or copy code from this repository, and this repository
must not import manager code. The rules live in:

- `README.md` ("Client boundary") in this repository
- `studio-manager/docs/LICENSING-BOUNDARY.md` in the manager
  (`tests/test_license_boundary.py` enforces it)

## Migration status

| Machine class | Leased by | Notes |
| --- | --- | --- |
| Desktop sessions (`rapidraw-desktop`) | this service | workload plugins in `desktop-provision`, `desktop-app-recipes` |
| Pipeline sessions (ComfyUI and native profiles) | **still the manager** | its in-repo provider copies are being migrated here |

Until the pipeline migration lands, the provider adapters exist in two copies
(this repository's, under AGPL-3.0, and the manager's proprietary one, which is
the original). This is a temporary exception to single ownership and the only
one permitted. While it stands:

- fixes land in **this** repository first;
- mirroring a fix into the manager's copy requires the copyright holder (see
  `CONTRIBUTING.md`);
- the copies must not be allowed to diverge silently.

The migration plan is `studio-manager/docs/designs/lease-unification-design.md`.
When it completes, the manager's provider copies are deleted and this document's
"Migration status" table collapses to one row.

## Licensing

This repository is AGPL-3.0-only. The workload plugins are separate AGPL
repositories loaded through the `gpu_lease.workloads` entry-point group. See
`CONTRIBUTING.md` for the contribution and copyright policy.
