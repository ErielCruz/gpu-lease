"""Load workload plugins without hardcoding any application."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points
from typing import Mapping

from gpu_lease.models import Workload

_logger = logging.getLogger("gpu_lease.workloads")

GROUP = "gpu_lease.workloads"


def load_workloads(environ: Mapping[str, str] | None = None) -> dict[str, Workload]:
    """Load plugins from the ``gpu_lease.workloads`` entry-point group.

    Each entry point must resolve to ``build(environ) -> Workload``. A broken
    plugin is logged and skipped; it must never take down the control plane.
    Duplicate names keep the first plugin and are reported in the log.
    """
    workloads: dict[str, Workload] = {}
    for entry in entry_points(group=GROUP):
        try:
            factory = entry.load()
            workload = factory(environ)
        except Exception as exc:  # plugin code is trusted but may be broken
            _logger.warning("workload plugin %s failed to load: %s", entry.name, exc)
            continue
        name = getattr(workload, "name", None)
        if not isinstance(name, str) or not name:
            _logger.warning("workload plugin %s returned no name", entry.name)
            continue
        if name in workloads:
            _logger.warning("duplicate workload name %s from %s ignored", name, entry.name)
            continue
        workloads[name] = workload
    return workloads
