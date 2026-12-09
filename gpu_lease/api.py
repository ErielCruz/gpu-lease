"""FastAPI edge for GPU Lease. All provider work stays in the kernel."""

from __future__ import annotations

import hmac
import uuid
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from gpu_lease.config import Settings
from gpu_lease.kernel import Kernel, KernelError, NoCapacity, UnknownWorkload
from gpu_lease.models import LaunchRequest
from gpu_lease.providers.base import ProviderError
from gpu_lease.store import (
    CapacityExceeded,
    IntentConflict,
    SCHEMA_VERSION,
    StateConflict,
    Store,
    StoreError,
)

MAX_BODY_BYTES = 64 * 1024


class CreateSessionRequest(BaseModel):
    workload: str = Field(min_length=1, max_length=80)
    purpose: str = Field(min_length=1, max_length=200)
    gpu: str = Field(default="auto", min_length=1, max_length=40)
    providers: list[str] = Field(default_factory=list, max_length=8)
    volume_gb: int | None = Field(default=None, ge=1, le=10000)
    ttl_minutes: int | None = Field(default=None, ge=15, le=1440)
    intent_id: str | None = None

    @field_validator("workload", "purpose", "gpu")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class ShutdownRequest(BaseModel):
    reason: str = Field(default="owner_request", min_length=1, max_length=120)
    force: bool = False

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class MarkSafeRequest(BaseModel):
    note: str = Field(default="", max_length=1000)


class CancelShutdownRequest(BaseModel):
    reason: str = Field(default="owner_cancel", min_length=1, max_length=120)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class ResolveCleanupRequest(BaseModel):
    release: bool = False
    force: bool = False
    note: str = Field(default="", max_length=1000)


class ResolveCreateRequest(BaseModel):
    release: bool = False
    provider_id: str | None = None
    note: str = Field(default="", max_length=1000)


class ConfirmInventoryRequest(BaseModel):
    note: str = Field(default="", max_length=1000)


class AdoptSessionRequest(BaseModel):
    provider_kind: str = Field(min_length=1, max_length=40)
    remote_id: str = Field(min_length=1, max_length=200)
    workload: str = Field(min_length=1, max_length=80)
    purpose: str = Field(min_length=1, max_length=200)
    gpu: str | None = Field(default=None, min_length=1, max_length=40)
    account_ref: str | None = Field(default=None, max_length=80)
    volume_gb: int | None = Field(default=None, ge=1, le=10000)
    ttl_minutes: int | None = Field(default=None, ge=15, le=1440)

    @field_validator("purpose", "remote_id", "workload")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


