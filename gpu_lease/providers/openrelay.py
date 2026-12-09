"""OpenRelay provider adapter using its stable /v1 pod and VM APIs."""

from __future__ import annotations

import shlex
from typing import Any, Mapping
from urllib.parse import quote

from gpu_lease.providers.base import (
    CapacityItem,
    DeletionResult,
    JsonApiClient,
    LaunchSpec,
    ProviderCapabilities,
    ProviderCheck,
    ProviderError,
    ProviderErrorKind,
    ProviderPod,
    SSHConnection,
    StorageResource,
)


class OpenRelayProvider(JsonApiClient):
    kind = "openrelay"
    DEFAULT_BASE_URL = "https://api.openrelay.inc"

    def __init__(
        self,
        *,
        api_key: str,
        ssh_key_ids: tuple[str, ...],
        base_url: str = DEFAULT_BASE_URL,
        transport=None,
        timeout: float = 20.0,
    ) -> None:
        super().__init__(
            api_key=api_key, base_url=base_url, transport=transport, timeout=timeout
        )
        self.ssh_key_ids = tuple(ssh_key_ids)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.kind,
            create_idempotency=(
                "Successful 2xx create response replayed for 24 hours with the same key and body; "
                "non-2xx responses are not cached."
            ),
            provider_runtime_deadline=False,
            update_runtime_deadline=False,
            independently_billed_storage=False,
            notes=(
                "Pod /workspace storage is deleted with the pod.",
                "No provider-side maximum runtime was established in current API documentation.",
                "SSH host key is not returned by the provider detail API; bridge setup must verify it separately.",
            ),
        )

    def check(self, image: str | None = None) -> ProviderCheck:
        """Read-only API/config preflight; never creates or deletes resources."""
        notes: list[str] = []
        api_ok = False
        offers = 0
        try:
            items = self.capacity()
            offers = sum(1 for item in items if item.available is True)
            api_ok = True
        except ProviderError as exc:
            notes.append(f"API: {exc}")

        ssh_key_ok = bool(self.ssh_key_ids) and all(
            key.strip() for key in self.ssh_key_ids
        )
        if not ssh_key_ok:
            notes.append("SSH key: configure at least one OpenRelay SSH key ID")

        image_ok = bool(image) if image is not None else None
        if image is not None and not image:
            notes.append("image: workload has no OpenRelay image")
        return ProviderCheck(
            self.kind, api_ok, ssh_key_ok, offers, image_ok=image_ok, notes=tuple(notes)
        )

    def capacity(self) -> list[CapacityItem]:
        payload = self.request_json("GET", "/v1/pods/capacity")
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay capacity response has no items array")
        result = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("gpuModelId"), str):
                raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay returned a malformed GPU capacity item")
            name = str(item.get("name") or "")
            is_l4 = name.strip().upper().removeprefix("NVIDIA ") == "L4"
            free_units = item.get("freeUnits")
            try:
                rate = int(item["rateOnDemandCentsPerHour"]) / 100
            except (KeyError, TypeError, ValueError):
                rate = None
            result.append(
                CapacityItem(
                    gpu_model="L4" if is_l4 else name,
                    available=(bool(free_units and free_units > 0) if isinstance(free_units, int) else None),
                    availability=("available" if free_units else "none") if isinstance(free_units, int) else None,
                    hourly_rate=rate,
                    currency="USD",
                    provider_model_id=item["gpuModelId"],
                )
            )
        return result

    def create(self, spec: LaunchSpec, *, idempotency_key: str) -> ProviderPod:
        spec.validate()
        if spec.gpu_model.strip().upper() != "L4":
            raise ValueError("OpenRelay launches are restricted to NVIDIA L4")
        if not idempotency_key.strip():
            raise ValueError("OpenRelay create requires a stable idempotency key")
        if not self.ssh_key_ids or any(not key.strip() for key in self.ssh_key_ids):
            raise ProviderError(ProviderErrorKind.INVALID_REQUEST, "at least one configured OpenRelay SSH key is required")
        if spec.volume_gb > 1024:
            raise ValueError("OpenRelay volume size cannot exceed 1024 GB")
        candidates = [item for item in self.capacity() if item.gpu_model == "L4"]
        if not candidates:
            raise ProviderError(ProviderErrorKind.CAPACITY, "OpenRelay does not currently report an L4 pod model")
        capacity = candidates[0]
        if capacity.available is False:
            raise ProviderError(
                ProviderErrorKind.CAPACITY,
                "OpenRelay reports no free L4 pod capacity",
                retryable=True,
            )
        if capacity.available is None:
            raise ProviderError(
                ProviderErrorKind.UNKNOWN,
                "OpenRelay L4 capacity is unknown; refusing launch without an availability result",
            )
        request: dict[str, Any] = {
            "name": spec.marked_name(256),
            "gpuModelId": capacity.provider_model_id,
            "gpuCount": 1,
            "image": spec.image,
            "sshKeyIds": list(self.ssh_key_ids),
            "volumeGb": spec.volume_gb,
            "public": False,
        }
        if spec.environment:
            request["envVars"] = dict(spec.environment)
        payload = self.request_json(
            "POST",
            "/v1/pods",
            payload=request,
            expected_statuses=(200, 201),
            idempotency_key=idempotency_key,
        )
        return self._pod(payload)

    def list_pods(self) -> list[ProviderPod]:
        result: list[ProviderPod] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(1000):
            query: dict[str, Any] = {"limit": 100}
            if cursor:
                query["cursor"] = cursor
            payload = self.request_json("GET", "/v1/pods", query=query)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay pod list response is malformed")
            result.extend(self._pod(item) for item in payload["items"])
            next_cursor = payload.get("nextCursor")
            if not next_cursor:
                return result
            if not isinstance(next_cursor, str) or next_cursor in seen:
                raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay pod pagination cursor repeated or was invalid")
            seen.add(next_cursor)
            cursor = next_cursor
        raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay pod listing exceeded the pagination safety limit")

    def inspect(self, pod_id: str) -> ProviderPod | None:
        try:
            payload = self.request_json("GET", f"/v1/vms/{quote(pod_id, safe='')}")
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return None
            raise
        return self._pod(payload)

    def connection(self, pod_id: str) -> SSHConnection | None:
        try:
            payload = self.request_json("GET", f"/v1/vms/{quote(pod_id, safe='')}/detail")
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return None
            raise
        if not isinstance(payload, dict):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay VM detail response is malformed")
        host = payload.get("sshHost")
        username = payload.get("sshHandle")
        port = payload.get("sshPort")
        # Live OpenRelay detail returns an `sshCommand` such as
        # "ssh <handle>@<host>" (optionally with -p) and no explicit port/user.
        parsed = _parse_ssh_command(payload.get("sshCommand"))
        if parsed is not None:
            parsed_host, parsed_port, parsed_username = parsed
            if not isinstance(host, str) or not host:
                host = parsed_host
            if not isinstance(username, str) or not username:
                username = parsed_username
            if not isinstance(port, int):
                port = parsed_port
        if not isinstance(port, int) or port < 1 or port > 65535:
            port = 22
        if not isinstance(host, str) or not host or not isinstance(username, str) or not username:
            return None
        return SSHConnection(
            host=host,
            port=port,
            username=str(payload.get("sshUser") or username),
            ready=bool(payload.get("sshReady")),
        )

    def terminate(self, pod_id: str) -> DeletionResult:
        path = f"/v1/vms/{quote(pod_id, safe='')}/terminate"
        try:
            response = self.request_json("POST", path, expected_statuses=(200,))
        except ProviderError as exc:
            if exc.kind != ProviderErrorKind.NOT_FOUND:
                raise
            response = None
        current = self.inspect(pod_id)
        if current is None:
            return DeletionResult(pod_id, response is not None, True, "VM detail endpoint confirms absence")
        if current.state == "terminated":
            return DeletionResult(pod_id, True, True, "VM detail endpoint reports terminated")
        accepted = isinstance(response, dict) and response.get("status") == "terminated"
        return DeletionResult(
            pod_id,
            accepted,
            False,
            f"termination not yet confirmed; provider status is {current.raw_status}",
        )

    def list_storage(self, pod_id: str) -> list[StorageResource]:
        try:
            payload = self.request_json("GET", f"/v1/vms/{quote(pod_id, safe='')}/detail")
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                raise ProviderError(
                    ProviderErrorKind.NOT_FOUND,
                    "OpenRelay VM is absent; attached storage must have been inventoried before termination",
                ) from exc
            raise
        if not isinstance(payload, dict):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "OpenRelay VM detail response is malformed")
        volume_size = payload.get("volumeGb")
        if not isinstance(volume_size, int) or volume_size <= 0:
            return [
                StorageResource(
                    provider_id=f"openrelay-pod-volume:{pod_id}",
                    kind="pod_volume",
                    size_gb=None,
                    attached_resource_ids=(f"pod:{pod_id}",),
                    shared=False,
                    deleted_with_pod=True,
                    billing_note="OpenRelay VM detail did not report the attached volume size.",
                    inventory_complete=False,
                    inventory_note="pod volume metadata is missing or invalid",
                )
            ]
        return [
            StorageResource(
                provider_id=f"openrelay-pod-volume:{pod_id}",
                kind="pod_volume",
                size_gb=volume_size,
                attached_resource_ids=(f"pod:{pod_id}",),
                shared=False,
                deleted_with_pod=True,
                billing_note="Included with the pod; deleted by provider pod termination.",
            )
        ]

    def delete_storage(self, storage_id: str) -> DeletionResult:
        prefix = "openrelay-pod-volume:"
        if not storage_id.startswith(prefix):
            raise ProviderError(ProviderErrorKind.UNSUPPORTED, "unknown OpenRelay storage resource type")
        pod_id = storage_id[len(prefix) :]
        if not pod_id:
            raise ValueError("storage ID is missing the pod identifier")
        pod = self.inspect(pod_id)
        if pod is None or pod.state == "terminated":
            return DeletionResult(storage_id, True, True, "pod volume is removed with the terminated pod")
        raise ProviderError(
            ProviderErrorKind.UNSUPPORTED,
            "OpenRelay pod volume has no separate delete operation; terminate and verify the pod instead",
        )

    @staticmethod
    def _pod(payload: Any) -> ProviderPod:
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN,
                "OpenRelay returned a malformed pod response; create outcome may be uncertain",
                outcome_uncertain=True,
            )
        raw_status = str(payload.get("status") or "unknown").casefold()
        state = {
            "pending": "starting",
            "queued": "starting",
            "deploying": "starting",
            "running": "running",
            "stopped": "stopped",
            "interrupted": "unreachable",
            "failed": "failed",
            "terminated": "terminated",
        }.get(raw_status, "unknown")
        try:
            cents = payload.get("pricePerHourCents")
            hourly_rate = None if cents is None else int(cents) / 100
        except (TypeError, ValueError):
            hourly_rate = None
        gpu_count = payload.get("gpuCount")
        volume_gb = payload.get("volumeGb")
        evidence: dict[str, Any] = {
            "status_reason": payload.get("statusReason"),
            "provisioning_stage": payload.get("provisioningStage"),
            "non_billable": payload.get("nonBillable"),
        }
        return ProviderPod(
            provider_id=payload["id"],
            name=str(payload.get("name") or payload["id"]),
            state=state,
            raw_status=raw_status,
            gpu_model=payload.get("gpuModelName") or payload.get("gpuModelId"),
            gpu_count=gpu_count if isinstance(gpu_count, int) else None,
            volume_gb=volume_gb if isinstance(volume_gb, int) else None,
            hourly_rate=hourly_rate,
            currency="USD",
            created_at=payload.get("createdAt"),
            endpoint_url=payload.get("endpointUrl"),
            storage_ids=(f"openrelay-pod-volume:{payload['id']}",) if isinstance(volume_gb, int) and volume_gb > 0 else (),
            evidence=evidence,
        )


def _parse_ssh_command(value: Any) -> tuple[str, int, str] | None:
    """Parse an OpenRelay ``ssh <user>@<host> [-p <port>]`` command string."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        tokens = shlex.split(value)
    except ValueError:
        return None
    if not tokens or tokens[0] != "ssh":
        return None
    port: int | None = None
    target: str | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in {"-p", "-P"} and index + 1 < len(tokens):
            try:
                port = int(tokens[index + 1])
            except ValueError:
                port = None
            index += 2
            continue
        if not token.startswith("-"):
            target = token
        index += 1
    if target is None or "@" not in target:
        return None
    username, _, host = target.partition("@")
    if not username or not host:
        return None
    if port is None or port < 1 or port > 65535:
        port = 22
    return host, port, username
