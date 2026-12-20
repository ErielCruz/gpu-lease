"""Thin HTTP client for the GPU Lease API used by the local MCP server.

The MCP server is a client, not a second control plane: it holds only the API
URL and bearer token, never provider credentials or an SSH key. Keeping the
transport in one small module makes the tools testable without starting MCP.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

DEFAULT_API_URL = "http://127.0.0.1:8090"


class LeaseApiError(RuntimeError):
    """A request to GPU Lease failed or returned an error response."""


class GpuLeaseApi:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 60.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("GPU_LEASE_API_URL")
            or DEFAULT_API_URL
        ).rstrip("/")
        self.token = (
            token if token is not None else os.environ.get("GPU_LEASE_API_TOKEN", "")
        ).strip()
        self.timeout = timeout
        self._opener = opener or urlopen

    # ------------------------------------------------------------- transport

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            encoded = urlencode(
                {key: value for key, value in query.items() if value is not None}
            )
            if encoded:
                url = f"{url}?{encoded}"
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth:
            if not self.token:
                raise LeaseApiError(
                    "GPU_LEASE_API_TOKEN is not set; configure the MCP server with "
                    "the same bearer token the GPU Lease API requires"
                )
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(url, data=payload, headers=headers, method=method.upper())
        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            detail = _error_message(exc)
            raise LeaseApiError(
                f"{method.upper()} {path} failed with HTTP {exc.code}: {detail}"
            ) from exc
        except (URLError, OSError) as exc:
            raise LeaseApiError(
                f"GPU Lease is unreachable at {self.base_url}: {exc}"
            ) from exc
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LeaseApiError(
                f"{method.upper()} {path} returned a non-JSON response"
            ) from exc
        if not isinstance(value, dict):
            raise LeaseApiError(
                f"{method.upper()} {path} returned an unexpected response shape"
            )
        return value

    # --------------------------------------------------------------- queries

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/healthz", auth=False)

    def providers(self) -> dict[str, Any]:
        return self.request("GET", "/v1/providers")

    def capacity(
        self,
        *,
        workload: str,
        gpu: str = "auto",
        providers: Sequence[str] | None = None,
        volume_gb: int | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            "/v1/capacity",
            query={
                "workload": workload,
                "gpu": gpu,
                "providers": ",".join(providers or ()) or None,
                "volume_gb": volume_gb,
            },
        )

    def sessions(self, *, limit: int = 100) -> dict[str, Any]:
        return self.request("GET", "/v1/sessions", query={"limit": limit})

    def session(self, session_id: str) -> dict[str, Any]:
        return self.request("GET", _session_path(session_id))

    def events(
        self,
        *,
        session_id: str | None = None,
        limit: int = 200,
        after_id: int | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "GET",
            "/v1/events",
            query={
                "session_id": session_id,
                "limit": limit,
                "after_id": after_id,
            },
        )

    def shutdown_status(self, session_id: str) -> dict[str, Any]:
        return self.request("GET", f"{_session_path(session_id)}/shutdown")

    # -------------------------------------------------------------- commands

    def launch(
        self,
        *,
        workload: str,
        purpose: str,
        gpu: str = "auto",
        providers: Sequence[str] | None = None,
        volume_gb: int | None = None,
        ttl_minutes: int | None = None,
        intent_id: str | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/v1/sessions",
            body={
                "workload": workload,
                "purpose": purpose,
                "gpu": gpu,
                "providers": list(providers or ()),
                "volume_gb": volume_gb,
                "ttl_minutes": ttl_minutes,
                "intent_id": intent_id,
            },
        )

    def adopt(
        self,
        *,
        provider_kind: str,
        remote_id: str,
        workload: str,
        purpose: str,
        gpu: str | None = None,
        account_ref: str | None = None,
        volume_gb: int | None = None,
        ttl_minutes: int | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/v1/sessions/adopt",
            body={
                "provider_kind": provider_kind,
                "remote_id": remote_id,
                "workload": workload,
                "purpose": purpose,
                "gpu": gpu,
                "account_ref": account_ref,
                "volume_gb": volume_gb,
                "ttl_minutes": ttl_minutes,
            },
        )

    def renew(self, session_id: str) -> dict[str, Any]:
        return self.request("POST", f"{_session_path(session_id)}/renew", body={})

    def mark_safe(self, session_id: str, note: str = "") -> dict[str, Any]:
        return self.request(
            "POST", f"{_session_path(session_id)}/mark-safe", body={"note": note}
        )

    def shutdown(
        self, session_id: str, *, reason: str = "owner_request", force: bool = False
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{_session_path(session_id)}/shutdown",
            body={"reason": reason, "force": force},
        )

    def cancel_shutdown(
        self, session_id: str, *, reason: str = "owner_cancel"
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{_session_path(session_id)}/shutdown/cancel",
            body={"reason": reason},
        )

    def confirm_inventory(self, session_id: str, note: str = "") -> dict[str, Any]:
        return self.request(
            "POST",
            f"{_session_path(session_id)}/shutdown/confirm-inventory",
            body={"note": note},
        )

    def resolve_cleanup(
        self,
        session_id: str,
        *,
        release: bool = False,
        force: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{_session_path(session_id)}/shutdown/resolve",
            body={"release": release, "force": force, "note": note},
        )

    def retry_provision(self, session_id: str) -> dict[str, Any]:
        return self.request(
            "POST", f"{_session_path(session_id)}/provision", body={}
        )

    def reconcile(self, session_id: str) -> dict[str, Any]:
        return self.request(
            "POST", f"{_session_path(session_id)}/reconcile", body={}
        )

    def resolve_create(
        self,
        session_id: str,
        *,
        release: bool = False,
        provider_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{_session_path(session_id)}/resolve-create",
            body={"release": release, "provider_id": provider_id, "note": note},
        )

    def abandon(self, session_id: str) -> dict[str, Any]:
        return self.request("POST", f"{_session_path(session_id)}/abandon", body={})


def _session_path(session_id: str) -> str:
    if not isinstance(session_id, str) or not session_id.strip():
        raise LeaseApiError("session_id must be a non-empty string")
    return f"/v1/sessions/{quote(session_id.strip(), safe='')}"


def _error_message(exc: HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", "replace")
    except OSError:
        raw = ""
    if raw:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return raw[:500]
        if isinstance(value, dict):
            error = value.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                return error["message"][:500]
            detail = value.get("detail")
            if isinstance(detail, str):
                return detail[:500]
    return str(exc.reason or "request failed")[:500]
