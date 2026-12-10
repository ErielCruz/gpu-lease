# Ownership: GPU Lease and its clients

Reference client in the maintainer's installation: the Studio Manager.

This document is the canonical statement of what this repository owns. A client
outside this repository owns what it does with a leased machine. The reference
studio manager keeps a mirror statement in
`studio-manager/docs/LICENSING-BOUNDARY.md`.

## Objective

GPU Lease is the single owner of **GPU machine lifecycle** for an installation.
It turns provider capacity into short-lived, safe-to-destroy GPU machines and
hands the client a provisioned, ready machine over HTTP.

Any client that can speak the HTTP API can use it. The studio manager is the
reference client, not a required part of the product. The client owns what to
do with the machine.

## This repository owns

- provider adapters (OpenRelay, Runpod, Hyperstack), credentials, and API access
- capacity probing and cheapest-first GPU selection
- machine create, adopt, uncertain-create reconciliation, and termination
- SSH key handling, provider-attested host-key pinning, and machine provisioning
  (through workload plugins)
- reservations and the global session cap
- readiness hooks and the mark-safe shutdown safety gate; the built-in
  `gpu-base` workload makes a launched machine ready to take generic jobs (the
  base layout: an unprivileged job owner, a job root, and an owner-only venv
  owned by the effective owner), and publishes that layout — `owner`,
  `privilege`, `venv`, `python`, `job_root`, `layout_version` — on the session
  for the client to consume. The workload is deliberately generic; no
  particular client or application is a special case
- storage inventory, deletion evidence, and absence confirmation
- local lifecycle telemetry: structured, allowlisted, local-only events with a
  retention window; no client content or free-text user data in event `data`
- the lease window: renewal, expiry, and **automatic release** — a machine is
  released on schedule even if the client is dead, wedged, or silent
- session termination (on window expiry or on client request)

## This repository never owns

- client content and application data. Shoots, culls/selects, images, published
  outputs, and any other workflow artifacts are examples, not a closed list;
  the lease is content-agnostic
- workflow registration, version pinning, and code snapshots
- personal data in free-text fields; the operator controls session `purpose` and
  notes and should keep them generic
- installing or choosing the workflow environment on a leased machine
- job queueing, dispatch, verification, and collection
- client UI, editor bridges, pages, and dashboards
- the meaning of activity: what counts as "in use" (jobs, editor heartbeats,
  activity leases) is client knowledge. The client reports it as window
  renewals; this service enforces the window and auto-releases unrenewed
  machines. GPU Lease does not infer idleness for a photo pipeline, a browser
  editor, a training job, or any other process. The normal end of work is an
  explicit client `shutdown`; the window is the fail-closed backstop
- client-specific vocabulary, policy, or business rules

## Client boundary

A proprietary client must talk to this service over HTTP/JSON only. It must not
import, vendor, or copy code from this repository, and this repository must not
import client code. The reference studio manager is proprietary and follows the
same rule.

The rules live in:

- `README.md` ("Client boundary") in this repository
- `studio-manager/docs/LICENSING-BOUNDARY.md` in the reference installation
  (`tests/test_license_boundary.py` enforces it)

## Reference installation status

This section describes the maintainer's current deployment. It is not part of
the generic contract.

| Machine class | Leased by | Notes |
| --- | --- | --- |
| Desktop sessions (`rapidraw-desktop`) | this service | workload plugins in `desktop-provision`, `desktop-app-recipes` |
| Pipeline sessions (ComfyUI and native profiles) | this service | the manager is the client; it provisions ComfyUI/native over SSH |

Pipeline launches now go through this service. The manager remains the client
for workflow-environment provisioning. The earlier in-manager provider copies
are historical; see the manager's migration design for context. A generic
deployment is not affected by that migration.

## Licensing

This repository is AGPL-3.0-only. Workload plugins are separate AGPL
repositories loaded through the `gpu_lease.workloads` entry-point group. See
`CONTRIBUTING.md` for the contribution and copyright policy.
