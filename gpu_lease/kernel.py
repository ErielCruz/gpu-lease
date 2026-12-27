"""Launch, provision, reconcile, and fail-closed shutdown orchestration."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from gpu_lease.config import Settings
from gpu_lease.models import (
    LaunchCandidate,
    LaunchRequest,
    ProvisionContext,
    SessionContext,
    Workload,
)
from gpu_lease.planner import PlannerResult, build_offers
from gpu_lease.providers.base import (
    LaunchSpec,
    ProviderError,
    ProviderErrorKind,
    ProviderPod,
    normalize_gpu_model,
    permitted_gpu_models,
    provider_enabled,
    provider_gpu_id,
)
from gpu_lease.ssh import SSHError, SSHTransport, ensure_host_key, pinned_host_key
from gpu_lease.store import (
    CommandClaim,
    IntentConflict,
    Store,
    TERMINAL_SESSION_STATES,
    USED_INTENT_MESSAGE,
)

_logger = logging.getLogger(__name__)

TransportFactory = Callable[[str, Mapping[str, Any], Any], Any]

# The cheapest candidate is the preferred GPU (currently the only offered one,
# the RTX A4000 on Hyperstack). A transient stock refusal is retried with these
# delays before the candidate budget is exhausted. The delays are short and
# bounded; the count is the length of the schedule.
CREATE_RETRY_DELAYS = (20, 30, 35, 45, 60)

# A create can succeed and the provider can still fail the machine before SSH
# (for example a Hyperstack VM that reaches ERROR during BUILD). Retry the same
# candidate this many times before marking it exhausted.
MAX_BOOT_ATTEMPTS = 3


class KernelError(RuntimeError):
    pass


class UnknownWorkload(KernelError):
    pass


class NoCapacity(KernelError):
    pass


class Kernel:
    def __init__(
        self,
        *,
        store: Store,
        settings: Settings,
        providers: Mapping[str, Any],
        workloads: Mapping[str, Workload],
        transport_factory: TransportFactory | None = None,
        worker_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.providers = dict(providers)
        self.workloads = dict(workloads)
        self.worker_id = worker_id or f"gpu-lease:{uuid.uuid4().hex[:8]}"
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.transport_factory = transport_factory or self._default_transport
        self._last_event_prune: str | None = None

    # --------------------------------------------------------------- public

    def offers(self, request: LaunchRequest) -> PlannerResult:
        workload = self._workload(request.workload)
        return build_offers(
            connectors=self.providers,
            provider_settings=self.settings.providers,
            workload=workload,
            gpu=request.gpu,
            providers=request.providers,
            volume_gb=request.volume_gb,
        )

    def launch(self, request: LaunchRequest):
        workload = self._workload(request.workload)
        existing = self.store.get_launch_intent(request.intent_id)
        if existing is not None:
            payload = self.store.get_launch_payload(request.intent_id) or {}
            expected = {
                "workload": workload.name,
                "purpose": request.purpose,
                "ttl_seconds": request.ttl_minutes * 60,
            }
            for key, value in expected.items():
                if payload.get(key) != value:
                    raise IntentConflict(
                        "launch intent was reused with different data"
                    )
            if (
                request.volume_gb is not None
                and payload.get("volume_gb") != request.volume_gb
            ):
                raise IntentConflict("launch intent was reused with different data")
            stored_request = payload.get("request")
            if isinstance(stored_request, dict):
                if stored_request.get("gpu") != request.gpu:
                    raise IntentConflict("launch intent was reused with different data")
                if tuple(stored_request.get("providers") or ()) != tuple(request.providers):
                    raise IntentConflict("launch intent was reused with different data")
            session = self.store.get_session(existing.session_id)
            if session is None or session["state"] in TERMINAL_SESSION_STATES:
                # The intent was consumed and its session is over. Replaying it
                # must never look like a queued launch.
                raise IntentConflict(USED_INTENT_MESSAGE)
            return existing
        self._check_hyperstack_policy(request, workload)
        result = build_offers(
            connectors=self.providers,
            provider_settings=self.settings.providers,
            workload=workload,
            gpu=request.gpu,
            providers=request.providers,
            volume_gb=request.volume_gb,
        )
        if not result.offers:
            detail = "; ".join(result.errors) or "no permitted GPU is available"
            raise NoCapacity(detail)
        candidates = [offer.candidate for offer in result.offers]
        volume = candidates[0].storage_size_gb
        intent = self.store.reserve_launch(
            workload=workload.name,
            purpose=request.purpose,
            intent_id=request.intent_id,
            candidates=candidates,
            ttl_seconds=request.ttl_minutes * 60,
            volume_gb=volume,
            request_meta={"gpu": request.gpu, "providers": list(request.providers)},
            now=self._now(),
        )
        session = self.store.get_session(intent.session_id)
        candidate = candidates[0]
        self._event(
            intent.session_id,
            "session_reserved",
            f"reserved {workload.name} on {candidate.provider_kind}/{candidate.gpu_model}",
            phase="launch",
            outcome="reserved",
            state=session["state"] if session else "reserved",
            workload=workload.name,
            provider=candidate.provider_kind,
            gpu_model=candidate.gpu_model,
            hourly_rate=candidate.hourly_rate,
            currency=candidate.currency,
            storage_gb=candidate.storage_size_gb,
            ttl_seconds=request.ttl_minutes * 60,
        )
        return intent

    def run_once(self) -> bool:
        progressed = False
        self._prune_events_if_due()
        for shutdown_id in self.store.expire_ttl(
            force=self.settings.ttl_force, now=self._now()
        ):
            shutdown = self.store.get_shutdown(shutdown_id)
            session = (
                self.store.get_session(shutdown["session_id"])
                if shutdown is not None
                else None
            )
            self._event(
                shutdown["session_id"] if shutdown is not None else None,
                "ttl_shutdown_requested",
                "TTL elapsed; shutdown requested",
                phase="shutdown",
                outcome="requested",
                reason_code="ttl",
                state=session["state"] if session else None,
                provider=session["provider_kind"] if session else None,
                workload=session["workload"] if session else None,
                session_age_seconds=(
                    _seconds_since(session.get("created_at"), self._now())
                    if session
                    else None
                ),
            )
            progressed = True

        for session_id in self.store.expire_unbound_ttl(now=self._now()):
            session = self.store.get_session(session_id)
            self._event(
                session_id,
                "ttl_unbound_abandoned",
                "TTL elapsed before a provider resource was bound",
                phase="launch",
                outcome="abandoned",
                reason_code="ttl",
                state=session["state"] if session else "failed",
                provider=session["provider_kind"] if session else None,
                workload=session["workload"] if session else None,
                session_age_seconds=(
                    _seconds_since(session.get("created_at"), self._now())
                    if session
                    else None
                ),
            )
            progressed = True

        for shutdown in self.store.list_workable_shutdowns(limit=100):
            try:
                self._run_shutdown(shutdown["id"])
            except Exception:  # noqa: BLE001 - one shutdown must not block the rest
                _logger.exception("shutdown pass failed for %s", shutdown["id"])
            progressed = True

        claim = self.store.claim_command(
            self.worker_id, lease_seconds=3600, now=self._now()
        )
        if claim is not None:
            if claim.kind == "launch":
                self._process_launch(claim)
            elif claim.kind == "provision":
                self._process_provision(claim)
            else:
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error=f"unsupported command kind: {claim.kind}",
                    now=self._now(),
                )
            progressed = True
        return progressed

    def recover_stale_claims(self) -> int:
        """Release claims left by a dead worker; run once at worker startup.

        The worker lock guarantees a single worker per database, so any claim
        still held at startup belongs to a process that died. Without this, a
        crashed worker's launch or shutdown stalls until its lease expires.
        """
        released = self.store.release_stale_claims(now=self._now())
        if released:
            self._event(
                None,
                "stale_claims_released",
                "released claims left by a dead worker",
                phase="worker",
                outcome="recovered",
                command_count=released,
            )
        return released

    def status(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KernelError("session does not exist")
        shutdown = self.store.get_shutdown_for_session(session_id)
        return {
            "session": _public_session(session),
            "ssh": self._ssh_facts(session),
            "shutdown": _public_shutdown(shutdown) if shutdown else None,
            "events": self.store.list_events(session_id=session_id, limit=50),
        }

    def _ssh_facts(self, session: Mapping[str, Any]) -> dict[str, Any] | None:
        """Machine facts the client needs to reach a leased machine.

        ``private_key`` is the path to the key pair the service already uses;
        its public half is registered with every configured provider, so a
        client never generates or uploads one. Only the path is published, not
        key material. The client enrolls the pinned host key in its own trust
        store and opens its own tunnels and job transports; provider access
        stays here.
        """
        remote_id = session.get("remote_id")
        if not remote_id:
            return None
        provider = self.providers.get(session["provider_kind"])
        if provider is None:
            return None
        try:
            connection = provider.connection(remote_id)
        except Exception:  # noqa: BLE001 - facts are advisory, status stays useful
            return None
        if connection is None:
            return None
        alias = connection.host_key_alias or (
            connection.host
            if connection.port == 22
            else f"[{connection.host}]:{connection.port}"
        )
        key = self.settings.ssh_key_for(session["provider_kind"])
        return {
            "host": connection.host,
            "port": connection.port,
            "username": connection.username,
            "ready": connection.ready,
            "host_key_alias": alias,
            "host_key": pinned_host_key(self.settings.ssh_known_hosts, alias),
            "private_key": str(key) if key else None,
        }

    def reconcile(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KernelError("session does not exist")
        if session["state"] != "create_uncertain":
            raise KernelError("session is not awaiting reconciliation")
        command = self.store.get_latest_command(session_id, "launch")
        if command is None or command["state"] != "reconciliation_required":
            raise KernelError("launch command is not awaiting reconciliation")
        self.store.requeue_reconciliation(command["id"], next_at=self._now(), now=self._now())
        self._event(
            session_id,
            "create_reconcile_requested",
            "create reconciliation requested",
            phase="launch",
            outcome="reconcile",
            state=session["state"],
            workload=session["workload"],
            provider=session["provider_kind"],
        )
        return {"state": "queued"}

    def mark_safe(self, session_id: str, note: str) -> bool:
        marked = self.store.mark_safe_to_delete(session_id, note, now=self._now())
        if marked:
            self._event(
                session_id,
                "safe_to_delete_marked",
                "workspace marked safe to delete",
                phase="shutdown",
                outcome="ready",
                safety_ok=True,
            )
        return marked

    def renew(self, session_id: str) -> dict[str, Any]:
        """Slide the lease window: the client's durable 'still in use' signal."""
        expires_at = self.store.renew_lease(session_id, now=self._now())
        session = self.store.get_session(session_id)
        self._event(
            session_id,
            "lease_renewed",
            "lease window extended",
            phase="run",
            outcome="renewed",
            state=session["state"] if session else None,
            lease_expires_at=expires_at,
        )
        return {
            "session_id": session_id,
            "state": session["state"] if session else None,
            "lease_expires_at": expires_at,
        }

    def adopt(
        self,
        *,
        provider_kind: str,
        remote_id: str,
        workload: str,
        purpose: str,
        account_ref: str | None = None,
        gpu_model: str | None = None,
        volume_gb: int | None = None,
        ttl_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Bind an operator-created remote resource (console VM) to a session.

        The machine is inspected first so the session records real facts;
        provisioning then runs through the normal workload plugin path.
        """
        workload_obj = self._workload(workload)
        if not provider_enabled(provider_kind):
            raise KernelError(f"provider is disabled: {provider_kind}")
        provider = self.providers.get(provider_kind)
        if provider is None:
            raise KernelError(f"provider is not configured: {provider_kind}")
        if not purpose.strip():
            raise KernelError("purpose must not be empty")
        try:
            pod = provider.inspect(str(remote_id))
        except Exception as exc:  # noqa: BLE001
            raise KernelError(f"could not inspect the remote resource: {type(exc).__name__}") from exc
        if pod is None:
            raise KernelError("the remote resource does not exist")
        permitted = workload_obj.gpu_models(provider_kind)
        if pod.gpu_model and not any(
            normalize_gpu_model(pod.gpu_model) == normalize_gpu_model(name)
            for name in permitted
        ):
            raise KernelError(
                f"the remote resource GPU ({pod.gpu_model}) is not permitted for {workload}"
            )
        if gpu_model and not any(
            normalize_gpu_model(gpu_model) == normalize_gpu_model(name) for name in permitted
        ):
            raise KernelError(f"GPU model is not permitted for {workload}")
        ttl = ttl_minutes or self.settings.default_ttl_minutes
        if not 15 <= ttl <= 1440:
            raise KernelError("ttl_minutes must be between 15 and 1440")
        try:
            size = workload_obj.normalize_volume(provider_kind, volume_gb)
        except ValueError as exc:
            raise KernelError(str(exc)) from exc
        settings = self.settings.providers.get(provider_kind)
        session_id = self.store.adopt_session(
            provider_kind=provider_kind,
            account_ref=account_ref or (settings.account_ref if settings else "default"),
            remote_id=str(remote_id),
            workload=workload_obj.name,
            purpose=purpose.strip(),
            volume_gb=size,
            storage_size_gb=pod.volume_gb or size,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            ttl_seconds=ttl * 60,
            now=self._now(),
        )
        self.store.enqueue_command(
            session_id=session_id, kind="provision", payload={}, now=self._now()
        )
        session = self.store.get_session(session_id)
        self._event(
            session_id,
            "session_adopted",
            f"adopted a {provider_kind} resource",
            phase="adopt",
            outcome="success",
            state=session["state"] if session else "starting",
            workload=workload_obj.name,
            provider=provider_kind,
            gpu_model=pod.gpu_model,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            storage_gb=size,
            ttl_seconds=ttl * 60,
        )
        return {
            "session_id": session_id,
            "state": session["state"] if session else "starting",
            "created": True,
        }

    def confirm_inventory(self, session_id: str, note: str) -> dict[str, Any]:
        """Owner override for a shutdown blocked on an empty or partial inventory."""
        session = self.store.get_session(session_id)
        if session is None:
            raise KernelError("session does not exist")
        shutdown = self.store.get_active_shutdown_for_session(session_id)
        if shutdown is None:
            raise KernelError("no active shutdown is awaiting an inventory")
        self.store.confirm_inventory(shutdown["id"], note=note, now=self._now())
        self._event(
            session_id,
            "inventory_confirmed",
            "owner confirmed the storage inventory",
            phase="shutdown",
            outcome="ready",
            inventory_complete=True,
        )
        return {"shutdown_id": shutdown["id"], "inventory_complete": True}

    def request_shutdown(
        self,
        session_id: str,
        *,
        reason: str,
        force: bool,
        forced_by: str | None,
    ) -> str:
        session = self.store.get_session(session_id)
        existing = self.store.get_active_shutdown_for_session(session_id)
        shutdown_id = self.store.request_shutdown(
            session_id,
            reason=reason,
            force=force,
            forced_by=forced_by,
            now=self._now(),
        )
        self._event(
            session_id,
            "shutdown_requested" if existing is None else "shutdown_request_repeated",
            "shutdown requested" if existing is None else "shutdown already in progress",
            phase="shutdown",
            outcome="requested" if existing is None else "already_requested",
            reason_code=reason,
            force=force,
            state=session["state"] if session else None,
            provider=session["provider_kind"] if session else None,
            workload=session["workload"] if session else None,
            session_age_seconds=(
                _seconds_since(session.get("created_at"), self._now())
                if session
                else None
            ),
        )
        return shutdown_id

    def shutdown_status(self, session_id: str) -> dict[str, Any] | None:
        shutdown = self.store.get_shutdown_for_session(session_id)
        return _public_shutdown(shutdown) if shutdown else None

    def abandon(self, session_id: str) -> None:
        session = self.store.get_session(session_id)
        self.store.abandon_session(session_id, now=self._now())
        self._event(
            session_id,
            "session_abandoned",
            "session abandoned",
            phase="launch",
            outcome="abandoned",
            state=session["state"] if session else "failed",
            provider=session["provider_kind"] if session else None,
            workload=session["workload"] if session else None,
        )

    def cancel_shutdown(self, session_id: str, *, reason: str = "owner_cancel") -> None:
        shutdown = self.store.get_shutdown_for_session(session_id)
        if shutdown is None:
            raise KernelError("shutdown does not exist")
        self.store.cancel_shutdown(shutdown["id"], detail=reason, now=self._now())
        self._event(
            session_id,
            "shutdown_cancelled",
            "shutdown cancelled",
            phase="shutdown",
            outcome="cancelled",
            reason_code=reason,
        )
        session = self.store.get_session(session_id)
        if session is not None and session["state"] == "starting":
            self.store.enqueue_command(
                session_id=session_id, kind="provision", payload={}, now=self._now()
            )

    def resolve_cleanup(
        self,
        session_id: str,
        *,
        release: bool,
        force: bool,
        note: str,
    ) -> None:
        shutdown = self.store.get_shutdown_for_session(session_id)
        if shutdown is None or shutdown["state"] != "cleanup_uncertain":
            raise KernelError("shutdown is not cleanup_uncertain")
        session = self.store.get_session(session_id)
        if session is None:
            raise KernelError("session does not exist")
        provider = self.providers.get(session["provider_kind"])
        if provider is None:
            raise KernelError("provider is not configured")
        if release:
            if not shutdown.get("inventory_complete"):
                raise KernelError(
                    "storage inventory is incomplete; complete the inventory before release"
                )
            remote_id = session.get("remote_id")
            if remote_id:
                try:
                    pod = provider.inspect(remote_id)
                except Exception as exc:  # noqa: BLE001
                    raise KernelError(
                        f"could not confirm absence: {type(exc).__name__}"
                    ) from exc
                if pod is not None and pod.state not in {"terminated", "deleted"}:
                    raise KernelError("remote resource still exists; absence is not confirmed")
            for resource in self.store.get_inventory(shutdown["id"]):
                if resource["deletion_state"] == "deleted":
                    continue
                if resource["deleted_with_pod"]:
                    self.store.set_storage_state(
                        shutdown["id"],
                        resource["storage_id"],
                        state="deleted",
                        evidence="operator confirmed VM absence",
                        now=self._now(),
                    )
                    continue
                if resource["shared"]:
                    raise KernelError("shared storage requires manual cleanup")
                if not force:
                    raise KernelError(
                        "independent storage remains; retry with force after manual cleanup"
                    )
                try:
                    deletion = provider.delete_storage(resource["storage_id"])
                except Exception as exc:  # noqa: BLE001
                    raise KernelError(
                        f"storage deletion failed: {type(exc).__name__}"
                    ) from exc
                if not deletion.absence_confirmed:
                    raise KernelError("storage deletion was not confirmed absent")
                self.store.set_storage_state(
                    shutdown["id"],
                    resource["storage_id"],
                    state="deleted",
                    evidence=deletion.evidence,
                    now=self._now(),
                )
        self.store.resolve_cleanup(
            shutdown["id"], release=release, detail=note, now=self._now()
        )

    def retry_provision(self, session_id: str) -> None:
        if not self.store.reset_session_to_starting(session_id, now=self._now()):
            raise KernelError("session is not retryable for provisioning")
        self.store.enqueue_command(
            session_id=session_id, kind="provision", payload={}, now=self._now()
        )
        self._event(
            session_id,
            "provision_retry_requested",
            "provisioning retry requested",
            phase="provision",
            outcome="retry",
            state="starting",
        )

    def resolve_create(
        self,
        session_id: str,
        *,
        release: bool,
        provider_id: str | None,
        note: str,
    ) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KernelError("session does not exist")
        if session["state"] not in {"needs_attention", "create_uncertain"} or session.get("remote_id"):
            raise KernelError("session is not an unbound unresolved session")
        command = self.store.get_latest_command(session_id, "launch")
        if command is None:
            raise KernelError("launch command is missing")
        payload = json.loads(command["payload"])
        attempt = payload.get("attempt")
        if not isinstance(attempt, dict):
            raise KernelError("launch attempt is missing")
        candidate = LaunchCandidate.from_dict(attempt)
        provider = self.providers.get(candidate.provider_kind)
        if provider is None:
            raise KernelError("provider is not configured")
        spec = self._spec(session, candidate, command.get("intent_id"))
        match = self._find_marker(provider, spec)
        pods = [] if match is None else (match if isinstance(match, list) else [match])
        if release:
            if pods:
                raise KernelError("provider resource still matches the launch marker")
            attempted_at = payload.get("create_attempted_at") or command.get("created_at")
            if isinstance(attempted_at, str):
                elapsed = _seconds_between(attempted_at, self._now())
                if elapsed < 300:
                    raise KernelError(
                        "create attempt is still inside the 5-minute absence grace window"
                    )
            self.store.release_orphan_launch(session_id, note=note, now=self._now())
            self._event(
                session_id,
                "orphan_launch_released",
                "orphan launch released",
                phase="launch",
                outcome="released",
                state="failed",
                workload=session["workload"],
                provider=session["provider_kind"],
            )
            return {"state": "released"}
        if provider_id:
            selected = next((pod for pod in pods if pod.provider_id == provider_id), None)
            if selected is None:
                raise KernelError("provider resource is not in the marker set")
            pods = [selected]
        if len(pods) != 1:
            raise KernelError("select exactly one provider resource")
        pod = pods[0]
        self.store.bind_session(
            session_id,
            remote_id=pod.provider_id,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            storage_size_gb=pod.volume_gb or spec.volume_gb,
            state="needs_attention" if not self._matches_launch(pod, spec, candidate.provider_kind) else "starting",
            now=self._now(),
        )
        bound = self._matches_launch(pod, spec, candidate.provider_kind)
        if bound:
            self.store.enqueue_command(session_id=session_id, kind="provision", payload={}, now=self._now())
        self._event(
            session_id,
            "create_resolved",
            "create resolved",
            phase="launch",
            outcome="success" if bound else "review",
            state="starting" if bound else "needs_attention",
            workload=session["workload"],
            provider=candidate.provider_kind,
            gpu_model=pod.gpu_model,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            storage_gb=pod.volume_gb or spec.volume_gb,
        )
        return {"state": "bound", "provider_id": pod.provider_id}

    # --------------------------------------------------------------- launch

    def _process_launch(self, claim: CommandClaim) -> None:
        session = self.store.get_session(claim.session_id)
        if session is None:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="session disappeared",
                now=self._now(),
            )
            return

        payload = dict(claim.payload)
        if (
            claim.state == "reconciliation_required"
            or payload.get("create_attempted")
            or payload.get("reconcile")
        ):
            self._reconcile_claim(claim, session, payload)
            return

        candidates = []
        for item in payload.get("candidates", []):
            if not isinstance(item, dict):
                continue
            candidate = LaunchCandidate.from_dict(item)
            if not provider_enabled(candidate.provider_kind):
                continue
            allowed = {
                name.upper() for name in permitted_gpu_models(candidate.provider_kind)
            }
            if candidate.gpu_model.upper() not in allowed:
                continue
            candidates.append(candidate)
        if not candidates:
            self._fail_launch(claim, "launch command has no permitted candidates")
            return

        retries = dict(payload.get("candidate_retries") or {})
        exhausted = set(payload.get("exhausted_candidates") or [])
        boot_failures = payload.get("boot_failures") or {}
        errors: list[str] = [
            f"{key}: {boot_failures.get(key, 'launch attempts exhausted')}"
            for key in sorted(exhausted)
        ] if isinstance(boot_failures, dict) else []
        skip_providers: set[str] = set()
        for index, candidate in enumerate(candidates):
            key = f"{candidate.provider_kind}/{candidate.gpu_model}"
            if candidate.provider_kind in skip_providers or key in exhausted:
                continue
            if index == 0 and retries.get(key, 0) >= len(CREATE_RETRY_DELAYS):
                # The preferred candidate has used its retry budget; stop trying
                # it and fall through to any remaining candidate.
                exhausted.add(key)
                payload["exhausted_candidates"] = sorted(exhausted)
                self.store.update_command_payload(
                    claim.command_id, claim.claim_token, payload, now=self._now()
                )
                continue
            provider = self.providers.get(candidate.provider_kind)
            if provider is None:
                errors.append(f"{candidate.provider_kind}: not configured")
                continue
            try:
                self.store.rebind_session_provider(
                    claim.session_id,
                    provider_kind=candidate.provider_kind,
                    account_ref=candidate.account_ref,
                    storage_size_gb=candidate.storage_size_gb,
                    now=self._now(),
                )
            except Exception as exc:  # noqa: BLE001
                self._fail_launch(claim, f"provider rebind failed: {exc}")
                return

            spec = self._spec(session, candidate, claim.intent_id)
            payload["attempt"] = candidate.to_dict()
            payload["create_attempted"] = True
            payload["create_attempted_at"] = self._now()
            payload["reconcile_deadline"] = _after(self._now(), 900)
            self.store.update_command_payload(
                claim.command_id, claim.claim_token, payload, now=self._now()
            )
            try:
                pod = provider.create(
                    spec,
                    idempotency_key=claim.intent_id or claim.session_id,
                )
            except ProviderError as exc:
                if exc.outcome_uncertain:
                    self.store.mark_create_uncertain(
                        claim.session_id, reason=str(exc), now=self._now()
                    )
                    self.store.finish_command(
                        claim.command_id,
                        claim.claim_token,
                        outcome="reconciliation_required",
                        error=f"create outcome uncertain: {exc}",
                        next_at=_after(self._now(), 30),
                        now=self._now(),
                    )
                    self._event(
                        claim.session_id,
                        "launch_uncertain",
                        "provider create outcome is uncertain",
                        phase="launch",
                        outcome="uncertain",
                        state="create_uncertain",
                        workload=session["workload"] if session else None,
                        provider=candidate.provider_kind,
                        gpu_model=candidate.gpu_model,
                        error_type=type(exc).__name__,
                        launch_seconds=(
                            _seconds_since(session.get("created_at"), self._now())
                            if session
                            else None
                        ),
                    )
                    return
                errors.append(f"{candidate.provider_kind}/{candidate.gpu_model}: {exc}")
                # The provider rejected the create outright: nothing was
                # created. Record that outcome so a crash while trying the
                # remaining candidates cannot strand reconciliation on an
                # attempt that definitely did not happen.
                payload["create_attempted"] = False
                payload["create_definite_failure"] = {
                    "candidate": candidate.to_dict(),
                    "error": str(exc)[:500],
                }
                self.store.update_command_payload(
                    claim.command_id, claim.claim_token, payload, now=self._now()
                )
                hard_failure = exc.kind in {
                    ProviderErrorKind.AUTHENTICATION,
                    ProviderErrorKind.AUTHORIZATION,
                    ProviderErrorKind.BILLING,
                    ProviderErrorKind.INVALID_REQUEST,
                }
                # Retry the preferred (first, cheapest) candidate a few times
                # so a transient stock refusal does not immediately exhaust
                # the launch plan.
                if (
                    index == 0
                    and exc.retryable
                    and not hard_failure
                    and retries.get(key, 0) < len(CREATE_RETRY_DELAYS)
                ):
                    retries[key] = retries.get(key, 0) + 1
                    payload["candidate_retries"] = retries
                    self.store.update_command_payload(
                        claim.command_id, claim.claim_token, payload, now=self._now()
                    )
                    delay = CREATE_RETRY_DELAYS[retries[key] - 1]
                    self._event(
                        claim.session_id,
                        "launch_retry",
                        "retrying the preferred GPU",
                        phase="launch",
                        outcome="retry",
                        state=session["state"] if session else None,
                        workload=session["workload"] if session else None,
                        provider=candidate.provider_kind,
                        gpu_model=candidate.gpu_model,
                        attempt=retries[key],
                        attempt_limit=len(CREATE_RETRY_DELAYS),
                        retry_delay_seconds=delay,
                        error_type=type(exc).__name__,
                    )
                    self.store.finish_command(
                        claim.command_id,
                        claim.claim_token,
                        outcome="pending",
                        next_at=_after(self._now(), delay),
                        now=self._now(),
                    )
                    return
                exhausted.add(key)
                payload["exhausted_candidates"] = sorted(exhausted)
                self.store.update_command_payload(
                    claim.command_id, claim.claim_token, payload, now=self._now()
                )
                if hard_failure:
                    # A bad credential, billing problem, or rejected request
                    # will not improve on another candidate from the same
                    # provider. Skip the provider's remaining candidates and
                    # continue with the next provider.
                    skip_providers.add(candidate.provider_kind)
                continue

            if not self._matches_launch(pod, spec, candidate.provider_kind):
                self.store.bind_session(
                    claim.session_id,
                    remote_id=pod.provider_id,
                    hourly_rate=pod.hourly_rate,
                    currency=pod.currency,
                    storage_size_gb=spec.volume_gb,
                    state="needs_attention",
                    now=self._now(),
                )
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error="provider resource did not match the requested launch",
                    now=self._now(),
                )
                return

            self._bind_and_provision(
                session,
                pod,
                candidate,
                spec,
                command_id=claim.command_id,
                claim=claim,
            )
            return

        self._fail_launch(claim, "all launch candidates failed: " + "; ".join(errors))

    def _reconcile_claim(
        self, claim: CommandClaim, session: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> None:
        attempt = payload.get("attempt")
        if not isinstance(attempt, dict):
            self.store.set_session_state(
                claim.session_id,
                "needs_attention",
                failure_reason="reconciliation attempt is missing; manual review required",
                now=self._now(),
            )
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="reconciliation attempt is missing; reservation retained for manual review",
                now=self._now(),
            )
            return
        candidate = LaunchCandidate.from_dict(attempt)
        provider = self.providers.get(candidate.provider_kind)
        if provider is None:
            self.store.set_session_state(
                claim.session_id,
                "needs_attention",
                failure_reason="reconciliation provider is not configured",
                now=self._now(),
            )
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="reconciliation provider is not configured; reservation retained",
                now=self._now(),
            )
            return
        spec = self._spec(session, candidate, claim.intent_id)
        match = self._find_marker(provider, spec)
        if match is None:
            deadline = payload.get("reconcile_deadline")
            if isinstance(deadline, str) and self._now() >= deadline:
                self.store.set_session_state(
                    claim.session_id,
                    "needs_attention",
                    failure_reason="create reconciliation deadline expired",
                    now=self._now(),
                )
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error="create reconciliation deadline expired; reservation retained",
                    now=self._now(),
                )
                return
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="reconciliation_required",
                error="no provider resource matches the launch marker yet",
                next_at=_after(self._now(), 60),
                now=self._now(),
            )
            return
        if isinstance(match, list):
            self.store.set_session_state(
                claim.session_id,
                "needs_attention",
                failure_reason="multiple provider resources match the launch marker",
                now=self._now(),
            )
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="multiple provider resources match the launch marker",
                now=self._now(),
            )
            return
        if not self._matches_launch(match, spec, candidate.provider_kind):
            self.store.bind_session(
                claim.session_id,
                remote_id=match.provider_id,
                hourly_rate=match.hourly_rate,
                currency=match.currency,
                storage_size_gb=match.volume_gb or spec.volume_gb,
                state="needs_attention",
                now=self._now(),
            )
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="reconciled provider resource does not match the launch; bound for review",
                now=self._now(),
            )
            return
        current = self.store.get_session(claim.session_id)
        if current is not None and current.get("remote_id"):
            if current["remote_id"] != match.provider_id:
                self.store.set_session_state(
                    claim.session_id,
                    "needs_attention",
                    failure_reason="session is bound to a different provider resource",
                    now=self._now(),
                )
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error="session is bound to a different provider resource",
                    now=self._now(),
                )
                return
            if current["state"] == "starting":
                self.store.enqueue_command(
                    session_id=claim.session_id,
                    kind="provision",
                    payload={},
                    now=self._now(),
                )
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="succeeded",
                result={"provider_id": match.provider_id, "already_bound": True},
                now=self._now(),
            )
            return
        self.store.bind_session(
            claim.session_id,
            remote_id=match.provider_id,
            hourly_rate=match.hourly_rate,
            currency=match.currency,
            storage_size_gb=spec.volume_gb,
            state="starting",
            now=self._now(),
        )
        self.store.enqueue_command(
            session_id=claim.session_id,
            kind="provision",
            payload={},
            now=self._now(),
        )
        self.store.finish_command(
            claim.command_id,
            claim.claim_token,
            outcome="succeeded",
            result={"provider_id": match.provider_id, "reconciled": True},
            now=self._now(),
        )

    def _bind_and_provision(
        self,
        session: Mapping[str, Any],
        pod: ProviderPod,
        candidate: LaunchCandidate,
        spec: LaunchSpec,
        *,
        command_id: str,
        claim: CommandClaim | None = None,
    ) -> None:
        self.store.bind_session(
            session["id"],
            remote_id=pod.provider_id,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            storage_size_gb=spec.volume_gb,
            state="starting",
            now=self._now(),
        )
        self.store.enqueue_command(
            session_id=session["id"],
            kind="provision",
            payload={},
            now=self._now(),
        )
        if claim is not None:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="succeeded",
                result={
                    "provider_id": pod.provider_id,
                    "provider_kind": candidate.provider_kind,
                    "gpu_model": candidate.gpu_model,
                    "state": pod.state,
                },
                now=self._now(),
            )
        elif command_id:
            self.store.set_command_state(
                command_id,
                "succeeded",
                now=self._now(),
            )
        self._event(
            session["id"],
            "launch_succeeded",
            f"launched {candidate.provider_kind}/{candidate.gpu_model}",
            phase="launch",
            outcome="success",
            state="starting",
            workload=session["workload"],
            provider=candidate.provider_kind,
            gpu_model=candidate.gpu_model,
            hourly_rate=pod.hourly_rate,
            currency=pod.currency,
            storage_gb=spec.volume_gb,
            launch_seconds=_seconds_since(session.get("created_at"), self._now()),
        )

    def _fail_launch(self, claim: CommandClaim, detail: str) -> None:
        session = self.store.get_session(claim.session_id)
        self.store.set_session_state(
            claim.session_id, "failed", failure_reason=detail, now=self._now()
        )
        self.store.release_reservation(claim.session_id, now=self._now())
        self.store.finish_command(
            claim.command_id,
            claim.claim_token,
            outcome="failed",
            error=detail[:2000],
            now=self._now(),
        )
        self._event(
            claim.session_id,
            "launch_failed",
            "launch failed",
            phase="launch",
            outcome="failure",
            state="failed",
            workload=session["workload"] if session else None,
            provider=session["provider_kind"] if session else None,
            launch_seconds=(
                _seconds_since(session.get("created_at"), self._now())
                if session
                else None
            ),
        )

    # --------------------------------------------------------------- provision

    def _process_provision(self, claim: CommandClaim) -> None:
        session = self.store.get_session(claim.session_id)
        if session is None or not session.get("remote_id"):
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="session has no bound provider resource",
                now=self._now(),
            )
            return
        if session["state"] == "running":
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="succeeded",
                result={"already_running": True},
                now=self._now(),
            )
            return
        if session["state"] in {"stopping", "deleted", "failed", "needs_attention"}:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error=f"session is {session['state']}; provisioning skipped",
                now=self._now(),
            )
            return
        if self.store.get_active_shutdown_for_session(session["id"]) is not None:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="shutdown is active; provisioning skipped",
                now=self._now(),
            )
            return
        provider = self.providers.get(session["provider_kind"])
        if provider is None:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error="provider is not configured",
                now=self._now(),
            )
            return
        try:
            pod = provider.inspect(session["remote_id"])
            inspect_error: Exception | None = None
        except Exception as exc:  # noqa: BLE001 - an API outage is not a terminal state
            pod = None
            inspect_error = exc
        if pod is not None and pod.state in {"failed", "terminated", "stopped"}:
            detail = f"provider resource is {pod.raw_status or pod.state} before SSH became ready"
            if self._relaunch_after_boot_failure(claim, session, provider, detail):
                return
            self._fail_provision(
                claim,
                session,
                detail,
                reason="provider_failure",
                error_type="ProviderState",
            )
            return
        if pod is None and inspect_error is None:
            detail = "provider resource disappeared before SSH became ready"
            if self._relaunch_after_boot_failure(claim, session, provider, detail):
                return
            self._fail_provision(
                claim,
                session,
                detail,
                reason="provider_failure",
                error_type="ProviderResourceMissing",
            )
            return

        # Prefer the inspected pod's SSH facts; some adapters expose a
        # connection independently of the pod list.
        connection = pod.ssh if pod is not None else None
        if connection is None or not connection.ready:
            try:
                connection = provider.connection(session["remote_id"])
            except Exception as exc:  # noqa: BLE001 - report, then keep polling
                inspect_error = inspect_error or exc
                connection = None
        if connection is None or not connection.ready:
            provider_detail = self._provider_status_detail(pod, inspect_error)
            self._provision_not_ready(
                claim,
                session,
                f"machine did not become SSH-ready ({provider_detail})",
            )
            return
        try:
            ensure_host_key(
                provider,
                connection,
                remote_id=session["remote_id"],
                known_hosts=self.settings.ssh_known_hosts,
            )
        except SSHError as exc:
            text = str(exc)
            if "host key is not available yet" in text.lower():
                self._provision_not_ready(
                    claim, session, "provider host key is not ready yet"
                )
                return
            self._fail_provision(
                claim,
                session,
                text,
                reason="provider_failure",
                error_type="SSHError",
            )
            return
        try:
            transport = self.transport_factory(session["provider_kind"], session, connection)
            workload = self._workload(session["workload"])
            ctx = ProvisionContext(
                session=_session_context(session), purpose=session["purpose"]
            )
            info = workload.provision(ctx, transport)
            if not self.store.set_session_running(
                session["id"], connection_info=info, now=self._now()
            ):
                try:
                    self.store.finish_command(
                        claim.command_id,
                        claim.claim_token,
                        outcome="failed",
                        error="session left starting or shutdown started during provisioning",
                        now=self._now(),
                    )
                except Exception:  # noqa: BLE001 - terminal state won the race
                    pass
                return
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="succeeded",
                result={"connection": info},
                now=self._now(),
            )
            self._event(
                session["id"],
                "provisioned",
                "machine ready",
                phase="provision",
                outcome="success",
                state="running",
                workload=session["workload"],
                provider=session["provider_kind"],
                layout_version=info.get("layout_version"),
                privilege=info.get("privilege"),
                provision_seconds=_seconds_since(
                    session.get("created_at"), self._now()
                ),
            )
        except SSHError:
            # sshd can lag the provider's ACTIVE/RUNNING state by a few
            # seconds. Treat a transport failure as "not ready yet" until the
            # boot deadline instead of permanently failing a healthy machine.
            self._provision_not_ready(
                claim, session, "SSH transport is not ready yet (SSHError)"
            )
        except Exception as exc:  # noqa: BLE001
            if "host key is not available yet" in str(exc).lower():
                self._provision_not_ready(
                    claim, session, "provider host key is not ready yet"
                )
                return
            if self.store.get_active_shutdown_for_session(session["id"]) is not None:
                return
            command = self.store.get_command(claim.command_id)
            if command is not None and command["state"] == "cancelled":
                return
            detail = f"provisioning failed ({type(exc).__name__}): {exc}"
            if not self.store.mark_session_needs_attention(
                session["id"], detail, now=self._now()
            ):
                return
            try:
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error=detail[:2000],
                    now=self._now(),
                )
            except Exception:  # noqa: BLE001 - terminal state won the race
                pass
            self._event(
                session["id"],
                "provision_failed",
                "provisioning failed",
                phase="provision",
                outcome="failure",
                state="needs_attention",
                workload=session["workload"],
                provider=session["provider_kind"],
                error_type=type(exc).__name__,
                provision_seconds=_seconds_since(
                    session.get("created_at"), self._now()
                ),
            )

    def _relaunch_after_boot_failure(
        self,
        claim: CommandClaim,
        session: Mapping[str, Any],
        provider: Any,
        detail: str,
    ) -> bool:
        """Replace a machine that failed before SSH, up to MAX_BOOT_ATTEMPTS.

        The failed resource is released first; the same candidate is retried
        while its boot budget remains, then it is exhausted so the normal
        cheapest-first launch plan moves to the next candidate.
        """
        launch_command = self.store.get_latest_command(session["id"], "launch")
        if launch_command is None:
            return False
        try:
            payload = json.loads(launch_command["payload"])
        except (TypeError, ValueError):
            return False
        attempt = payload.get("attempt")
        candidates = payload.get("candidates")
        if (
            not isinstance(attempt, dict)
            or not isinstance(candidates, list)
            or not candidates
        ):
            return False
        candidate = LaunchCandidate.from_dict(attempt)
        key = f"{candidate.provider_kind}/{candidate.gpu_model}"
        boot_attempts = dict(payload.get("boot_attempts") or {})
        attempted = int(boot_attempts.get(key, 0)) + 1
        boot_attempts[key] = attempted
        exhausted = set(payload.get("exhausted_candidates") or [])
        if attempted >= MAX_BOOT_ATTEMPTS:
            exhausted.add(key)
        retries = dict(payload.get("candidate_retries") or {})
        # The create succeeded, so the pre-create stock budget starts fresh for
        # this candidate; without this a used-up budget would skip the retry.
        retries[key] = 0
        boot_failures = dict(payload.get("boot_failures") or {})
        boot_failures[key] = detail[:500]

        if not self._discard_unready_resource(provider, session["remote_id"]):
            return False
        if not self.store.reset_session_for_relaunch(
            session["id"], now=self._now()
        ):
            return False

        relaunch_payload = dict(payload)
        for stale in (
            "attempt",
            "create_attempted",
            "create_attempted_at",
            "reconcile_deadline",
            "create_definite_failure",
        ):
            relaunch_payload.pop(stale, None)
        relaunch_payload["relaunch"] = True
        relaunch_payload["candidate_retries"] = retries
        relaunch_payload["exhausted_candidates"] = sorted(exhausted)
        relaunch_payload["boot_attempts"] = boot_attempts
        relaunch_payload["boot_failures"] = boot_failures

        message = f"relaunching after boot failure: {detail}"
        try:
            self.store.enqueue_command(
                session_id=session["id"],
                kind="launch",
                payload=relaunch_payload,
                now=self._now(),
            )
        except Exception as exc:  # noqa: BLE001 - never leave an unbound session
            fallback = f"could not schedule a relaunch: {type(exc).__name__}"
            self.store.set_session_state(
                session["id"], "failed", failure_reason=fallback, now=self._now()
            )
            self.store.release_reservation(session["id"], now=self._now())
            try:
                self.store.finish_command(
                    claim.command_id,
                    claim.claim_token,
                    outcome="failed",
                    error=fallback,
                    now=self._now(),
                )
            except Exception:  # noqa: BLE001 - terminal state won the race
                pass
            return True
        try:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error=message[:2000],
                now=self._now(),
            )
        except Exception:  # noqa: BLE001 - the relaunch command is already durable
            pass
        self._event(
            session["id"],
            "launch_retry",
            "relaunching after an unready boot"
            if attempted < MAX_BOOT_ATTEMPTS
            else "boot attempts exhausted; trying the next candidate",
            phase="launch",
            outcome="retry",
            state="reserved",
            workload=session["workload"],
            provider=candidate.provider_kind,
            gpu_model=candidate.gpu_model,
            attempt=attempted,
            attempt_limit=MAX_BOOT_ATTEMPTS,
            error_type="ProviderState",
        )
        return True

    def _discard_unready_resource(self, provider: Any, remote_id: str) -> bool:
        """Delete a machine that never became SSH-ready and confirm absence.

        This is deliberately narrower than the normal shutdown path: the
        workload never ran, so there is no workspace or safety gate. If any
        independent storage cannot be confirmed absent, return False and let
        the normal fail-closed shutdown path take over.
        """
        try:
            for item in provider.list_storage(remote_id):
                if not getattr(item, "inventory_complete", True):
                    return False
                if getattr(item, "deleted_with_pod", False):
                    continue
                deletion = provider.delete_storage(item.provider_id)
                if not deletion.absence_confirmed:
                    return False
            deletion = provider.terminate(remote_id)
            return bool(deletion.absence_confirmed)
        except Exception:  # noqa: BLE001 - fall back to the shutdown path
            _logger.exception("could not release the unready resource")
            return False

    def _provision_not_ready(
        self,
        claim: CommandClaim,
        session: Mapping[str, Any],
        detail: str,
    ) -> None:
        """Retry a not-yet-ready machine until the bounded boot deadline."""
        elapsed = _seconds_since(claim.created_at, self._now()) or 0
        if elapsed >= self.settings.provision_timeout_seconds:
            self._fail_provision(
                claim,
                session,
                f"machine did not become SSH-ready within "
                f"{self.settings.provision_timeout_seconds} seconds ({detail})",
                reason="provision_timeout",
                error_type="ProvisionTimeout",
            )
            return
        self.store.finish_command(
            claim.command_id,
            claim.claim_token,
            outcome="pending",
            error=f"machine is not ready yet ({detail})",
            next_at=_after(self._now(), 30),
            now=self._now(),
        )

    def _fail_provision(
        self,
        claim: CommandClaim,
        session: Mapping[str, Any],
        detail: str,
        *,
        reason: str,
        error_type: str,
    ) -> None:
        """Fail an unready session and release a machine that cannot be used.

        Used for provider-side terminal states and the boot watchdog. The
        failure reason remains on the session after release, so a client can
        tell a stuck boot from a normal shutdown.
        """
        message = f"provisioning failed: {detail}"
        if not self.store.mark_session_needs_attention(
            session["id"], message, now=self._now()
        ):
            return
        try:
            self.store.finish_command(
                claim.command_id,
                claim.claim_token,
                outcome="failed",
                error=message[:2000],
                now=self._now(),
            )
        except Exception:  # noqa: BLE001 - terminal state won the race
            pass
        self._event(
            session["id"],
            "provision_failed",
            "provisioning failed",
            phase="provision",
            outcome="failure",
            state="needs_attention",
            workload=session["workload"],
            provider=session["provider_kind"],
            error_type=error_type,
            provision_seconds=_seconds_since(session.get("created_at"), self._now()),
        )
        try:
            self.request_shutdown(
                session["id"], reason=reason, force=False, forced_by=None
            )
        except Exception:  # noqa: BLE001 - the failure is already durable
            _logger.exception(
                "could not release the unready session %s", session["id"]
            )

    @staticmethod
    def _provider_status_detail(
        pod: Any, inspect_error: Exception | None
    ) -> str:
        if pod is None:
            if inspect_error is not None:
                return f"provider lookup failed ({type(inspect_error).__name__})"
            return "provider resource is absent"
        status = pod.raw_status or pod.state or "unknown"
        detail = f"provider status {status}"
        if isinstance(pod.evidence, Mapping):
            floating = pod.evidence.get("floating_ip_status")
            if isinstance(floating, str) and floating.strip():
                detail += f", floating IP {floating.strip()}"
        return detail

    # --------------------------------------------------------------- shutdown

    def _mark_cleanup_uncertain(
        self,
        shutdown_id: str,
        session_id: str,
        detail: str,
        *,
        claim_token: str,
        error_type: str = "CleanupError",
    ) -> None:
        self.store.mark_cleanup_uncertain(
            shutdown_id, detail, claim_token=claim_token, now=self._now()
        )
        session = self.store.get_session(session_id)
        self._event(
            session_id,
            "shutdown_uncertain",
            "cleanup could not be confirmed",
            phase="shutdown",
            outcome="uncertain",
            state="cleanup_uncertain",
            workload=session["workload"] if session else None,
            provider=session["provider_kind"] if session else None,
            error_type=error_type,
        )

    def _run_shutdown(self, shutdown_id: str) -> None:
        claim = self.store.claim_shutdown(
            shutdown_id, self.worker_id, lease_seconds=1800, now=self._now()
        )
        if claim is None:
            return
        if claim.state == "cleanup_uncertain":
            self.store.release_shutdown_claim(
                shutdown_id,
                claim.claim_token,
                state="cleanup_uncertain",
                now=self._now(),
            )
            return
        shutdown = self.store.get_shutdown(shutdown_id)
        if shutdown is None:
            return
        session = self.store.get_session(claim.session_id)
        if session is None or not session.get("remote_id"):
            self._mark_cleanup_uncertain(
                shutdown_id,
                claim.session_id,
                "session has no bound remote resource",
                claim_token=claim.claim_token,
                error_type="MissingRemoteResource",
            )
            return
        provider = self.providers.get(session["provider_kind"])
        if provider is None:
            self.store.release_shutdown_claim(
                shutdown_id,
                claim.claim_token,
                state="collecting",
                detail="provider is not configured",
                now=self._now(),
            )
            return

        if claim.state == "pending":
            self.store.set_shutdown_state(
                shutdown_id, claim.claim_token, "collecting", now=self._now()
            )
            claim = _replace_shutdown_state(claim, "collecting")

        if claim.state in {"collecting", "awaiting_safety"}:
            workload = self._workload(session["workload"])
            try:
                decision = workload.collect_before_shutdown(
                    _session_context(session), force=claim.force
                )
            except Exception as exc:  # noqa: BLE001
                self.store.release_shutdown_claim(
                    shutdown_id,
                    claim.claim_token,
                    state="collecting",
                    detail=f"workload safety check failed: {type(exc).__name__}",
                    now=self._now(),
                )
                return
            if not decision.ready:
                self._event(
                    session["id"],
                    "shutdown_awaiting_safety",
                    "shutdown awaiting workspace safety",
                    phase="shutdown",
                    outcome="blocked",
                    safety_ok=False,
                    force=claim.force,
                )
                self.store.release_shutdown_claim(
                    shutdown_id,
                    claim.claim_token,
                    state="awaiting_safety",
                    detail=decision.reason,
                    now=self._now(),
                )
                return
            self._event(
                session["id"],
                "shutdown_safety_checked",
                "workspace safety check passed",
                phase="shutdown",
                outcome="ready",
                safety_ok=True,
                force=claim.force,
            )

            if not shutdown.get("inventory_complete"):
                try:
                    resources = provider.list_storage(session["remote_id"])
                except Exception as exc:  # noqa: BLE001
                    self.store.release_shutdown_claim(
                        shutdown_id,
                        claim.claim_token,
                        state="collecting",
                        detail=f"storage inventory failed: {type(exc).__name__}",
                        now=self._now(),
                    )
                    return
                records = [
                    {
                        "storage_id": item.provider_id,
                        "kind": item.kind,
                        "size_gb": item.size_gb,
                        "attached_resource_ids": list(item.attached_resource_ids),
                        "shared": item.shared,
                        "deleted_with_pod": item.deleted_with_pod,
                        "billing_note": item.billing_note,
                        "inventory_complete": item.inventory_complete,
                        "inventory_note": item.inventory_note,
                    }
                    for item in resources
                ]
                try:
                    pod_present = provider.inspect(session["remote_id"]) is not None
                except Exception:  # noqa: BLE001
                    pod_present = True
                complete = (not pod_present and not records) or (
                    bool(records) and all(item["inventory_complete"] for item in records)
                )
                self.store.persist_inventory(
                    shutdown_id,
                    resources=records,
                    complete=complete,
                    expected=len(records),
                    now=self._now(),
                )
                self._event(
                    session["id"],
                    "storage_inventory",
                    "storage inventory captured",
                    phase="shutdown",
                    outcome="ready" if complete else "blocked",
                    inventory_complete=complete,
                    storage_count=len(records),
                    storage_gb=sum(float(item["size_gb"] or 0) for item in records),
                )
                if not complete:
                    detail = (
                        "provider reported no storage resources for a live VM; "
                        "confirm the inventory to accept it"
                        if not records
                        else "provider storage inventory is incomplete; "
                        "confirm the inventory to accept it"
                    )
                    self.store.release_shutdown_claim(
                        shutdown_id,
                        claim.claim_token,
                        state="collecting",
                        detail=detail,
                        now=self._now(),
                    )
                    return

            self.store.set_shutdown_state(
                shutdown_id, claim.claim_token, "deleting", now=self._now()
            )
            claim = _replace_shutdown_state(claim, "deleting")

        if claim.state == "deleting":
            try:
                current = provider.inspect(session["remote_id"])
            except Exception as exc:  # noqa: BLE001
                self._mark_cleanup_uncertain(
                    shutdown_id,
                    session["id"],
                    f"VM inspection failed: {type(exc).__name__}",
                    claim_token=claim.claim_token,
                    error_type=type(exc).__name__,
                )
                return
            if current is not None:
                try:
                    result = provider.terminate(session["remote_id"])
                except Exception as exc:  # noqa: BLE001
                    self._mark_cleanup_uncertain(
                        shutdown_id,
                        session["id"],
                        f"VM deletion failed: {type(exc).__name__}",
                        claim_token=claim.claim_token,
                        error_type=type(exc).__name__,
                    )
                    return
                if not result.absence_confirmed:
                    self._mark_cleanup_uncertain(
                        shutdown_id,
                        session["id"],
                        "VM deletion was not confirmed absent",
                        claim_token=claim.claim_token,
                        error_type="DeletionUnconfirmed",
                    )
                    return
            for resource in self.store.get_inventory(shutdown_id):
                if resource["deletion_state"] == "deleted":
                    continue
                if resource["shared"]:
                    self._mark_cleanup_uncertain(
                        shutdown_id,
                        session["id"],
                        "shared storage requires manual cleanup",
                        claim_token=claim.claim_token,
                        error_type="SharedStorage",
                    )
                    return
                if resource["deleted_with_pod"]:
                    self.store.set_storage_state(
                        shutdown_id,
                        resource["storage_id"],
                        state="deleted",
                        evidence="VM absence confirmed",
                        now=self._now(),
                    )
                    continue
                try:
                    deletion = provider.delete_storage(resource["storage_id"])
                except Exception as exc:  # noqa: BLE001
                    self._mark_cleanup_uncertain(
                        shutdown_id,
                        session["id"],
                        f"storage deletion failed: {type(exc).__name__}",
                        claim_token=claim.claim_token,
                        error_type=type(exc).__name__,
                    )
                    return
                if not deletion.absence_confirmed:
                    self._mark_cleanup_uncertain(
                        shutdown_id,
                        session["id"],
                        "storage deletion was not confirmed absent",
                        claim_token=claim.claim_token,
                        error_type="DeletionUnconfirmed",
                    )
                    return
                self.store.set_storage_state(
                    shutdown_id,
                    resource["storage_id"],
                    state="deleted",
                    evidence=deletion.evidence,
                    now=self._now(),
                )
            self.store.complete_shutdown(
                shutdown_id, claim.claim_token, now=self._now()
            )
            inventory = self.store.get_inventory(shutdown_id)
            self._event(
                session["id"],
                "shutdown_completed",
                "pod and storage deleted",
                phase="delete",
                outcome="success",
                state="deleted",
                workload=session["workload"],
                provider=session["provider_kind"],
                storage_deleted=True,
                absence_confirmed=True,
                inventory_complete=True,
                storage_count=len(inventory),
                deleted_with_pod_count=sum(
                    1 for item in inventory if item["deleted_with_pod"]
                ),
                independent_deleted_count=sum(
                    1 for item in inventory if not item["deleted_with_pod"]
                ),
                lifetime_seconds=_seconds_since(
                    session.get("created_at"), self._now()
                ),
                shutdown_seconds=_seconds_since(
                    shutdown.get("created_at"), self._now()
                ),
            )
            workload = self._workload(session["workload"])
            try:
                workload.on_shutdown_complete(_session_context(session))
            except Exception:  # noqa: BLE001 - the shutdown is already durable
                _logger.exception(
                    "on_shutdown_complete failed for session %s", session["id"]
                )

    # --------------------------------------------------------------- helpers

    def _check_hyperstack_policy(
        self, request: LaunchRequest, workload: Workload
    ) -> None:
        """Validate the Hyperstack operator CIDR only when Hyperstack is usable.

        A Hyperstack configuration problem must not block a launch that cannot
        select Hyperstack in the first place.
        """
        if "hyperstack" not in self.providers:
            return
        if "hyperstack" not in workload.supported_providers:
            return
        allow = {item.strip().casefold() for item in request.providers if item.strip()}
        if allow and "hyperstack" not in allow:
            return
        hyperstack = self.settings.providers.get("hyperstack")
        if hyperstack is None:
            return
        raw_cidr = (hyperstack.ssh_cidr or "").strip()
        if not raw_cidr:
            raise KernelError(
                "GPU_LEASE_HYPERSTACK_SSH_CIDR must be configured before launching"
            )
        try:
            network = ipaddress.ip_network(raw_cidr, strict=False)
        except ValueError as exc:
            raise KernelError(
                "GPU_LEASE_HYPERSTACK_SSH_CIDR must be a valid IPv4 CIDR"
            ) from exc
        if network.version != 4 or network.prefixlen < 24:
            raise KernelError(
                "GPU_LEASE_HYPERSTACK_SSH_CIDR must be an IPv4 /24 or narrower operator CIDR"
            )

    def _workload(self, name: str) -> Workload:
        workload = self.workloads.get(name)
        if workload is None:
            raise UnknownWorkload(f"unknown workload: {name}")
        return workload

    def _event(
        self,
        session_id: str | None,
        kind: str,
        detail: str,
        **data: Any,
    ) -> None:
        self.store.add_event(
            session_id=session_id,
            kind=kind,
            detail=detail,
            data=data,
            now=self._now(),
        )

    def _prune_events_if_due(self) -> None:
        if self.settings.event_retention_days <= 0:
            return
        now = self._now()
        if self._last_event_prune is not None and _seconds_between(
            self._last_event_prune, now
        ) < 3600:
            return
        self._last_event_prune = now
        try:
            self.store.prune_events(
                retention_days=self.settings.event_retention_days, now=now
            )
        except Exception:  # noqa: BLE001 - retention must not stop the worker
            _logger.exception("event retention pruning failed")

    def _spec(
        self,
        session: Mapping[str, Any],
        candidate: LaunchCandidate,
        intent_id: str | None,
    ) -> LaunchSpec:
        return LaunchSpec(
            intent_id=intent_id or session["id"],
            name=f"gpu-lease-{session['workload']}",
            image=candidate.image,
            purpose=session["purpose"],
            gpu_model=candidate.gpu_model,
            gpu_count=1,
            volume_gb=candidate.storage_size_gb,
        )

    def _find_marker(
        self, provider: Any, spec: LaunchSpec
    ) -> ProviderPod | list[ProviderPod] | None:
        suffix = _marker_suffix(spec.intent_id)
        try:
            pods = [
                pod
                for pod in provider.list_pods()
                if pod.name.endswith(suffix)
                and pod.state not in {"terminated", "deleted"}
            ]
        except Exception as exc:  # noqa: BLE001
            raise KernelError(f"provider reconciliation failed: {type(exc).__name__}") from exc
        if not pods:
            return None
        if len(pods) == 1:
            return pods[0]
        return pods

    @staticmethod
    def _matches_launch(
        pod: ProviderPod, spec: LaunchSpec, provider_kind: str
    ) -> bool:
        if not pod.provider_id or not pod.name.endswith(_marker_suffix(spec.intent_id)):
            return False
        if pod.state in {"terminated", "failed", "deleted"}:
            return False
        expected_id = provider_gpu_id(provider_kind, spec.gpu_model)
        if expected_id is None:
            return False
        if normalize_gpu_model(pod.gpu_model or "") != normalize_gpu_model(expected_id):
            return False
        if pod.gpu_count != 1:
            return False
        if pod.volume_gb != spec.volume_gb:
            return False
        return True

    def _default_transport(
        self, provider_kind: str, session: Mapping[str, Any], connection: Any
    ) -> Any:
        key = self.settings.ssh_key_for(provider_kind)
        if key is None or not Path(key).is_file():
            raise KernelError(f"SSH private key for {provider_kind} is not configured")
        return SSHTransport(
            connection,
            private_key=Path(key),
            known_hosts=self.settings.ssh_known_hosts,
        )

    def _now(self) -> str:
        value = self.clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _marker_suffix(intent_id: str) -> str:
    marker = re.sub(r"[^A-Za-z0-9]", "", intent_id)[:12]
    if len(marker) < 8:
        raise ValueError("intent ID is too short for a marker")
    return f"-gpu-lease-{marker}"


def _seconds_between(start: str, end: str) -> int:
    start_dt = datetime.fromisoformat(start)
    end_dt = datetime.fromisoformat(end)
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    return int((end_dt - start_dt).total_seconds())


def _seconds_since(value: str | None, end: str) -> int | None:
    if not value:
        return None
    try:
        return _seconds_between(str(value), end)
    except (TypeError, ValueError):
        return None


def _after(value: str, seconds: int) -> str:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _lease_expiry(row: Mapping[str, Any]) -> str | None:
    """Enforced lease deadline: window start (renewals slide it) plus TTL."""
    start = row.get("ttl_started_at") or row.get("created_at")
    ttl = int(row.get("ttl_seconds") or 0)
    if not start or ttl <= 0:
        return None
    return _after(str(start), ttl)


def _session_context(row: Mapping[str, Any]) -> SessionContext:
    connection = row.get("connection_json")
    return SessionContext(
        id=row["id"],
        provider_kind=row["provider_kind"],
        remote_id=row.get("remote_id"),
        workload=row["workload"],
        purpose=row["purpose"],
        state=row["state"],
        hourly_rate=row.get("hourly_rate"),
        currency=row.get("currency"),
        storage_size_gb=row.get("storage_size_gb"),
        ttl_seconds=int(row.get("ttl_seconds") or 0),
        connection=json.loads(connection) if connection else None,
        safe_to_delete_at=row.get("safe_to_delete_at"),
        safe_to_delete_note=row.get("safe_to_delete_note"),
    )


def _public_session(row: Mapping[str, Any]) -> dict[str, Any]:
    connection = row.get("connection_json")
    return {
        "id": row["id"],
        "workload": row["workload"],
        "provider": row["provider_kind"],
        "remote_id": row.get("remote_id"),
        "state": row["state"],
        "purpose": row["purpose"],
        "hourly_rate": row.get("hourly_rate"),
        "currency": row.get("currency"),
        "storage_size_gb": row.get("storage_size_gb"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "ttl_seconds": row.get("ttl_seconds"),
        "lease_expires_at": _lease_expiry(row),
        "connection": json.loads(connection) if connection else None,
        "safe_to_delete_at": row.get("safe_to_delete_at"),
        "safe_to_delete_note": row.get("safe_to_delete_note"),
        "failure_reason": row.get("failure_reason"),
    }


def _public_shutdown(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "state": row["state"],
        "reason": row["reason"],
        "force": bool(row["force"]),
        "detail": row.get("detail"),
        "inventory_complete": bool(row.get("inventory_complete")),
        "created_at": row.get("created_at"),
        "completed_at": row.get("completed_at"),
    }


def _replace_shutdown_state(claim: Any, state: str) -> Any:
    return type(claim)(
        shutdown_id=claim.shutdown_id,
        session_id=claim.session_id,
        reason=claim.reason,
        force=claim.force,
        state=state,
        claim_token=claim.claim_token,
        attempts=claim.attempts,
    )
