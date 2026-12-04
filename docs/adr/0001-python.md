# ADR 0001 — Python 3.12 for GPU Lease v1

* **Status:** Accepted
* **Date:** 2026-12-04

## Context

GPU Lease is a single-owner control plane. It handles a handful of API requests
per minute and at most two long-lived GPU sessions. The difficult parts are
provider lifecycle correctness, durable state, SSH host-key trust, and
fail-closed shutdown. The existing ComfyUI manager already implements those
patterns in Python, with provider adapters and a shutdown state machine that can
be reused.

A Go implementation would provide a single static binary, strong typing, and
better concurrency. It would also require rewriting the provider adapters, the
shutdown state machine, and their tests before the new workload can be tested.

## Decision

Use Python 3.12 for v1:

- FastAPI + Pydantic for the HTTP API;
- standard-library `sqlite3`, `urllib`, `subprocess`, `dataclasses`, `threading`;
- `unittest`/`pytest` with fake providers and a fake workload;
- no ORM, no Celery, no Redis, no Kubernetes.

## Consequences

- Reuse the proven lifecycle code and tests; lower delivery risk.
- One process is enough for the expected load.
- The API contract and workload seam are language-neutral, so a later Go port is
  possible if the service becomes multi-tenant or high-concurrency.
- Python packaging and runtime are required on the host.

## Revisit when

- The service must handle many concurrent owners or sessions.
- A single static binary or minimal container image becomes a hard requirement.
- Provider/API throughput, not lifecycle correctness, becomes the bottleneck.
