"""Runpod Pod adapter for REST API v2 (not Serverless workers)."""

from __future__ import annotations

import shlex
import time
import urllib.error
import urllib.request
from typing import Any, Iterable
from urllib.parse import quote

from gpu_lease.providers.base import (
    CapacityItem,
    DeletionResult,
    HTTPS_OPENER,
    JsonApiClient,
    LaunchSpec,
    RUNPOD_GPU_IDS,
    ProviderCapabilities,
    ProviderCheck,
    ProviderError,
    ProviderErrorKind,
    ProviderPod,
    SSHConnection,
    StorageResource,
)

HOSTKEY_HTTP_PORT = 8000
HOSTKEY_PATH = "/hostkey"
_HOSTKEY_SERVER = (
    "from http.server import BaseHTTPRequestHandler,HTTPServer\n"
    "from pathlib import Path\n"
    "class H(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        if self.path != '/hostkey':\n"
    "            self.send_error(404)\n"
    "            return\n"
    "        try:\n"
    "            data = Path('/etc/ssh/ssh_host_ed25519_key.pub').read_bytes()\n"
    "        except OSError:\n"
    "            self.send_error(503)\n"
    "            return\n"
    "        self.send_response(200)\n"
    "        self.send_header('Content-Length', str(len(data)))\n"
    "        self.end_headers()\n"
    "        self.wfile.write(data)\n"
    "    def log_message(self, *args):\n"
    "        pass\n"
    f"HTTPServer(('0.0.0.0', {HOSTKEY_HTTP_PORT}), H).serve_forever()\n"
)


def _hostkey_url(pod_id: str) -> str:
    """Runpod's TLS-authenticated proxy endpoint that publishes the host key."""
    return f"https://{pod_id}-{HOSTKEY_HTTP_PORT}.proxy.runpod.net{HOSTKEY_PATH}"


def _hostkey_startup() -> str:
    """Pod startup that publishes the SSH host key, then runs the image normally.

    Runpod's API does not expose a pod's host key, so GPU Lease reads it over
    Runpod's TLS-authenticated HTTPS proxy. The published key is public.
    """
    return (
        "ssh-keygen -A >/dev/null 2>&1 || true; "
        f"python3 -u -c {shlex.quote(_HOSTKEY_SERVER)} >/tmp/gpu-lease-hostkey.log 2>&1 & "
        "if [ -x /start.sh ]; then exec /start.sh; fi; "
        "if [ -x /opt/runpod/start.sh ]; then exec /opt/runpod/start.sh; fi; "
        "exec /bin/bash -c 'tail -f /dev/null'"
    )