def create_app(kernel: Kernel, store: Store, settings: Settings) -> FastAPI:
    app = FastAPI(
        title="GPU Lease",
        version="0.1.0",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)
        if request.url.path.startswith("/v1"):
            if not settings.api_token:
                return JSONResponse(
                    {"error": {"code": "unavailable", "message": "API token is not configured"}},
                    status_code=503,
                )
            supplied = request.headers.get("authorization") or ""
            expected = f"Bearer {settings.api_token}"
            if not hmac.compare_digest(supplied, expected):
                return JSONResponse(
                    {"error": {"code": "authentication", "message": "invalid bearer token"}},
                    status_code=401,
                )
        if request.method in {"POST", "PUT", "PATCH"}:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > MAX_BODY_BYTES:
                    return JSONResponse(
                        {"error": {"code": "request_too_large", "message": "request body is too large"}},
                        status_code=413,
                    )
            request._body = bytes(body)
        return await call_next(request)

    def auth(authorization: str | None = Header(default=None)) -> None:
        if not settings.api_token:
            raise HTTPException(status_code=503, detail="GPU_LEASE_API_TOKEN is not configured")
        expected = f"Bearer {settings.api_token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="invalid bearer token")

    @app.exception_handler(NoCapacity)
    async def no_capacity(_request: Request, exc: NoCapacity):
        return JSONResponse(
            {"error": {"code": "capacity", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(UnknownWorkload)
    async def unknown_workload(_request: Request, exc: UnknownWorkload):
        return JSONResponse(
            {"error": {"code": "not_found", "message": str(exc)}},
            status_code=404,
        )

    @app.exception_handler(KernelError)
    async def kernel_error(_request: Request, exc: KernelError):
        return JSONResponse(
            {"error": {"code": "conflict", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(StateConflict)
    async def state_conflict(_request: Request, exc: StateConflict):
        return JSONResponse(
            {"error": {"code": "conflict", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(CapacityExceeded)
    async def capacity_exceeded(_request: Request, exc: CapacityExceeded):
        return JSONResponse(
            {"error": {"code": "capacity", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(IntentConflict)
    async def intent_conflict(_request: Request, exc: IntentConflict):
        return JSONResponse(
            {"error": {"code": "conflict", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(StoreError)
    async def store_error(_request: Request, exc: StoreError):
        return JSONResponse(
            {"error": {"code": "conflict", "message": str(exc)}},
            status_code=409,
        )

    @app.exception_handler(ProviderError)
    async def provider_error(_request: Request, exc: ProviderError):
        status = 429 if exc.kind.value == "rate_limited" else 502
        body: dict[str, Any] = {
            "error": {"code": exc.kind.value, "message": str(exc)}
        }
        headers = {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(body, status_code=status, headers=headers)

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "schema": SCHEMA_VERSION}

    @app.get("/v1/providers", dependencies=[Depends(auth)])
    def providers():
        return {
            "providers": [
                {
                    "kind": kind,
                    "account_ref": item.account_ref,
                    "image": item.image,
                }
                for kind, item in sorted(settings.providers.items())
            ]
        }

    @app.get("/v1/capacity", dependencies=[Depends(auth)])
    def capacity(
        workload: str = Query(min_length=1, max_length=80),
        gpu: str = Query(default="auto", max_length=40),
        providers: str | None = Query(default=None),
        volume_gb: int | None = Query(default=None, ge=1, le=10000),
    ):
        request = LaunchRequest(
            workload=workload,
            purpose="capacity probe",
            intent_id=str(uuid.uuid4()),
            gpu=gpu,
            providers=tuple(
                item.strip() for item in (providers or "").split(",") if item.strip()
            ),
            volume_gb=volume_gb,
        )
        result = kernel.offers(request)
        return {
            "workload": workload,
            "offers": [offer.to_public() for offer in result.offers],
            "errors": result.errors,
        }

    @app.post("/v1/sessions", status_code=202, dependencies=[Depends(auth)])
    def create_session(body: CreateSessionRequest):
        intent_id = body.intent_id or str(uuid.uuid4())
        try:
            canonical = str(uuid.UUID(intent_id))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(status_code=400, detail="intent_id must be a UUID")
        if canonical != intent_id:
            raise HTTPException(status_code=400, detail="intent_id must be canonical")
        intent = kernel.launch(
            LaunchRequest(
                workload=body.workload,
                purpose=body.purpose,
                intent_id=intent_id,
                gpu=body.gpu,
                providers=tuple(body.providers),
                volume_gb=body.volume_gb,
                ttl_minutes=body.ttl_minutes or settings.default_ttl_minutes,
            )
        )
        session = store.get_session(intent.session_id)
        return {
            "session_id": intent.session_id,
            "created": intent.created,
            "state": session["state"] if session else "reserved",
            "provider": session["provider_kind"] if session else None,
            "gpu": _session_gpu(store, intent.session_id),
        }

    @app.post("/v1/sessions/adopt", status_code=201, dependencies=[Depends(auth)])
    def adopt_session(body: AdoptSessionRequest):
        return kernel.adopt(
            provider_kind=body.provider_kind,
            remote_id=body.remote_id,
            workload=body.workload,
            purpose=body.purpose,
            account_ref=body.account_ref,
            gpu_model=body.gpu,
            volume_gb=body.volume_gb,
            ttl_minutes=body.ttl_minutes,
        )

    @app.get("/v1/sessions", dependencies=[Depends(auth)])
    def list_sessions(limit: int = Query(default=100, ge=1, le=500)):
        return {"sessions": [_public(row) for row in store.list_sessions(limit=limit)]}

    @app.get("/v1/sessions/{session_id}", dependencies=[Depends(auth)])
    def session_status(session_id: str):
        if store.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="session does not exist")
        return kernel.status(session_id)

    @app.post("/v1/sessions/{session_id}/renew", dependencies=[Depends(auth)])
    def renew_session(session_id: str):
        _require_session(store, session_id)
        return kernel.renew(session_id)

    @app.post("/v1/sessions/{session_id}/mark-safe", dependencies=[Depends(auth)])
    def mark_safe(session_id: str, body: MarkSafeRequest):
        _require_session(store, session_id)
        if not kernel.mark_safe(session_id, body.note):
            raise HTTPException(
                status_code=409,
                detail="session is not running or is already marked safe",
            )
        return {"session_id": session_id, "safe_to_delete": True}

    @app.post("/v1/sessions/{session_id}/shutdown", status_code=202, dependencies=[Depends(auth)])
    def shutdown(session_id: str, body: ShutdownRequest):
        _require_session(store, session_id)
        shutdown_id = kernel.request_shutdown(
            session_id,
            reason=body.reason,
            force=body.force,
            forced_by="api" if body.force else None,
        )
        return {
            "session_id": session_id,
            "shutdown_id": shutdown_id,
            "state": (kernel.shutdown_status(session_id) or {}).get("state"),
            "forced": body.force,
        }

    @app.get("/v1/sessions/{session_id}/shutdown", dependencies=[Depends(auth)])
    def shutdown_status(session_id: str):
        status = kernel.shutdown_status(session_id)
        if status is None:
            raise HTTPException(status_code=404, detail="shutdown does not exist")
        return status

    @app.post("/v1/sessions/{session_id}/shutdown/cancel", dependencies=[Depends(auth)])
    def cancel_shutdown(session_id: str, body: CancelShutdownRequest):
        _require_session(store, session_id)
        kernel.cancel_shutdown(session_id, reason=body.reason)
        return {"session_id": session_id, "state": "cancelled"}

    @app.post("/v1/sessions/{session_id}/reconcile", dependencies=[Depends(auth)])
    def reconcile(session_id: str):
        _require_session(store, session_id)
        return kernel.reconcile(session_id)

    @app.post("/v1/sessions/{session_id}/abandon", dependencies=[Depends(auth)])
    def abandon(session_id: str):
        _require_session(store, session_id)
        kernel.abandon(session_id)
        return {"session_id": session_id, "state": "failed"}

    @app.post("/v1/sessions/{session_id}/shutdown/resolve", dependencies=[Depends(auth)])
    def resolve_cleanup(session_id: str, body: ResolveCleanupRequest):
        _require_session(store, session_id)
        kernel.resolve_cleanup(
            session_id, release=body.release, force=body.force, note=body.note
        )
        return {"session_id": session_id, "released": body.release}

    @app.post(
        "/v1/sessions/{session_id}/shutdown/confirm-inventory",
        dependencies=[Depends(auth)],
    )
    def confirm_inventory(session_id: str, body: ConfirmInventoryRequest):
        _require_session(store, session_id)
        return kernel.confirm_inventory(session_id, body.note)

    @app.post("/v1/sessions/{session_id}/provision", dependencies=[Depends(auth)])
    def retry_provision(session_id: str):
        _require_session(store, session_id)
        kernel.retry_provision(session_id)
        return {"session_id": session_id, "state": "starting"}

    @app.post("/v1/sessions/{session_id}/resolve-create", dependencies=[Depends(auth)])
    def resolve_create(session_id: str, body: ResolveCreateRequest):
        _require_session(store, session_id)
        return kernel.resolve_create(
            session_id,
            release=body.release,
            provider_id=body.provider_id,
            note=body.note,
        )

    @app.get("/v1/events", dependencies=[Depends(auth)])
    def events(
        session_id: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        after_id: int | None = Query(default=None, ge=0),
    ):
        return {
            "events": store.list_events(
                session_id=session_id, limit=limit, after_id=after_id
            )
        }

    return app


def _require_session(store: Store, session_id: str) -> None:
    if store.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="session does not exist")


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "workload": row["workload"],
        "provider": row["provider_kind"],
        "state": row["state"],
        "purpose": row["purpose"],
        "hourly_rate": row.get("hourly_rate"),
        "currency": row.get("currency"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _session_gpu(store: Store, session_id: str) -> str | None:
    command = store.get_latest_command(session_id, "launch")
    if command is None:
        return None
    import json

    payload = json.loads(command["payload"])
    attempt = payload.get("attempt")
    if isinstance(attempt, dict):
        return attempt.get("gpu_model")
    candidates = payload.get("candidates")
    if isinstance(candidates, list) and candidates:
        return candidates[0].get("gpu_model")
    return None
