# Contributing to GPU Lease

## Copyright and licensing

By contributing you agree that:

1. You assign copyright in your contribution to the project owner, Eriel Cruz.
   This project is published under AGPL-3.0-only, and the owner also maintains
   a proprietary copy of selected modules in the studio manager
   (`studio-manager`, see `docs/OWNERSHIP.md`). Copyright assignment is what
   allows improvements to move between both copies without infringing either
   license.
2. Your contribution is licensed under AGPL-3.0-only, the project's license.
3. You have the right to make the contribution (it is your original work, or
   you have cleared any employer/contractor assignment).

If you cannot assign copyright, say so in your pull request: such patches can
still be accepted under a permissive inbound license (MIT/Apache-2.0) that
permits relicensing, but they can never be copied into the proprietary manager.

## Why assignment is required here

`gpu_lease/providers/` is dual-use: the same adapters run inside the AGPL
service and inside the proprietary manager (which is the original home of the
code; see `docs/OWNERSHIP.md`). Unassigned AGPL contributions to those modules
could not be mirrored into the proprietary copy, and the two would silently
fork. Assignment keeps one canonical implementation.

## Scope

Machine lifecycle only: providers, capacity, launch/reconcile, provisioning
hooks, shutdown safety, TTL. Studio concerns (shoots, workflows, jobs, bridge,
UI) belong in the studio manager and will not be accepted here. See
`docs/OWNERSHIP.md`.
