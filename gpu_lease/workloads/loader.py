"""Load the built-in workload and any workload plugins.

The lease ships one built-in workload: ``studio-gpu``, the final machine
readiness step for a studio job machine. Everything else is discovered through
the ``gpu_lease.workloads`` entry-point group. A broken plugin is logged and
skipped; a missing plugin does not stop the control plane.
"""

from __future__ import annotations

import logging
from importlib.metadata import entry_points
from typing import Mapping

from gpu_lease.models import Workload
from gpu_lease.workloads import studio_gpu

_logger = logging.getLogger("gpu_lease.workloads")

GROUP = "gpu_lease.workloads"


def load_workloads(environ: Mapping[str, str] | None = None) -> dict[str, Workload]:
    """Return the built-in workload plus plugins from the entry-point group.

    Each entry point must resolve to ``build(environ) -> Workload``. A broken
    plugin is logged and skipped; it must never take down the control plane.
    Duplicate names keep the first plugin and are reported in the log.
    """
    workloads: dict[str, Workload] = {}
    try:
        builtin = studio_gpu.build(environ)
        workloads[builtin.name] = builtin
    except Exception as exc:  # noqa: BLE001 - a bad env must not stop the plane
        _logger.warning("the built-in studio-gpu workload failed to load: %s", exc)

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
