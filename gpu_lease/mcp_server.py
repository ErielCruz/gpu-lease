"""Local stdio MCP tools for a running GPU Lease service.

The server is a client of the HTTP API. It never holds provider credentials or
SSH keys; those stay in the GPU Lease service. Use it to inspect capacity and
sessions, launch or renew a machine, and release it when work is done.
"""

from __future__ import annotations

import functools
import json
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations

from gpu_lease.mcp_client import GpuLeaseApi, LeaseApiError

MCP_INSTRUCTIONS = """GPU Lease is a single-owner control plane for short-lived GPU machines.
It launches provider resources, pins SSH host keys, runs base readiness, and owns
the lease window. It does not run your workflow; connect to the returned SSH
facts and install what you need.

SSH access is already provisioned. The service host holds the key pair and every
provider already has its public key imported, so never generate, upload, or
register an SSH key. get_session returns ssh.private_key (the key path on the
service host) with ssh.host, ssh.port, ssh.username, and the pinned ssh.host_key
under ssh.host_key_alias; connect with exactly those facts and enroll the pinned
host key. A null ssh.private_key means no key is configured for that provider:
report it to the owner instead of creating one.

Use launch_session only when the owner explicitly asked for a machine; it spends
money. Use renew_session while work is active. request_shutdown deletes the
provider machine and inventoried attached storage after the workspace safety
check; it can lose unsaved files. A session that never becomes SSH-ready now
fails closed with a failure_reason and is released, so poll get_session instead
of waiting indefinitely.

The MCP server reads GPU_LEASE_API_URL (default http://127.0.0.1:8090) and
GPU_LEASE_API_TOKEN. Provider credentials are never returned. Reuse a launch
intent_id when retrying a create; a consumed intent is rejected instead of
silently launching a second machine."""


