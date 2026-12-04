"""Helpers shared by workload adapters."""

from __future__ import annotations

from gpu_lease.models import CommandResult


class WorkloadError(RuntimeError):
    """A workload could not prepare or verify its session."""


def require_ok(result: CommandResult, *, action: str) -> CommandResult:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise WorkloadError(f"{action} failed ({result.returncode}): {detail[:1200]}")
    return result
