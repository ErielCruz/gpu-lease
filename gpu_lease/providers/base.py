"""Provider-neutral models and HTTP boundary for GPU pod connectors."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol


class ProviderErrorKind(str, Enum):
    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    INVALID_REQUEST = "invalid_request"
    CAPACITY = "capacity"
    BILLING = "billing"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    CONFLICT = "conflict"
    TRANSIENT = "transient"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class ProviderError(RuntimeError):
    """Sanitized typed error; never includes request headers or credentials."""

    def __init__(
        self,
        kind: ProviderErrorKind,
        message: str,
        *,
        status_code: int | None = None,
        provider_code: str | None = None,
        retry_after: int | None = None,
        retryable: bool = False,
        outcome_uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.provider_code = provider_code
        self.retry_after = retry_after
        self.retryable = retryable
        self.outcome_uncertain = outcome_uncertain


class AuthenticationError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.AUTHENTICATION, message, **details)


class AuthorizationError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.AUTHORIZATION, message, **details)


class CapacityError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        details.setdefault("retryable", True)
        super().__init__(ProviderErrorKind.CAPACITY, message, **details)


class InvalidRequestError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.INVALID_REQUEST, message, **details)


class PaymentRequiredError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.BILLING, message, **details)


class ProviderProtocolError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.UNKNOWN, message, **details)


class ProviderUnavailableError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        details.setdefault("retryable", True)
        super().__init__(ProviderErrorKind.TRANSIENT, message, **details)


class RateLimitedError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        details.setdefault("retryable", True)
        super().__init__(ProviderErrorKind.RATE_LIMITED, message, **details)


class ResourceConflictError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        details.setdefault("outcome_uncertain", True)
        super().__init__(ProviderErrorKind.CONFLICT, message, **details)


class ResourceNotFoundError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ProviderErrorKind.NOT_FOUND, message, **details)


class UnknownOutcomeError(ProviderError):
    def __init__(self, message: str, **details: Any) -> None:
        details.setdefault("outcome_uncertain", True)
        super().__init__(ProviderErrorKind.TRANSIENT, message, **details)


class TransportFailure(OSError):
    """A request failed before a response was received."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward bearer authorization to a redirect target."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


# Public: also used by adapters whose request must stay on the host they
# pinned trust to. A refused redirect surfaces as urllib's HTTPError.
HTTPS_OPENER = urllib.request.build_opener(_NoRedirect())


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse: ...


class UrllibTransport:
    """Standard-library HTTPS transport, injectable for fixture tests."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        request = urllib.request.Request(
            url, data=body, headers=dict(headers), method=method.upper()
        )
        try:
            with HTTPS_OPENER.open(request, timeout=timeout) as response:
                return HttpResponse(
                    response.status,
                    dict(response.headers.items()),
                    response.read(),
                )
        except urllib.error.HTTPError as response:
            return HttpResponse(
                response.code,
                dict(response.headers.items()),
                response.read(),
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Do not include the exception string: some handlers include the full URL.
            raise TransportFailure("provider request failed before a response was received") from exc


# Explicitly permitted models; provider IDs must match the requested model.
RUNPOD_GPU_IDS = {
    "L4": "NVIDIA L4",
    "RTX 2000 ADA": "NVIDIA RTX 2000 Ada Generation",
    "RTX 4000 ADA": "NVIDIA RTX 4000 Ada Generation",
    "RTX A6000": "NVIDIA RTX A6000",
}

# Hyperstack calls its hardware configurations "flavors". "region" is only the
# preferred region; the adapter discovers any account environment whose region
# offers the flavor and has stock.
HYPERSTACK_FLAVORS = {
    "RTX A4000": {
        "flavor": "n3-RTX-A4000x1",
        "gpu": "RTX-A4000",
        "pricebook": "RTX-A4000",
        "region": "NORWAY-1",
    },
    "RTX A6000": {
        "flavor": "n3-RTX-A6000x1",
        "gpu": "RTX-A6000",
        "pricebook": "RTX-A6000",
        "region": "CANADA-1",
    },
}
HYPERSTACK_GPU_IDS = {name: spec["gpu"] for name, spec in HYPERSTACK_FLAVORS.items()}

# Current launch policy: only Hyperstack RTX A4000 is enabled. Other providers
# and GPU models stay implemented but are not configured, offered, or launched.
ENABLED_PROVIDERS = ("hyperstack",)
ALL_GPU_MODEL_IDS = {
    "hyperstack": {"RTX A4000": HYPERSTACK_GPU_IDS["RTX A4000"]},
}

# LaunchSpec is shared by every adapter; each adapter still enforces its own
# allowlist in create(). The union only rejects unsupported names.
ALL_GPU_MODEL_NAMES = tuple(
    dict.fromkeys(name for models in ALL_GPU_MODEL_IDS.values() for name in models)
)


def provider_enabled(provider_kind: str) -> bool:
    """Return whether the current launch policy enables this provider."""
    return provider_kind in ENABLED_PROVIDERS


def permitted_gpu_models(provider_kind: str) -> tuple[str, ...]:
    """Return the owner-approved display model names for one provider."""
    return tuple(ALL_GPU_MODEL_IDS.get(provider_kind, ()))


def provider_gpu_id(provider_kind: str, gpu_model: str) -> str | None:
    """Map a permitted display name to the provider's own model identifier."""
    requested = gpu_model.strip().upper()
    for name, identifier in ALL_GPU_MODEL_IDS.get(provider_kind, {}).items():
        if name.upper() == requested:
            return identifier
    return None