class RunpodProvider(JsonApiClient):
    kind = "runpod"
    DEFAULT_BASE_URL = "https://api.runpod.io"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        transport=None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(
            api_key=api_key, base_url=base_url, transport=transport, timeout=timeout
        )

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.kind,
            create_idempotency=(
                "No REST API v2 create idempotency guarantee was found; use the persisted unique name marker "
                "to reconcile uncertain creates and never blindly repeat a create."
            ),
            provider_runtime_deadline=False,
            update_runtime_deadline=False,
            independently_billed_storage=True,
            notes=(
                "Uses standard Pods and the REST API v2; Serverless is not used to run GPU Lease workloads.",
                "Pod-local persistent mounts are deleted with the pod; network/global volumes are separate resources.",
                "Network and global volume deletion is verified with a follow-up provider lookup.",
                "SSH needs a registered account key, startSsh support in the selected image, and direct SSH for forwarding/SFTP.",
                "No provider-side maximum-runtime safeguard is documented for this API; only a worker deadline can be enforced.",
                "A Runpod volume may have remaining storage charges after a pod stops; do not equate stopped with zero-cost.",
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

        ssh_key_ok = False
        try:
            ssh_key_ok = any(key.strip() for key in self.list_ssh_keys())
            if not ssh_key_ok:
                notes.append("SSH key: no account SSH key is registered")
        except ProviderError as exc:
            notes.append(f"SSH key: {exc}")

        image_ok = bool(image) if image is not None else None
        if image is not None and not image:
            notes.append("image: workload has no Runpod image")
        return ProviderCheck(
            self.kind, api_ok, ssh_key_ok, offers, image_ok=image_ok, notes=tuple(notes)
        )

    def capacity(self) -> list[CapacityItem]:
        payload = self.request_json(
            "GET",
            "/v2/catalog/gpus",
            query={
                "include": "AVAILABILITY",
                "product": "POD",
                "cloud": "SECURE",
                "count": 1,
            },
        )
        gpus = payload.get("gpus") if isinstance(payload, dict) else None
        if not isinstance(gpus, list):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "Runpod GPU catalog response has no gpus array")
        result = []
        for gpu in gpus:
            if not isinstance(gpu, dict) or not isinstance(gpu.get("id"), str):
                raise ProviderError(ProviderErrorKind.UNKNOWN, "Runpod returned a malformed GPU catalog item")
            availability = gpu.get("availability")
            availability_text = str(availability).upper() if availability is not None else None
            price = gpu.get("price")
            try:
                hourly_rate = float(price["secure"]) if isinstance(price, dict) else None
            except (KeyError, TypeError, ValueError):
                hourly_rate = None
            result.append(
                CapacityItem(
                    gpu_model="L4" if gpu["id"] == "NVIDIA L4" else str(gpu.get("name") or gpu["id"]),
                    available=(True if availability_text in {"LOW", "MEDIUM", "HIGH"} else False if availability_text == "NONE" else None),
                    availability=availability_text,
                    hourly_rate=hourly_rate,
                    currency="USD",
                    provider_model_id=gpu["id"],
                )
            )
        return result

    def list_ssh_keys(self) -> tuple[str, ...]:
        payload = self.request_json("GET", "/v2/account/ssh-keys")
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "Runpod SSH key response is malformed")
        return tuple(keys)

    def create(self, spec: LaunchSpec, *, idempotency_key: str | None = None) -> ProviderPod:
        spec.validate()
        if spec.volume_gb > 4096:
            raise ValueError("Runpod pod-local persistent storage cannot exceed 4096 GB")
        if not any(key.strip() for key in self.list_ssh_keys()):
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                "Runpod has no registered SSH public key; refusing to create a pod without usable SSH",
            )
        requested_gpu = RUNPOD_GPU_IDS[spec.gpu_model.strip().upper()]
        candidates = [item for item in self.capacity() if item.provider_model_id == requested_gpu]
        if not candidates:
            raise ProviderError(ProviderErrorKind.CAPACITY, "Runpod catalog does not report the requested GPU")
        capacity = candidates[0]
        if capacity.available is False:
            raise ProviderError(
                ProviderErrorKind.CAPACITY,
                "Runpod reports no current secure-cloud availability for the requested GPU",
                retryable=True,
            )
        if capacity.available is None:
            raise ProviderError(ProviderErrorKind.UNKNOWN, "Runpod GPU availability is unknown; refusing launch")

        request: dict[str, Any] = {
            "name": spec.marked_name(191),
            "image": spec.image,
            "gpu": {"id": requested_gpu, "count": 1},
            "cloud": "SECURE",
            "disk": 50,
            "mounts": {"persistent": {"size": spec.volume_gb, "path": "/workspace"}},
            "ports": ["22/tcp", f"{HOSTKEY_HTTP_PORT}/http"],
            "startSsh": True,
            # Publish the pod's SSH host key on an HTTP port so GPU Lease can read
            # it over Runpod's TLS-authenticated proxy and enroll it strictly.
            "entrypoint": ["/bin/bash", "-c"],
            "cmd": [_hostkey_startup()],
        }
        if spec.environment:
            request["env"] = dict(spec.environment)
        try:
            payload = self.request_json(
                "POST",
                "/v2/pods",
                payload=request,
                expected_statuses=(201,),
            )
        except ProviderError as exc:
            if exc.status_code == 400 and exc.kind != ProviderErrorKind.CAPACITY:
                # Runpod documents 400 for both cross-field validation and
                # capacity refusal without a machine-readable discriminator.
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    f"Runpod returned an ambiguous 400 create refusal: {exc}",
                    status_code=400,
                    provider_code=exc.provider_code,
                    retryable=False,
                    outcome_uncertain=False,
                ) from exc
            raise
        return self._pod(payload)

    def list_pods(self) -> list[ProviderPod]:
        pages = self._list_pages("/v2/pods", "pods", include_cluster_pods=True)
        return [self._pod(item) for item in pages]

    def inspect(self, pod_id: str) -> ProviderPod | None:
        try:
            payload = self.request_json("GET", f"/v2/pods/{quote(pod_id, safe='')}")
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return None
            raise
        return self._pod(payload)

    def connection(self, pod_id: str) -> SSHConnection | None:
        pod = self.inspect(pod_id)
        return None if pod is None else pod.ssh

    def ssh_host_public_key(self, pod_id: str, *, timeout_seconds: float = 90.0) -> str:
        """Return the pod's ED25519 SSH host public key, read over Runpod's HTTPS proxy.

        The pod publishes the key on an HTTP port (see ``_hostkey_startup``); GPU
        Lease fetches it from ``https://<pod>-<port>.proxy.runpod.net/hostkey``,
        a channel authenticated by Runpod's TLS certificate, then enrolls it with
        strict checking. The published key is public, so no secret is exchanged.
        Redirects are refused: following one would hand the pinned key to a host
        that Runpod's certificate does not authenticate.
        """
        if not isinstance(pod_id, str) or not pod_id:
            raise ValueError("pod_id is required")
        url = _hostkey_url(pod_id)
        request = urllib.request.Request(url, headers={"User-Agent": "ComfyStudioManager/0.1"})
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        detail = "not reachable yet"
        while True:
            try:
                with HTTPS_OPENER.open(request, timeout=10) as response:
                    key = response.read(4096).decode("ascii", "replace").strip()
                if key.startswith("ssh-ed25519 "):
                    return key
                detail = "the pod returned an unexpected host-key format"
            except (urllib.error.URLError, OSError, ValueError) as exc:
                detail = f"{type(exc).__name__}: {exc}"
            if time.monotonic() >= deadline:
                break
            time.sleep(3)
        raise ProviderError(
            ProviderErrorKind.TRANSIENT,
            f"the pod host-key endpoint is not available yet ({detail})",
            retryable=True,
        )

    def terminate(self, pod_id: str) -> DeletionResult:
        path = f"/v2/pods/{quote(pod_id, safe='')}"
        try:
            self.request_json("DELETE", path, expected_statuses=(204,),)
            accepted = True
        except ProviderError as exc:
            if exc.kind != ProviderErrorKind.NOT_FOUND:
                raise
            accepted = False
        current = self.inspect(pod_id)
        if current is None:
            evidence = "GET pod returned not found after termination request"
            return DeletionResult(pod_id, accepted, True, evidence)
        if current.raw_status == "terminated":
            return DeletionResult(pod_id, accepted, True, "GET pod reports TERMINATED")
        return DeletionResult(
            pod_id,
            accepted,
            False,
            f"pod still exists with status {current.raw_status}",
        )

    def list_storage(self, pod_id: str) -> list[StorageResource]:
        """Inventory pod-local and externally mounted storage and all known consumers."""
        pod = self.inspect(pod_id)
        if pod is None:
            # The pod is already absent, so its pod-local disk is gone. Runpod
            # network/global volumes are independent owner-managed resources and
            # are not deleted by a pod shutdown; an absent pod has none attached.
            return []
        payload = self.request_json("GET", f"/v2/pods/{quote(pod_id, safe='')}")
        if not isinstance(payload, dict):
            raise ProviderError(ProviderErrorKind.UNKNOWN, "Runpod pod detail response is malformed")
        mounts = payload.get("mounts")
        # Runpod omits empty mount fields. Its v2 contract makes a pod-local
        # persistent disk mutually exclusive with network/global volumes. Only
        # infer absent arrays when a valid persistent mount is explicitly present
        # and no conflicting external mounts are reported.
        if isinstance(mounts, dict):
            persistent = mounts.get("persistent")
            if (isinstance(persistent, dict)
                    and isinstance(persistent.get("size"), int)
                    and not isinstance(persistent.get("size"), bool)
                    and persistent["size"] > 0
                    and isinstance(persistent.get("path"), str)
                    and persistent["path"].startswith("/")
                    and mounts.get("network", []) == []
                    and mounts.get("global", []) == []):
                mounts = {**mounts, "network": [], "global": []}
        if not isinstance(mounts, dict) or not all(key in mounts for key in ("persistent", "network", "global")):
            return [
                StorageResource(
                    provider_id=f"runpod-storage-inventory:{pod_id}",
                    kind="unknown",
                    size_gb=None,
                    attached_resource_ids=(f"pod:{pod_id}",),
                    shared=False,
                    deleted_with_pod=False,
                    billing_note="Runpod pod detail did not contain a complete mount inventory.",
                    inventory_complete=False,
                    inventory_note="persistent, network and global mount fields must all be present",
                )
            ]
        if not isinstance(mounts.get("network"), list) or not isinstance(mounts.get("global"), list):
            return [
                StorageResource(
                    provider_id=f"runpod-storage-inventory:{pod_id}",
                    kind="unknown",
                    size_gb=None,
                    attached_resource_ids=(f"pod:{pod_id}",),
                    shared=False,
                    deleted_with_pod=False,
                    billing_note="Runpod pod detail contained malformed mount inventory.",
                    inventory_complete=False,
                    inventory_note="network/global mounts must be arrays",
                )
            ]
        for mount_kind in ("network", "global"):
            for mount in mounts[mount_kind]:
                if (
                    not isinstance(mount, dict)
                    or not isinstance(mount.get("volumeId"), str)
                    or not mount["volumeId"].strip()
                ):
                    return [
                        StorageResource(
                            provider_id=f"runpod-storage-inventory:{pod_id}",
                            kind="unknown",
                            size_gb=None,
                            attached_resource_ids=(f"pod:{pod_id}",),
                            shared=False,
                            deleted_with_pod=False,
                            billing_note="Runpod pod detail contained a mount without a stable volume ID.",
                            inventory_complete=False,
                            inventory_note=f"{mount_kind} mount identity is malformed",
                        )
                    ]
        result: list[StorageResource] = []
        persistent = mounts.get("persistent")
        if persistent is not None and not isinstance(persistent, dict):
            return [
                StorageResource(
                    provider_id=f"runpod-storage-inventory:{pod_id}",
                    kind="unknown",
                    size_gb=None,
                    attached_resource_ids=(f"pod:{pod_id}",),
                    shared=False,
                    deleted_with_pod=False,
                    billing_note="Runpod pod detail contained malformed persistent storage metadata.",
                    inventory_complete=False,
                    inventory_note="persistent mount must be an object or null",
                )
            ]
        if isinstance(persistent, dict):
            size = persistent.get("size")
            result.append(
                StorageResource(
                    provider_id=f"runpod-persistent:{pod_id}",
                    kind="pod_volume",
                    size_gb=size if isinstance(size, int) else None,
                    attached_resource_ids=(f"pod:{pod_id}",),
                    shared=False,
                    deleted_with_pod=True,
                    billing_note=(
                        "Host-local persistent disk is destroyed with the pod; Runpod documents that a stopped pod "
                        "can still incur volume-disk charges."
                    ),
                )
            )

        has_external_mounts = bool(self._mounts(mounts, "network") or self._mounts(mounts, "global"))
        if has_external_mounts:
            dependencies, complete, note = self._volume_dependencies()
        else:
            dependencies, complete, note = {}, True, None
        for mount in self._mounts(mounts, "network"):
            volume_id = mount["volumeId"]
            size = self._network_volume_size(volume_id)
            attached = tuple(dependencies.get(("network", volume_id), ()))
            result.append(
                StorageResource(
                    provider_id=f"runpod-network-volume:{volume_id}",
                    kind="network_volume",
                    size_gb=size,
                    attached_resource_ids=attached,
                    shared=len(attached) > 1,
                    deleted_with_pod=False,
                    billing_note="Independently managed Runpod network volume; volume pricing and zero-cost status must be verified separately.",
                    inventory_complete=complete,
                    inventory_note=note,
                )
            )
        for mount in self._mounts(mounts, "global"):
            volume_id = mount["volumeId"]
            attached = tuple(dependencies.get(("global", volume_id), ()))
            result.append(
                StorageResource(
                    provider_id=f"runpod-global-volume:{volume_id}",
                    kind="global_volume",
                    size_gb=None,
                    attached_resource_ids=attached,
                    shared=len(attached) > 1,
                    deleted_with_pod=False,
                    billing_note="Runpod global volumes are usage-billed and are deleted separately after pod and endpoint detachment.",
                    inventory_complete=complete,
                    inventory_note=note,
                )
            )
        return result

    def delete_storage(self, storage_id: str) -> DeletionResult:
        if storage_id.startswith("runpod-persistent:"):
            pod_id = storage_id.removeprefix("runpod-persistent:")
            if not pod_id:
                raise ValueError("storage ID is missing the pod identifier")
            pod = self.inspect(pod_id)
            if pod is None:
                return DeletionResult(storage_id, True, True, "pod-local persistent disk is destroyed with the absent pod")
            raise ProviderError(
                ProviderErrorKind.CONFLICT,
                "pod-local persistent disk cannot be deleted separately while its pod exists",
            )

        if storage_id.startswith("runpod-network-volume:"):
            kind, volume_id = "network", storage_id.removeprefix("runpod-network-volume:")
            delete_path = f"/v2/network-volumes/{quote(volume_id, safe='')}"
            get_path = delete_path
        elif storage_id.startswith("runpod-global-volume:"):
            kind, volume_id = "global", storage_id.removeprefix("runpod-global-volume:")
            delete_path = f"/v2/global-volumes/{quote(volume_id, safe='')}"
            get_path = delete_path
        else:
            raise ProviderError(ProviderErrorKind.UNSUPPORTED, "unknown Runpod storage resource type")
        if not volume_id:
            raise ValueError("storage ID is missing the volume identifier")

        dependencies, complete, note = self._volume_dependencies()
        if not complete:
            raise ProviderError(
                ProviderErrorKind.UNSUPPORTED,
                f"refusing to delete {kind} volume because attachment discovery is incomplete: {note or 'unknown'}",
            )
        try:
            self.request_json("DELETE", delete_path, expected_statuses=(204,))
            accepted = True
        except ProviderError as exc:
            if exc.kind != ProviderErrorKind.NOT_FOUND:
                # In particular, a provider 409 means an endpoint or pod still has it mounted.
                raise
            accepted = False
        try:
            self.request_json("GET", get_path)
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return DeletionResult(storage_id, accepted, True, "follow-up volume lookup confirms absence")
            raise
        return DeletionResult(storage_id, accepted, False, "volume is still present after the delete request")

    def _volume_dependencies(self) -> tuple[dict[tuple[str, str], list[str]], bool, str | None]:
        dependencies: dict[tuple[str, str], list[str]] = {}
        try:
            pods = self._list_pages("/v2/pods", "pods", include_cluster_pods=True)
        except ProviderError as exc:
            return dependencies, False, f"pod inventory failed ({exc.kind.value})"
        for pod in pods:
            if not isinstance(pod, dict) or not isinstance(pod.get("id"), str):
                return dependencies, False, "pod inventory contained a malformed item"
            mounts = pod.get("mounts") if isinstance(pod.get("mounts"), dict) else {}
            for kind in ("network", "global"):
                for mount in self._mounts(mounts, kind):
                    dependencies.setdefault((kind, mount["volumeId"]), []).append(f"pod:{pod['id']}")

        try:
            endpoints = self._list_pages("/v2/serverless", "endpoints")
        except ProviderError as exc:
            return dependencies, False, f"serverless attachment inventory failed ({exc.kind.value})"
        for endpoint in endpoints:
            if not isinstance(endpoint, dict) or not isinstance(endpoint.get("id"), str):
                return dependencies, False, "serverless inventory contained a malformed item"
            mounts = endpoint.get("mounts") if isinstance(endpoint.get("mounts"), dict) else {}
            for kind in ("network", "global"):
                for mount in self._mounts(mounts, kind):
                    dependencies.setdefault((kind, mount["volumeId"]), []).append(
                        f"serverless:{endpoint['id']}"
                    )
        return dependencies, True, None

    def _network_volume_size(self, volume_id: str) -> int | None:
        try:
            payload = self.request_json(
                "GET", f"/v2/network-volumes/{quote(volume_id, safe='')}"
            )
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return None
            raise
        size = payload.get("size") if isinstance(payload, dict) else None
        return size if isinstance(size, int) else None

    def _list_pages(
        self,
        path: str,
        resource_key: str,
        *,
        include_cluster_pods: bool = False,
    ) -> list[Any]:
        result: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(1000):
            query: dict[str, Any] = {"limit": 1000}
            if cursor:
                query["cursor"] = cursor
            if include_cluster_pods:
                query["includeClusterPods"] = "true"
            payload = self.request_json("GET", path, query=query)
            if not isinstance(payload, dict) or not isinstance(payload.get(resource_key), list):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    f"Runpod {resource_key} response is malformed",
                )
            result.extend(payload[resource_key])
            pagination = payload.get("pagination")
            if not isinstance(pagination, dict):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    f"Runpod {resource_key} pagination metadata is missing",
                )
            has_next = pagination.get("hasNextPage")
            next_cursor = pagination.get("nextCursor")
            if has_next is False:
                return result
            if has_next is not True or not isinstance(next_cursor, str) or next_cursor in seen:
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    f"Runpod {resource_key} pagination cursor is invalid or repeated",
                )
            seen.add(next_cursor)
            cursor = next_cursor
        raise ProviderError(
            ProviderErrorKind.UNKNOWN,
            f"Runpod {resource_key} listing exceeded the pagination safety limit",
        )

    @staticmethod
    def _mounts(mounts: Any, kind: str) -> Iterable[dict[str, str]]:
        if not isinstance(mounts, dict):
            return ()
        values = mounts.get(kind)
        if not isinstance(values, list):
            return ()
        return tuple(
            mount
            for mount in values
            if isinstance(mount, dict) and isinstance(mount.get("volumeId"), str)
        )

    @staticmethod
    def _pod(payload: Any) -> ProviderPod:
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN,
                "Runpod returned a malformed Pod response; create outcome may be uncertain",
                outcome_uncertain=True,
            )
        raw_status = str(payload.get("status") or "unknown").upper()
        state = {
            "PROVISIONING": "starting",
            "STARTING": "starting",
            "RUNNING": "running",
            "EXITED": "stopped",
            "ERROR": "failed",
            "TERMINATED": "terminated",
        }.get(raw_status, "unknown")
        gpu = payload.get("gpu") if isinstance(payload.get("gpu"), dict) else {}
        mounts = payload.get("mounts") if isinstance(payload.get("mounts"), dict) else {}
        persistent = mounts.get("persistent") if isinstance(mounts.get("persistent"), dict) else {}
        ssh_details = payload.get("ssh") if isinstance(payload.get("ssh"), dict) else {}
        direct = ssh_details.get("direct") if isinstance(ssh_details.get("direct"), dict) else None
        ssh = None
        if direct is not None:
            host, port, username = direct.get("host"), direct.get("port"), direct.get("username")
            if isinstance(host, str) and isinstance(port, int) and isinstance(username, str):
                ssh = SSHConnection(
                    host=host,
                    port=port,
                    username=username,
                    ready=(raw_status == "RUNNING"),
                    host_key_alias=f"runpod-{payload['id']}",
                )
        try:
            hourly_rate = float(payload["cost"]) if payload.get("cost") is not None else None
        except (TypeError, ValueError):
            hourly_rate = None
        storage_ids: list[str] = []
        if persistent:
            storage_ids.append(f"runpod-persistent:{payload['id']}")
        storage_ids.extend(
            f"runpod-network-volume:{mount['volumeId']}" for mount in RunpodProvider._mounts(mounts, "network")
        )
        storage_ids.extend(
            f"runpod-global-volume:{mount['volumeId']}" for mount in RunpodProvider._mounts(mounts, "global")
        )
        cluster = payload.get("cluster") if isinstance(payload.get("cluster"), dict) else None
        return ProviderPod(
            provider_id=payload["id"],
            name=str(payload.get("name") or payload["id"]),
            state=state,
            raw_status=raw_status,
            gpu_model=gpu.get("id") if isinstance(gpu.get("id"), str) else None,
            gpu_count=gpu.get("count") if isinstance(gpu.get("count"), int) else None,
            volume_gb=persistent.get("size") if isinstance(persistent.get("size"), int) else None,
            hourly_rate=hourly_rate,
            currency="USD",
            created_at=payload.get("createdAt"),
            ssh=ssh,
            storage_ids=tuple(storage_ids),
            evidence={
                "cloud": payload.get("cloud"),
                "data_center_id": payload.get("dataCenterId"),
                "cluster_id": cluster.get("id") if cluster else None,
                "actions": payload.get("actions"),
            },
        )
