"""Command-line entry point for GPU Lease."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from gpu_lease.api import create_app
from gpu_lease.config import Settings
from gpu_lease.kernel import Kernel, NoCapacity
from gpu_lease.models import LaunchRequest
from gpu_lease.store import CapacityExceeded, IntentConflict, StateConflict, Store
from gpu_lease.workloads.loader import load_workloads

_logger = logging.getLogger("gpu_lease")


def build_runtime(settings: Settings) -> tuple[Store, Kernel]:
    store = Store(settings.database_path, max_sessions=settings.max_sessions)
    store.initialize()
    connectors = settings.provider_connectors()
    workloads = load_workloads()
    kernel = Kernel(
        store=store,
        settings=settings,
        providers=connectors,
        workloads=workloads,
    )
    return store, kernel


class WorkerLoop:
    def __init__(self, kernel: Kernel, *, interval: float, lock_path: Path) -> None:
        self.kernel = kernel
        self.interval = interval
        self.lock_path = lock_path
        self._descriptor: int | None = None
        self._stop = threading.Event()

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise RuntimeError("another GPU Lease worker already holds the lock")
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        self._descriptor = descriptor

    def run_forever(self) -> None:
        self.acquire()
        self.kernel.recover_stale_claims()
        try:
            while not self._stop.is_set():
                try:
                    self.kernel.run_once()
                except Exception:  # noqa: BLE001
                    _logger.exception("worker pass failed")
                self._stop.wait(self.interval)
        finally:
            if self._descriptor is not None:
                fcntl.flock(self._descriptor, fcntl.LOCK_UN)
                os.close(self._descriptor)
                self._descriptor = None

    def start(self) -> threading.Thread:
        self.acquire()
        self.kernel.recover_stale_claims()
        thread = threading.Thread(target=self._run_locked, name="gpu-lease-worker", daemon=True)
        thread.start()
        return thread

    def _run_locked(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.kernel.run_once()
                except Exception:  # noqa: BLE001
                    _logger.exception("worker pass failed")
                self._stop.wait(self.interval)
        finally:
            if self._descriptor is not None:
                fcntl.flock(self._descriptor, fcntl.LOCK_UN)
                os.close(self._descriptor)
                self._descriptor = None

    def stop(self) -> None:
        self._stop.set()


def run_provider_check(
    settings: Settings,
    *,
    provider: str = "",
    workload_name: str = "gpu-base",
    as_json: bool = False,
) -> int:
    """Read-only provider/API preflight; never creates or deletes resources."""
    workloads = load_workloads()
    workload = workloads.get(workload_name)
    if workload is None:
        print(f"error: unknown workload: {workload_name}", file=sys.stderr)
        return 2

    connectors = settings.provider_connectors()
    selected = [provider] if provider else sorted(connectors)
    if not selected:
        print("error: no providers configured", file=sys.stderr)
        return 2

    checks: list[dict[str, Any]] = []
    all_ok = True
    for kind in selected:
        connector = connectors.get(kind)
        if connector is None:
            checks.append(
                {
                    "provider": kind,
                    "ok": False,
                    "api": False,
                    "ssh_key": False,
                    "image": False,
                    "offers": 0,
                    "private_key": False,
                    "notes": ["provider is not configured"],
                }
            )
            all_ok = False
            continue
        image = workload.image_for(kind)
        try:
            result = connector.check(image=image)
        except Exception as exc:  # noqa: BLE001 - a check must not crash the CLI
            checks.append(
                {
                    "provider": kind,
                    "ok": False,
                    "api": False,
                    "ssh_key": False,
                    "image": False,
                    "offers": 0,
                    "private_key": False,
                    "notes": [f"{type(exc).__name__}: {exc}"[:300]],
                }
            )
            all_ok = False
            continue

        private_key = settings.ssh_key_for(kind)
        private_key_ok = bool(private_key and Path(private_key).is_file())
        image_ok = result.image_ok if result.image_ok is not None else bool(image)
        ok = result.api_ok and result.ssh_key_ok and image_ok and private_key_ok
        notes = list(result.notes)
        if not private_key_ok:
            notes.append("private SSH key file is missing or unreadable")
        if result.offers == 0:
            notes.append("no current available offers; capacity may be exhausted")
        checks.append(
            {
                "provider": kind,
                "ok": ok,
                "api": result.api_ok,
                "ssh_key": result.ssh_key_ok,
                "image": image_ok,
                "offers": result.offers,
                "private_key": private_key_ok,
                "notes": notes,
            }
        )
        all_ok = all_ok and ok

    if as_json:
        print(
            json.dumps(
                {"ok": all_ok, "workload": workload_name, "checks": checks}, indent=2
            )
        )
    else:
        for item in checks:
            print(f"{item['provider']}: {'OK' if item['ok'] else 'FAILED'}")
            print(f"  API:         {'ok' if item['api'] else 'failed'}")
            print(f"  SSH key:     {'ok' if item['ssh_key'] else 'missing'}")
            print(f"  image:       {'ok' if item['image'] else 'missing'}")
            print(f"  offers:      {item['offers']}")
            print(f"  private key: {'ok' if item['private_key'] else 'missing'}")
            for note in item["notes"]:
                print(f"  note: {note}")
    return 0 if all_ok else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gpu-lease", description="GPU session control plane")
    parser.add_argument("--log-level", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="run API and worker in one process")
    sub.add_parser("worker", help="run only the worker loop")
    sub.add_parser("api", help="run only the HTTP API")

    launch = sub.add_parser("launch", help="reserve and launch a session")
    launch.add_argument("--workload", required=True)
    launch.add_argument("--purpose", required=True)
    launch.add_argument("--gpu", default="auto")
    launch.add_argument("--providers", default="")
    launch.add_argument("--volume-gb", type=int, default=None)
    launch.add_argument("--ttl-minutes", type=int, default=None)
    launch.add_argument("--intent-id", default=None)

    sub.add_parser("list", help="list sessions")
    status = sub.add_parser("status", help="show one session")
    status.add_argument("session_id")
    capacity = sub.add_parser("capacity", help="show cheapest-first offers")
    capacity.add_argument("--workload", required=True)
    capacity.add_argument("--gpu", default="auto")
    capacity.add_argument("--providers", default="")
    capacity.add_argument("--volume-gb", type=int, default=None)

    check = sub.add_parser(
        "check",
        help="read-only check of provider API access, SSH key, image, and capacity",
    )
    check.add_argument("--provider", default="")
    check.add_argument("--workload", default="gpu-base")
    check.add_argument("--json", action="store_true")

    mark = sub.add_parser("mark-safe", help="mark a desktop workspace safe to delete")
    mark.add_argument("session_id")
    mark.add_argument("--note", default="")

    shutdown = sub.add_parser("shutdown", help="request a session shutdown")
    shutdown.add_argument("session_id")
    shutdown.add_argument("--reason", default="owner_request")
    shutdown.add_argument("--force", action="store_true")

    cancel = sub.add_parser("cancel-shutdown", help="cancel a shutdown before deletion")
    cancel.add_argument("session_id")
    cancel.add_argument("--reason", default="owner_cancel")

    inventory = sub.add_parser(
        "confirm-inventory",
        help="accept the storage inventory of a shutdown blocked on an empty or partial inventory",
    )
    inventory.add_argument("session_id")
    inventory.add_argument("--note", default="")

    reconcile = sub.add_parser("reconcile", help="force one read-only create reconciliation")
    reconcile.add_argument("session_id")

    abandon = sub.add_parser("abandon", help="release a session with no remote resource")
    abandon.add_argument("session_id")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, (args.log_level or os.environ.get("GPU_LEASE_LOG_LEVEL", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_environment()
    if args.command == "check":
        return run_provider_check(
            settings,
            provider=args.provider,
            workload_name=args.workload,
            as_json=args.json,
        )
    store, kernel = build_runtime(settings)

    try:
        if args.command == "serve":
            app = create_app(kernel, store, settings)
            worker = WorkerLoop(
                kernel,
                interval=settings.worker_interval_seconds,
                lock_path=settings.data_root / "worker.lock",
            )
            worker.start()
            import uvicorn

            uvicorn.run(app, host=settings.bind_host, port=settings.port, log_level=settings.log_level.lower())
            return 0
        if args.command == "worker":
            WorkerLoop(
                kernel,
                interval=settings.worker_interval_seconds,
                lock_path=settings.data_root / "worker.lock",
            ).run_forever()
            return 0
        if args.command == "api":
            app = create_app(kernel, store, settings)
            import uvicorn

            uvicorn.run(app, host=settings.bind_host, port=settings.port, log_level=settings.log_level.lower())
            return 0
        if args.command == "launch":
            intent_id = args.intent_id or str(uuid.uuid4())
            intent = kernel.launch(
                LaunchRequest(
                    workload=args.workload,
                    purpose=args.purpose,
                    intent_id=intent_id,
                    gpu=args.gpu,
                    providers=tuple(item.strip() for item in args.providers.split(",") if item.strip()),
                    volume_gb=args.volume_gb,
                    ttl_minutes=args.ttl_minutes or settings.default_ttl_minutes,
                )
            )
            print(json.dumps({"session_id": intent.session_id, "created": intent.created}, indent=2))
            return 0
        if args.command == "capacity":
            result = kernel.offers(
                LaunchRequest(
                    workload=args.workload,
                    purpose="capacity probe",
                    intent_id=str(uuid.uuid4()),
                    gpu=args.gpu,
                    providers=tuple(item.strip() for item in args.providers.split(",") if item.strip()),
                    volume_gb=args.volume_gb,
                )
            )
            print(json.dumps({"offers": [item.to_public() for item in result.offers], "errors": result.errors}, indent=2))
            return 0
        if args.command == "list":
            print(json.dumps(store.list_sessions(), indent=2, default=str))
            return 0
        if args.command == "status":
            print(json.dumps(kernel.status(args.session_id), indent=2, default=str))
            return 0
        if args.command == "mark-safe":
            print(json.dumps({"marked": kernel.mark_safe(args.session_id, args.note)}))
            return 0
        if args.command == "shutdown":
            shutdown_id = kernel.request_shutdown(
                args.session_id,
                reason=args.reason,
                force=args.force,
                forced_by="cli" if args.force else None,
            )
            print(json.dumps({"shutdown_id": shutdown_id}))
            return 0
        if args.command == "cancel-shutdown":
            kernel.cancel_shutdown(args.session_id, reason=args.reason)
            print(json.dumps({"cancelled": True}))
            return 0
        if args.command == "confirm-inventory":
            print(json.dumps(kernel.confirm_inventory(args.session_id, args.note)))
            return 0
        if args.command == "reconcile":
            print(json.dumps(kernel.reconcile(args.session_id), indent=2, default=str))
            return 0
        if args.command == "abandon":
            kernel.abandon(args.session_id)
            print(json.dumps({"abandoned": True}))
            return 0
    except (NoCapacity, CapacityExceeded, IntentConflict, StateConflict, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