def _install_error_surfacing(server: MCPServer) -> None:
    """Report a failed tool's real reason instead of only its name."""

    original = server.call_tool

    @functools.wraps(original)
    async def call_tool(name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await original(name, arguments, context)
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the cause, never swallow it
            cause = exc.__cause__ or exc
            raise ToolError(f"{type(cause).__name__}: {cause}") from cause

    server.call_tool = call_tool  # type: ignore[method-assign]


def create_mcp_server(api: GpuLeaseApi | None = None) -> MCPServer:
    api = api or GpuLeaseApi()
    server = MCPServer(
        "gpu-lease",
        version="0.1.0",
        instructions=MCP_INSTRUCTIONS,
        log_level="WARNING",
    )
    _install_error_surfacing(server)

    def tool(
        *,
        read_only: bool = False,
        destructive: bool = False,
        idempotent: bool = False,
        open_world: bool = True,
    ):
        return server.tool(
            annotations=ToolAnnotations(
                readOnlyHint=read_only,
                destructiveHint=destructive,
                idempotentHint=idempotent,
                openWorldHint=open_world,
            )
        )

    @tool(read_only=True)
    def health() -> str:
        """Return GPU Lease liveness and the database schema version."""
        return _call(api.health)

    @tool(read_only=True)
    def list_providers() -> str:
        """List configured providers, account refs, and images (never secrets)."""
        return _call(api.providers)

    @tool(read_only=True)
    def get_capacity(
        workload: str = "gpu-base",
        gpu: str = "auto",
        providers: list[str] | None = None,
        volume_gb: int | None = None,
    ) -> str:
        """Return cheapest-first offers and provider errors for a launch plan."""
        return _call(
            lambda: api.capacity(
                workload=workload,
                gpu=gpu,
                providers=providers,
                volume_gb=volume_gb,
            )
        )

    @tool(read_only=True)
    def list_sessions(limit: int = 100) -> str:
        """List recent sessions, newest first."""
        return _call(lambda: api.sessions(limit=limit))

    @tool(read_only=True)
    def get_session(session_id: str) -> str:
        """Return one session with SSH facts (incl. ssh.private_key), shutdown state, and recent events."""
        return _call(lambda: api.session(session_id))

    @tool(read_only=True)
    def list_events(
        session_id: str | None = None,
        limit: int = 200,
        after_id: int | None = None,
    ) -> str:
        """Return durable lifecycle events, optionally filtered to one session."""
        return _call(
            lambda: api.events(
                session_id=session_id, limit=limit, after_id=after_id
            )
        )

    @tool(destructive=False, idempotent=False)
    def launch_session(
        workload: str,
        purpose: str,
        gpu: str = "auto",
        providers: list[str] | None = None,
        volume_gb: int | None = None,
        ttl_minutes: int | None = None,
        intent_id: str | None = None,
    ) -> str:
        """Reserve and launch a machine. Only when the owner explicitly asked.

        Reuse the same intent_id to retry safely; a consumed intent is rejected.
        """
        return _call(
            lambda: api.launch(
                workload=workload,
                purpose=purpose,
                gpu=gpu,
                providers=providers,
                volume_gb=volume_gb,
                ttl_minutes=ttl_minutes,
                intent_id=intent_id,
            )
        )

    @tool(destructive=False)
    def adopt_session(
        provider_kind: str,
        remote_id: str,
        workload: str,
        purpose: str,
        gpu: str | None = None,
        account_ref: str | None = None,
        volume_gb: int | None = None,
        ttl_minutes: int | None = None,
    ) -> str:
        """Bind an operator-created provider resource (for example a console VM).

        The machine must expose its SSH host key through the provider's
        authenticated channel (for Hyperstack, cloud-init on the serial console).
        """
        return _call(
            lambda: api.adopt(
                provider_kind=provider_kind,
                remote_id=remote_id,
                workload=workload,
                purpose=purpose,
                gpu=gpu,
                account_ref=account_ref,
                volume_gb=volume_gb,
                ttl_minutes=ttl_minutes,
            )
        )

    @tool(idempotent=True)
    def renew_session(session_id: str) -> str:
        """Slide the lease window; call this while work is active."""
        return _call(lambda: api.renew(session_id))

    @tool(destructive=True)
    def request_shutdown(
        session_id: str, reason: str = "owner_request", force: bool = False
    ) -> str:
        """Request release of a machine and its inventoried attached storage."""
        return _call(
            lambda: api.shutdown(session_id, reason=reason, force=force)
        )

    @tool(read_only=True)
    def get_shutdown(session_id: str) -> str:
        """Return the current shutdown state for a session."""
        return _call(lambda: api.shutdown_status(session_id))

    @tool(idempotent=True)
    def cancel_shutdown(session_id: str, reason: str = "owner_cancel") -> str:
        """Cancel a shutdown before provider deletion starts."""
        return _call(
            lambda: api.cancel_shutdown(session_id, reason=reason)
        )

    @tool(idempotent=True)
    def mark_safe(session_id: str, note: str = "") -> str:
        """Confirm a workspace is safe to delete so shutdown can proceed."""
        return _call(lambda: api.mark_safe(session_id, note))

    @tool(destructive=False)
    def retry_provision(session_id: str) -> str:
        """Retry base provisioning for a needs_attention session that still exists."""
        return _call(lambda: api.retry_provision(session_id))

    @tool(idempotent=True)
    def reconcile_session(session_id: str) -> str:
        """Requeue create reconciliation for a create_uncertain session."""
        return _call(lambda: api.reconcile(session_id))

    @tool(destructive=True)
    def resolve_create(
        session_id: str,
        release: bool = False,
        provider_id: str | None = None,
        note: str = "",
    ) -> str:
        """Bind one matching provider resource, or release an orphan create."""
        return _call(
            lambda: api.resolve_create(
                session_id,
                release=release,
                provider_id=provider_id,
                note=note,
            )
        )

    @tool(destructive=True)
    def abandon_session(session_id: str) -> str:
        """Release a session that never bound a provider resource."""
        return _call(lambda: api.abandon(session_id))

    @tool(idempotent=True)
    def confirm_inventory(session_id: str, note: str = "") -> str:
        """Accept an empty or partial storage inventory blocking a shutdown."""
        return _call(lambda: api.confirm_inventory(session_id, note))

    @tool(destructive=True)
    def resolve_cleanup(
        session_id: str,
        release: bool = False,
        force: bool = False,
        note: str = "",
    ) -> str:
        """Resolve a shutdown stuck in cleanup_uncertain."""
        return _call(
            lambda: api.resolve_cleanup(
                session_id, release=release, force=force, note=note
            )
        )

    return server


def _call(operation: Callable[[], dict[str, Any]]) -> str:
    try:
        return _json(operation())
    except LeaseApiError as exc:
        return _json({"error": str(exc)})


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def main() -> None:
    create_mcp_server().run(transport="stdio")


if __name__ == "__main__":
    main()