def normalize_gpu_model(value: str) -> str:
    """Compare vendor spellings such as ``NVIDIA RTX A4000`` and ``RTX-A4000``."""
    return "".join(char for char in value.upper() if char.isalnum())


@dataclass(frozen=True)
class LaunchSpec:
    intent_id: str
    name: str
    image: str
    purpose: str
    gpu_model: str = "L4"
    gpu_count: int = 1
    volume_gb: int = 120
    environment: Mapping[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        for label, value in (
            ("intent_id", self.intent_id),
            ("name", self.name),
            ("image", self.image),
            ("purpose", self.purpose),
        ):
            if not value.strip():
                raise ValueError(f"{label} must not be empty")
        if self.gpu_model.strip().upper() not in {
            name.upper() for name in ALL_GPU_MODEL_NAMES
        }:
            raise ValueError("GPU model is not in the permitted list")
        if self.gpu_count != 1:
            raise ValueError("app-managed launches require exactly one GPU")
        if self.volume_gb < 10:
            raise ValueError("volume_gb must be at least 10")
        for key, value in self.environment.items():
            if not isinstance(key, str) or not key or not isinstance(value, str):
                raise ValueError("environment must contain non-empty string keys and string values")

    def marked_name(self, max_length: int) -> str:
        """Add a stable marker so an uncertain non-idempotent create can be reconciled."""
        marker = re.sub(r"[^A-Za-z0-9]", "", self.intent_id)[:12]
        if len(marker) < 8:
            raise ValueError("intent_id must contain at least eight alphanumeric characters")
        suffix = f"-gpu-lease-{marker}"
        if max_length <= len(suffix):
            raise ValueError("max_length is too small to fit the launch marker")
        prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", self.name).strip("-._") or "gpu-lease"
        return f"{prefix[: max_length - len(suffix)]}{suffix}"


@dataclass(frozen=True)
class CapacityItem:
    gpu_model: str
    available: bool | None
    availability: str | None
    hourly_rate: float | None
    currency: str
    provider_model_id: str


@dataclass(frozen=True)
class SSHConnection:
    host: str
    port: int
    username: str
    ready: bool
    host_key_fingerprint: str | None = None
    # Stable per-resource known_hosts name. Hyperstack can reassign a public IP
    # to a new VM, so keying trust by IP alone would collide with the old host.
    host_key_alias: str | None = None


@dataclass(frozen=True)
class ProviderPod:
    provider_id: str
    name: str
    state: str
    raw_status: str
    gpu_model: str | None
    gpu_count: int | None
    volume_gb: int | None
    hourly_rate: float | None
    currency: str
    created_at: str | None
    endpoint_url: str | None = None
    ssh: SSHConnection | None = None
    storage_ids: tuple[str, ...] = ()
    evidence: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StorageResource:
    provider_id: str
    kind: str
    size_gb: int | None
    attached_resource_ids: tuple[str, ...]
    shared: bool
    deleted_with_pod: bool
    billing_note: str
    inventory_complete: bool = True
    inventory_note: str | None = None


@dataclass(frozen=True)
class DeletionResult:
    provider_id: str
    request_accepted: bool
    absence_confirmed: bool
    evidence: str


@dataclass(frozen=True)
class ProviderCapabilities:
    provider: str
    create_idempotency: str
    provider_runtime_deadline: bool
    update_runtime_deadline: bool
    independently_billed_storage: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderCheck:
    """Read-only preflight result; never includes credentials."""

    provider: str
    api_ok: bool
    ssh_key_ok: bool
    offers: int
    image_ok: bool | None = None
    notes: tuple[str, ...] = ()


def parse_json(response: HttpResponse, *, allow_empty: bool = False) -> Any:
    if not response.body:
        if allow_empty:
            return None
        raise ProviderError(
            ProviderErrorKind.UNKNOWN,
            "provider returned an empty response body",
            status_code=response.status,
        )
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError(
            ProviderErrorKind.UNKNOWN,
            "provider returned invalid JSON",
            status_code=response.status,
        ) from exc


def request_url(base_url: str, path: str, query: Mapping[str, Any] | None = None) -> str:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if query:
        values: list[tuple[str, str]] = []
        for key, value in query.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                values.extend((key, str(item)) for item in value)
            else:
                values.append((key, str(value)))
        if values:
            url = f"{url}?{urllib.parse.urlencode(values)}"
    return url


def classify_http_error(
    status: int,
    payload: Any,
    headers: Mapping[str, str],
    *,
    mutating: bool,
) -> ProviderError:
    detail = "provider request failed"
    code: str | None = None
    if isinstance(payload, dict):
        raw_detail = payload.get("detail") or payload.get("message") or payload.get("title")
        if not isinstance(raw_detail, str) or not raw_detail:
            # Hyperstack returns fields as {"errors": {"length": ["..."]}}.
            errors = payload.get("errors")
            if isinstance(errors, dict):
                raw_detail = next(
                    (
                        values[0]
                        for values in errors.values()
                        if isinstance(values, list)
                        and values
                        and isinstance(values[0], str)
                    ),
                    None,
                )
        if isinstance(raw_detail, str) and raw_detail:
            detail = raw_detail[:500]
        raw_code = payload.get("code") or payload.get("errorCode") or payload.get("error_reason")
        if isinstance(raw_code, str):
            code = raw_code[:100]

    lowered = f"{code or ''} {detail}".casefold()
    if status == 401:
        kind = ProviderErrorKind.AUTHENTICATION
    elif status == 403:
        kind = ProviderErrorKind.AUTHORIZATION
    elif status == 404:
        kind = ProviderErrorKind.NOT_FOUND
    elif status == 402:
        kind = ProviderErrorKind.BILLING
    elif status == 429:
        kind = ProviderErrorKind.RATE_LIMITED
    elif status == 409:
        kind = ProviderErrorKind.CONFLICT
    elif status in {400, 422}:
        kind = ProviderErrorKind.CAPACITY if "capacity" in lowered else ProviderErrorKind.INVALID_REQUEST
    elif status == 503 and any(word in lowered for word in ("capacity", "insufficient_gpu")):
        kind = ProviderErrorKind.CAPACITY
    elif status >= 500:
        kind = ProviderErrorKind.TRANSIENT
    else:
        kind = ProviderErrorKind.UNKNOWN

    try:
        retry_after = int(headers.get("Retry-After") or headers.get("retry-after") or "")
    except ValueError:
        retry_after = None
    retryable = kind in {
        ProviderErrorKind.RATE_LIMITED,
        ProviderErrorKind.TRANSIENT,
        ProviderErrorKind.CAPACITY,
    }
    uncertain = mutating and (status >= 500 or status == 409)
    return ProviderError(
        kind,
        detail,
        status_code=status,
        provider_code=code,
        retry_after=retry_after,
        retryable=retryable,
        outcome_uncertain=uncertain,
    )


class JsonApiClient:
    """Authenticated JSON client shared by provider adapters."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        transport: HttpTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        if not api_key.strip():
            raise ValueError("provider API key is required")
        if not base_url.startswith("https://"):
            raise ValueError("provider base URL must use HTTPS")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.transport = transport or UrllibTransport()
        self.timeout = timeout

    def _auth_headers(self) -> dict[str, str]:
        """Provider authentication headers; overridden for non-Bearer schemes."""
        return {"Authorization": f"Bearer {self._api_key}"}

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        payload: Any = None,
        expected_statuses: tuple[int, ...] = (200,),
        idempotency_key: str | None = None,
    ) -> Any:
        method = method.upper()
        headers = {**self._auth_headers(), "Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = self.transport.request(
                method,
                request_url(self.base_url, path, query),
                headers=headers,
                body=body,
                timeout=self.timeout,
            )
        except TransportFailure as exc:
            mutating = method not in {"GET", "HEAD"}
            raise ProviderError(
                ProviderErrorKind.TRANSIENT,
                "provider connection failed; remote outcome must be reconciled",
                retryable=not mutating,
                outcome_uncertain=mutating,
            ) from exc
        if response.status not in expected_statuses:
            try:
                problem = parse_json(response, allow_empty=True)
            except ProviderError:
                problem = None
            error = classify_http_error(
                response.status,
                problem,
                response.headers,
                mutating=method not in {"GET", "HEAD"},
            )
            safe_message = str(error)
            if len(self._api_key) >= 8:
                safe_message = safe_message.replace(self._api_key, "[redacted]")
                safe_message = safe_message.replace(f"Bearer {self._api_key}", "Bearer [redacted]")
            if safe_message != str(error):
                raise ProviderError(
                    error.kind,
                    safe_message,
                    status_code=error.status_code,
                    provider_code=error.provider_code,
                    retry_after=error.retry_after,
                    retryable=error.retryable,
                    outcome_uncertain=error.outcome_uncertain,
                )
            raise error
        return parse_json(response, allow_empty=response.status in {202, 204, 205})
