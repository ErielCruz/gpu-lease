"""Hyperstack GPU virtual-machine adapter for the Core/Infrahub REST API.

Hyperstack exposes full virtual machines rather than container pods. GPU Lease
uses an environment-scoped SSH key pair, an Ubuntu CUDA image, and the flavor's
included root disk. All lifecycle policy (the two-resource limit, shutdown
ordering, and storage evidence) remains in the GPU Lease control plane.
"""

from __future__ import annotations

import base64
import dataclasses
import ipaddress
import time
from typing import Any
from urllib.parse import quote

from gpu_lease.providers.base import (
    CapacityItem,
    DeletionResult,
    HYPERSTACK_FLAVORS,
    JsonApiClient,
    LaunchSpec,
    ProviderCapabilities,
    ProviderCheck,
    ProviderError,
    ProviderErrorKind,
    ProviderPod,
    SSHConnection,
    StorageResource,
    normalize_gpu_model,
    permitted_gpu_models,
)

DEFAULT_BASE_URL = "https://infrahub-api.nexgencloud.com/v1"
DEFAULT_REGION = "NORWAY-1"
DEFAULT_IMAGE = "Ubuntu Server 24.04 LTS R570 CUDA 12.8"
ROOT_DISK_GB = 100
HOSTKEY_MARKER = "GPU_LEASE_HOSTKEY="
HOSTKEY_BEGIN = "GPU_LEASE_HOSTKEY_BEGIN"
HOSTKEY_END = "GPU_LEASE_HOSTKEY_END"
_PAGE_SIZE = 100
_FLAVOR_TO_MODEL = {spec["flavor"]: name for name, spec in HYPERSTACK_FLAVORS.items()}


def _cloud_init() -> str:
    """Publish the VM host key over the serial console and prepare /workspace.

    Hyperstack has no Runpod-style TLS proxy. The public host key is printed to
    the serial console, which the manager later reads through the API-key
    authenticated console-logs endpoint. No secret is sent to the VM.
    """
    return "\n".join(
        (
            "#cloud-config",
            "output:",
            "  all: '| tee -a /var/log/cloud-init-output.log'",
            "runcmd:",
            "  - |",
            "    set -e",
            "    ssh-keygen -A",
            "    mkdir -p /workspace",
            "    if id -u ubuntu >/dev/null 2>&1; then chown ubuntu:ubuntu /workspace; fi",
            "    key=$(cat /etc/ssh/ssh_host_ed25519_key.pub)",
            "    { echo GPU_LEASE_HOSTKEY_BEGIN; echo \"GPU_LEASE_HOSTKEY=$key\"; echo GPU_LEASE_HOSTKEY_END; } > /dev/ttyS0 || true",
            "    printf 'GPU_LEASE_HOSTKEY=%s\\n' \"$key\" >> /var/log/cloud-init-output.log",
            "",
        )
    )


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class HyperstackProvider(JsonApiClient):
    kind = "hyperstack"
    DEFAULT_BASE_URL = DEFAULT_BASE_URL

    def __init__(
        self,
        *,
        api_key: str,
        environment: str | None = None,
        region: str | None = None,
        fallback_environment: str | None = None,
        fallback_region: str | None = None,
        ssh_key_name: str | None = None,
        ssh_cidr: str | None = None,
        image: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        transport=None,
        timeout: float = 45.0,
    ) -> None:
        super().__init__(
            api_key=api_key, base_url=base_url, transport=transport, timeout=timeout
        )
        self.environment = (environment or "").strip() or None
        self.region = (region or DEFAULT_REGION).strip().upper()
        self.fallback_environment = (fallback_environment or "").strip() or None
        self.fallback_region = (fallback_region or "CANADA-1").strip().upper()
        self.ssh_key_name = (ssh_key_name or "").strip() or None
        self.ssh_cidr: str | None = None
        if (ssh_cidr or "").strip():
            try:
                ssh_network = ipaddress.ip_network(ssh_cidr.strip(), strict=False)
            except ValueError as exc:
                raise ValueError("Hyperstack SSH CIDR must be valid IPv4 CIDR") from exc
            if ssh_network.version != 4:
                raise ValueError("Hyperstack SSH CIDR must be IPv4")
            self.ssh_cidr = str(ssh_network)
        self.image = (image or DEFAULT_IMAGE).strip()
        self._environment_cache: list[dict[str, Any]] | None = None
        self._flavors_cache: dict[str, list[dict[str, Any]]] = {}
        self._stock_cache: dict[str, dict[str, int]] = {}

    def _auth_headers(self) -> dict[str, str]:
        # Hyperstack uses the raw key in an ``api_key`` header, not a Bearer token.
        return {"api_key": self._api_key}

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.kind,
            create_idempotency=(
                "No create idempotency key is documented; use the persisted unique name marker "
                "to reconcile uncertain creates and never blindly repeat a create."
            ),
            provider_runtime_deadline=False,
            update_runtime_deadline=False,
            independently_billed_storage=False,
            notes=(
                "Hyperstack bills running and shutoff VMs; deletion is the only zero-cost stop.",
                "The flavor's root disk is local, included in the GPU rate, and deleted with the VM.",
                "A public IP is required for SSH and is billed separately by Hyperstack.",
                "SSH runs as the image's default user (ubuntu for Ubuntu images), not root.",
                "VM create has no container-environment injection; provisioning runs over SSH.",
                "Native jobs that require runuser need a root SSH account and are not supported here.",
                "The permitted GPU flavor is discovered in any account environment whose region offers it and has stock; the configured environment/region are hints only.",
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

        image_ok: bool | None = None
        ssh_key_ok = False
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for display in permitted_gpu_models(self.kind):
            try:
                for env in self._candidate_environments(display):
                    name = str(env.get("name") or "")
                    if name and name not in seen:
                        seen.add(name)
                        candidates.append((name, str(env.get("region") or "").upper()))
            except ProviderError as exc:
                notes.append(f"environment: {exc}")
        if not candidates and self.environment:
            try:
                environment = self._environment(
                    self.environment, self.region, required=False
                )
            except ProviderError as exc:
                notes.append(f"environment: {exc}")
                environment = None
            if environment is not None:
                candidates.append(
                    (
                        str(environment.get("name") or self.environment),
                        str(environment.get("region") or self.region).upper(),
                    )
                )
        if not candidates:
            notes.append("environment: no Hyperstack environment offers a permitted GPU")
        else:
            key_problem: ProviderError | None = None
            image_problem: ProviderError | None = None
            for env_name, env_region in candidates:
                try:
                    self._ensure_ssh_key(env_name)
                    ssh_key_ok = True
                except ProviderError as exc:
                    key_problem = key_problem or exc
                try:
                    self._ensure_image(env_region)
                    image_ok = True
                except ProviderError as exc:
                    image_problem = image_problem or exc
                if ssh_key_ok and image_ok:
                    break
            if not ssh_key_ok and key_problem is not None:
                notes.append(f"SSH key: {key_problem}")
            if image_ok is not True and image_problem is not None:
                notes.append(f"image: {image_problem}")
        if not self.ssh_cidr:
            notes.append("SSH CIDR: GPU_LEASE_HYPERSTACK_SSH_CIDR is not configured")
        if image and self.image and image != self.image:
            notes.append("workload image differs from the provider image; provider image is used for launch")
        return ProviderCheck(
            self.kind, api_ok, ssh_key_ok, offers, image_ok=image_ok, notes=tuple(notes)
        )

    # ------------------------------------------------------------------ helpers

    def _environments(self) -> list[dict[str, Any]]:
        if self._environment_cache is not None:
            return self._environment_cache
        result: list[dict[str, Any]] = []
        for page in range(1, 1001):
            payload = self.request_json(
                "GET", "/core/environments", query={"page": page, "pageSize": _PAGE_SIZE}
            )
            items = payload.get("environments") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    "Hyperstack environments response is malformed",
                )
            result.extend(item for item in items if isinstance(item, dict))
            if len(items) < _PAGE_SIZE:
                break
        self._environment_cache = result
        return result

    def _environment(
        self,
        name: str | None,
        region: str | None,
        *,
        required: bool = True,
    ) -> dict[str, Any] | None:
        if not name:
            if required:
                raise ProviderError(
                    ProviderErrorKind.INVALID_REQUEST,
                    "configure the Hyperstack environment name before launching",
                )
            return None
        for item in self._environments():
            if item.get("name") == name:
                current_region = str(item.get("region") or region or "").upper()
                if region and current_region != region.upper():
                    raise ProviderError(
                        ProviderErrorKind.INVALID_REQUEST,
                        "the configured Hyperstack environment is not in the configured region",
                    )
                return item
        if required:
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                "the configured Hyperstack environment does not exist; create it in the console first",
            )
        return None

    def _candidate_environments(self, display: str) -> list[dict[str, Any]]:
        """Return account environments whose region offers this GPU, best first.

        Hyperstack places GPU models in specific regions and stock moves around, so the
        configured environment/region and fallback are hints only: any environment in the
        account whose region offers the flavor is eligible. In-stock regions come first,
        then the configured/fallback environments and the flavor's preferred region.
        """
        spec = HYPERSTACK_FLAVORS[display]
        flavor_name = spec["flavor"]
        preferred_region = str(spec.get("region") or "").upper()
        candidates: list[tuple[int, int, int, int, dict[str, Any]]] = []
        seen: set[str] = set()
        for env in self._environments():
            name = str(env.get("name") or "")
            if not name or name in seen:
                continue
            region = str(env.get("region") or "").upper()
            if not region:
                continue
            try:
                flavors = self._flavors(region)
            except ProviderError:
                continue
            if not any(flavor.get("name") == flavor_name for flavor in flavors):
                continue
            seen.add(name)
            try:
                count = _as_int(self._stock(region).get(spec["pricebook"]))
            except ProviderError:
                count = None
            in_stock = 0 if (count is None or count > 0) else 1
            is_configured = 0 if name == self.environment else 1
            is_fallback = 0 if name == self.fallback_environment else 1
            is_preferred = 0 if region == preferred_region else 1
            candidates.append((in_stock, is_configured, is_fallback, is_preferred, env))
        candidates.sort(key=lambda entry: entry[:4])
        return [entry[4] for entry in candidates]

    def _environment_for_model(
        self, display: str, *, required: bool = True
    ) -> dict[str, Any] | None:
        candidates = self._candidate_environments(display)
        if candidates:
            return candidates[0]
        if required:
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                f"no Hyperstack environment in the account offers the {display} flavor "
                f"{HYPERSTACK_FLAVORS[display]['flavor']}",
            )
        return None

    def _pricebook(self) -> dict[str, float]:
        payload = self.request_json("GET", "/pricebook")
        if not isinstance(payload, list):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN, "Hyperstack pricebook response is malformed"
            )
        result: dict[str, float] = {}
        for item in payload:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            rate = _float(item.get("value"))
            if rate is not None:
                result[item["name"]] = rate
        return result

    def _flavors(self, region: str) -> list[dict[str, Any]]:
        cache_key = region.upper()
        cached = self._flavors_cache.get(cache_key)
        if cached is not None:
            return cached
        payload = self.request_json(
            "GET", "/core/flavors", query={"region": region} if region else None
        )
        groups = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(groups, list):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN, "Hyperstack flavors response is malformed"
            )
        result: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("flavors"), list):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN, "Hyperstack returned a malformed flavor group"
                )
            for flavor in group["flavors"]:
                if isinstance(flavor, dict):
                    result.append(flavor)
        self._flavors_cache[cache_key] = result
        return result

    def _flavor_disk(self, region: str, flavor_name: str) -> int | None:
        """Return the flavor's included root-disk size when the API reports it."""
        for flavor in self._flavors(region):
            if flavor.get("name") == flavor_name:
                return _as_int(flavor.get("disk"))
        return None

    @staticmethod
    def _display_model(flavor: dict[str, Any]) -> str | None:
        name = flavor.get("name")
        if isinstance(name, str) and name in _FLAVOR_TO_MODEL:
            return _FLAVOR_TO_MODEL[name]
        gpu = flavor.get("gpu")
        if isinstance(gpu, str):
            for display, spec in HYPERSTACK_FLAVORS.items():
                if normalize_gpu_model(gpu) == normalize_gpu_model(spec["gpu"]):
                    return display
        return None

    def _ensure_image(self, region: str) -> None:
        if not self.image:
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                "configure the Hyperstack Ubuntu CUDA image before launching",
            )
        payload = self.request_json(
            "GET",
            "/core/images",
            query={
                "region": region,
                "include_public": "true",
                "search": self.image,
                "per_page": 100,
            },
        )
        groups = payload.get("images") if isinstance(payload, dict) else None
        if not isinstance(groups, list):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN, "Hyperstack images response is malformed"
            )
        for group in groups:
            for image in (group.get("images") if isinstance(group, dict) else None) or ():
                if isinstance(image, dict) and image.get("name") == self.image:
                    return
        raise ProviderError(
            ProviderErrorKind.INVALID_REQUEST,
            "the configured Hyperstack image is not available in the environment's region",
        )

    def _ensure_ssh_key(self, environment_name: str) -> str:
        if not self.ssh_key_name:
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                "configure the Hyperstack SSH key pair name before launching",
            )
        for page in range(1, 1001):
            payload = self.request_json(
                "GET",
                "/core/keypairs",
                query={
                    "search": self.ssh_key_name,
                    "page": page,
                    "pageSize": _PAGE_SIZE,
                },
            )
            pairs = payload.get("keypairs") if isinstance(payload, dict) else None
            if not isinstance(pairs, list):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN, "Hyperstack keypairs response is malformed"
                )
            for pair in pairs:
                if not isinstance(pair, dict) or pair.get("name") != self.ssh_key_name:
                    continue
                env = pair.get("environment") if isinstance(pair.get("environment"), dict) else {}
                if env.get("name") == environment_name:
                    return str(pair["name"])
            if len(pairs) < _PAGE_SIZE:
                break
        raise ProviderError(
            ProviderErrorKind.INVALID_REQUEST,
            "the configured Hyperstack SSH key pair is not present in the environment",
        )

    def _stock(self, region: str) -> dict[str, int]:
        cache_key = region.upper()
        cached = self._stock_cache.get(cache_key)
        if cached is not None:
            return cached
        payload = self.request_json("GET", "/core/stocks")
        stocks = payload.get("stocks") if isinstance(payload, dict) else None
        if not isinstance(stocks, list):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN, "Hyperstack stock response is malformed"
            )
        for entry in stocks:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("region") or "").upper() != region.upper():
                continue
            result: dict[str, int] = {}
            for model in entry.get("models") or ():
                if not isinstance(model, dict) or not isinstance(model.get("model"), str):
                    continue
                configurations = model.get("configurations") or {}
                count = _as_int(configurations.get("1x"))
                if count is not None:
                    result[model["model"]] = count
            self._stock_cache[cache_key] = result
            return result
        return {}

    def _capacity(
        self, region: str, *, prices: dict[str, float] | None = None
    ) -> tuple[list[CapacityItem], dict[str, float]]:
        prices = prices or self._pricebook()
        public_ip = prices.get("PublicIP", 0.0)
        stock = self._stock(region)
        items: list[CapacityItem] = []
        permitted = permitted_gpu_models(self.kind)
        for flavor in self._flavors(region):
            display = self._display_model(flavor)
            if display is None or display not in permitted:
                continue
            count = _as_int(flavor.get("gpu_count"))
            if count != 1:
                continue
            spec = HYPERSTACK_FLAVORS[display]
            rate = prices.get(spec["pricebook"])
            hourly = None if rate is None else rate + public_ip
            available_count = stock.get(spec["pricebook"])
            if available_count is None:
                flag = flavor.get("stock_available")
                available = flag if isinstance(flag, bool) else None
                availability = "available" if available else "unavailable" if available is False else None
            else:
                available = available_count > 0
                availability = f"{available_count} available"
            items.append(
                CapacityItem(
                    gpu_model=display,
                    available=available,
                    availability=availability,
                    hourly_rate=hourly,
                    currency="USD",
                    provider_model_id=str(flavor.get("name") or ""),
                )
            )
        return items, prices

    # ------------------------------------------------------------------ contract

    def capacity(self) -> list[CapacityItem]:
        self._stock_cache.clear()
        items: list[CapacityItem] = []
        prices: dict[str, float] | None = None
        for display in permitted_gpu_models(self.kind):
            spec = HYPERSTACK_FLAVORS[display]
            try:
                candidates = self._candidate_environments(display)
            except ProviderError:
                continue
            fallback_item: CapacityItem | None = None
            for environment in candidates:
                region = str(environment.get("region") or spec.get("region") or "").upper()
                try:
                    region_items, prices = self._capacity(region, prices=prices)
                except ProviderError:
                    continue
                item = next(
                    (i for i in region_items if i.provider_model_id == spec["flavor"]),
                    None,
                )
                if item is None:
                    continue
                if item.available is True:
                    fallback_item = item
                    break
                if fallback_item is None:
                    fallback_item = item
            if fallback_item is not None:
                items.append(fallback_item)
        return items

    def create(self, spec: LaunchSpec, *, idempotency_key: str | None = None) -> ProviderPod:
        spec.validate()
        matched = next(
            (
                (name, HYPERSTACK_FLAVORS[name])
                for name in permitted_gpu_models(self.kind)
                if name.upper() == spec.gpu_model.strip().upper()
            ),
            None,
        )
        if matched is None:
            raise ValueError("GPU model is not in the Hyperstack permitted list")
        display, flavor_spec = matched
        if not self.ssh_cidr:
            raise ProviderError(
                ProviderErrorKind.INVALID_REQUEST,
                "configure GPU_LEASE_HYPERSTACK_SSH_CIDR before launching",
            )
        candidates = self._candidate_environments(display)
        if not candidates:
            raise ProviderError(
                ProviderErrorKind.CAPACITY,
                f"no Hyperstack environment in the account offers the {display} flavor "
                f"{flavor_spec['flavor']}",
            )
        self._stock_cache.clear()
        selected: tuple[str, str, str, CapacityItem] | None = None
        first_problem: ProviderError | None = None
        for environment in candidates:
            env_name = str(environment.get("name") or self.environment)
            region = str(environment.get("region") or flavor_spec["region"]).upper()
            try:
                key_name = self._ensure_ssh_key(env_name)
                self._ensure_image(region)
                items, prices = self._capacity(region)
            except ProviderError as exc:
                first_problem = first_problem or exc
                continue
            capacity = next(
                (item for item in items if item.provider_model_id == flavor_spec["flavor"]),
                None,
            )
            if capacity is None:
                first_problem = first_problem or ProviderError(
                    ProviderErrorKind.CAPACITY,
                    "Hyperstack does not report the requested GPU flavor in this region",
                )
                continue
            if capacity.available is False:
                first_problem = first_problem or ProviderError(
                    ProviderErrorKind.CAPACITY,
                    "Hyperstack reports no current stock for the requested GPU",
                    retryable=True,
                )
                continue
            if capacity.available is None:
                first_problem = first_problem or ProviderError(
                    ProviderErrorKind.UNKNOWN,
                    "Hyperstack GPU stock is unknown; refusing launch",
                )
                continue
            disk = self._flavor_disk(region, flavor_spec["flavor"])
            if disk is not None and disk > 0 and spec.volume_gb != disk:
                raise ProviderError(
                    ProviderErrorKind.INVALID_REQUEST,
                    f"the Hyperstack flavor {flavor_spec['flavor']} includes a {disk} GB "
                    f"root disk; the requested volume of {spec.volume_gb} GB does not "
                    f"match it and would never validate after launch",
                )
            selected = (env_name, region, key_name, capacity)
            break
        if selected is None:
            raise first_problem or ProviderError(
                ProviderErrorKind.CAPACITY,
                "Hyperstack reports no current stock for the requested GPU",
                retryable=True,
            )
        env_name, region, key_name, capacity = selected
        request: dict[str, Any] = {
            "name": spec.marked_name(50),
            "environment_name": env_name,
            "image_name": self.image,
            "flavor_name": flavor_spec["flavor"],
            "key_name": key_name,
            "count": 1,
            "assign_floating_ip": True,
            # Keep SSH on the standard port instead of a randomized public port.
            "enable_port_randomization": False,
            "security_rules": [
                {
                    "direction": "ingress",
                    "ethertype": "IPv4",
                    "protocol": "tcp",
                    "port_range_min": 22,
                    "port_range_max": 22,
                    "remote_ip_prefix": self.ssh_cidr,
                },
                {
                    "direction": "egress",
                    "ethertype": "IPv4",
                    "protocol": "any",
                    "remote_ip_prefix": "0.0.0.0/0",
                },
            ],
            "user_data": base64.b64encode(_cloud_init().encode("utf-8")).decode("ascii"),
            "labels": ["gpu-lease"],
        }
        try:
            payload = self.request_json(
                "POST", "/core/virtual-machines", payload=request, expected_statuses=(200,)
            )
        except ProviderError as exc:
            lowered = str(exc).casefold()
            if exc.kind == ProviderErrorKind.INVALID_REQUEST and any(
                word in lowered for word in ("stock", "capacity", "not available")
            ):
                raise ProviderError(
                    ProviderErrorKind.CAPACITY,
                    f"Hyperstack refused the launch because the requested GPU is unavailable: {exc}",
                    status_code=exc.status_code,
                    provider_code=exc.provider_code,
                    retryable=True,
                ) from exc
            if exc.kind == ProviderErrorKind.INVALID_REQUEST and any(
                word in lowered for word in ("credit", "balance", "payment")
            ):
                raise ProviderError(
                    ProviderErrorKind.BILLING,
                    "Hyperstack refused the launch because the account has insufficient credit",
                    status_code=exc.status_code,
                    provider_code=exc.provider_code,
                ) from exc
            raise
        instances = payload.get("instances") if isinstance(payload, dict) else None
        if not isinstance(instances, list) or not instances:
            raise ProviderError(
                ProviderErrorKind.UNKNOWN,
                "Hyperstack accepted the launch without returning a VM; the outcome is uncertain",
                outcome_uncertain=True,
            )
        rate = capacity.hourly_rate
        return self._pod(instances[0], hourly_rate=rate)

    def list_pods(self) -> list[ProviderPod]:
        prices = self._pricebook()
        public_ip = prices.get("PublicIP", 0.0)
        result: list[ProviderPod] = []
        for page in range(1, 1001):
            payload = self.request_json(
                "GET",
                "/core/virtual-machines",
                query={"page": page, "pageSize": _PAGE_SIZE},
            )
            items = payload.get("instances") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ProviderError(
                    ProviderErrorKind.UNKNOWN, "Hyperstack VM list response is malformed"
                )
            for item in items:
                pod = self._pod(item)
                result.append(self._with_rate(pod, prices, public_ip))
            if len(items) < _PAGE_SIZE:
                break
        return result

    def inspect(self, pod_id: str) -> ProviderPod | None:
        try:
            payload = self.request_json(
                "GET", f"/core/virtual-machines/{quote(str(pod_id), safe='')}"
            )
        except ProviderError as exc:
            if exc.kind == ProviderErrorKind.NOT_FOUND:
                return None
            raise
        instance = payload.get("instance") if isinstance(payload, dict) else None
        if not isinstance(instance, dict):
            raise ProviderError(
                ProviderErrorKind.UNKNOWN, "Hyperstack VM detail response is malformed"
            )
        return self._pod(instance)

    def connection(self, pod_id: str) -> SSHConnection | None:
        pod = self.inspect(pod_id)
        return None if pod is None else pod.ssh

    def ssh_host_public_key(self, pod_id: str, *, timeout_seconds: float = 150.0) -> str:
        """Read the VM host key from the API-authenticated serial console.

        The cloud-init script prints the public key with a stable marker. The
        console-logs endpoint requires the API key and runs over TLS, so the key
        is not taken from the untrusted SSH handshake.
        """
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        request_id: int | None = None
        detail = "console logs are not available yet"
        while True:
            try:
                if request_id is None:
                    payload = self.request_json(
                        "POST",
                        f"/core/virtual-machines/{quote(str(pod_id), safe='')}/logs",
                        payload={"length": 1000},
                        expected_statuses=(200, 202),
                    )
                    request_id = _as_int(payload.get("request_id")) if isinstance(payload, dict) else None
                    if request_id is None:
                        detail = "Hyperstack did not return a console-log request ID"
                else:
                    payload = self.request_json(
                        "GET",
                        f"/core/virtual-machines/{quote(str(pod_id), safe='')}/logs",
                        query={"request_id": request_id},
                    )
                    logs = payload.get("logs") if isinstance(payload, dict) else None
                    if isinstance(logs, str) and HOSTKEY_BEGIN in logs:
                        tail = logs.rsplit(HOSTKEY_BEGIN, 1)[1]
                        block = tail.split(HOSTKEY_END, 1)[0]
                        # Join wrapped serial-console lines before validating.
                        key = "".join(
                            part.strip() for part in block.splitlines()
                        ).replace(HOSTKEY_MARKER, "", 1).strip()
                        if key.startswith("ssh-ed25519 "):
                            return key
                        detail = "the console contained an unexpected host-key format"
                    elif isinstance(logs, str) and "BEGIN SSH HOST KEY KEYS" in logs:
                        # Hyperstack's standard cloud-init console block includes
                        # the host keys even when writing to /dev/ttyS0 is denied.
                        block = logs.rsplit("BEGIN SSH HOST KEY KEYS", 1)[1]
                        block = block.split("END SSH HOST KEY KEYS", 1)[0]
                        key = next(
                            (
                                line.strip()
                                for line in block.splitlines()
                                if line.strip().startswith("ssh-ed25519 ")
                            ),
                            "",
                        )
                        if key:
                            return key
                        detail = "the console host-key block has no ed25519 key"
                    elif isinstance(logs, str) and logs.strip():
                        detail = (
                            "the console logs contain no host-key block; an "
                            "operator-created VM without cloud-init, or whose early "
                            "console output has scrolled out, cannot be pinned"
                        )
                    else:
                        detail = "the host key has not reached the console yet"
            except ProviderError as exc:
                if exc.kind not in {
                    ProviderErrorKind.TRANSIENT,
                    ProviderErrorKind.NOT_FOUND,
                    ProviderErrorKind.CONFLICT,
                }:
                    raise
                detail = f"console-log request failed ({exc.kind.value})"
                request_id = None
            if time.monotonic() >= deadline:
                break
            time.sleep(3)
        raise ProviderError(
            ProviderErrorKind.TRANSIENT,
            f"the VM host key is not available yet from the serial console ({detail})",
            retryable=True,
        )

    def terminate(self, pod_id: str) -> DeletionResult:
        path = f"/core/virtual-machines/{quote(str(pod_id), safe='')}"
        accepted = False
        deadline = time.monotonic() + 120.0
        while True:
            try:
                self.request_json("DELETE", path, expected_statuses=(200,))
                accepted = True
                break
            except ProviderError as exc:
                if exc.kind == ProviderErrorKind.NOT_FOUND:
                    break
                if exc.kind == ProviderErrorKind.INVALID_REQUEST and "being created" in str(exc).casefold():
                    if time.monotonic() < deadline:
                        time.sleep(5)
                        continue
                raise
        # Deletion can be accepted only after a slow create finishes; give the
        # actual delete request its own confirmation window.
        deadline = time.monotonic() + 120.0
        while True:
            current = self.inspect(pod_id)
            if current is None:
                return DeletionResult(
                    str(pod_id), accepted, True, "GET VM returned not found after deletion"
                )
            if current.raw_status in {"DELETED", "DELETING"}:
                if current.raw_status == "DELETED":
                    return DeletionResult(
                        str(pod_id), accepted, True, "GET VM reports DELETED"
                    )
            if time.monotonic() >= deadline:
                return DeletionResult(
                    str(pod_id),
                    accepted,
                    False,
                    f"VM still exists with status {current.raw_status}",
                )
            time.sleep(4)

    def list_storage(self, pod_id: str) -> list[StorageResource]:
        pod = self.inspect(pod_id)
        if pod is None:
            return []
        return [
            StorageResource(
                provider_id=f"hyperstack-root-disk:{pod.provider_id}",
                kind="local_root_disk",
                size_gb=pod.volume_gb,
                attached_resource_ids=(f"vm:{pod.provider_id}",),
                shared=False,
                deleted_with_pod=True,
                billing_note=(
                    "Hyperstack's flavor root disk is local, included in the GPU rate, "
                    "and deleted with the VM."
                ),
            )
        ]

    def delete_storage(self, storage_id: str) -> DeletionResult:
        if not storage_id.startswith("hyperstack-root-disk:"):
            raise ProviderError(
                ProviderErrorKind.UNSUPPORTED, "unknown Hyperstack storage resource type"
            )
        pod_id = storage_id.removeprefix("hyperstack-root-disk:")
        if not pod_id:
            raise ValueError("storage ID is missing the VM identifier")
        if self.inspect(pod_id) is not None:
            raise ProviderError(
                ProviderErrorKind.CONFLICT,
                "the local root disk cannot be deleted separately while its VM exists",
            )
        return DeletionResult(
            storage_id,
            True,
            True,
            "the local root disk is deleted with the absent VM",
        )

    # ------------------------------------------------------------------- mapping

    def _with_rate(
        self, pod: ProviderPod, prices: dict[str, float], public_ip: float
    ) -> ProviderPod:
        model = next(
            (
                display
                for display, spec in HYPERSTACK_FLAVORS.items()
                if normalize_gpu_model(pod.gpu_model or "")
                == normalize_gpu_model(spec["gpu"])
            ),
            None,
        )
        if model is None:
            return pod
        rate = prices.get(HYPERSTACK_FLAVORS[model]["pricebook"])
        if rate is None:
            return pod
        return dataclasses.replace(pod, hourly_rate=rate + public_ip)

    @staticmethod
    def _pod(payload: Any, *, hourly_rate: float | None = None) -> ProviderPod:
        if not isinstance(payload, dict) or payload.get("id") is None:
            raise ProviderError(
                ProviderErrorKind.UNKNOWN,
                "Hyperstack returned a malformed VM response; create outcome may be uncertain",
                outcome_uncertain=True,
            )
        raw_status = str(payload.get("status") or "UNKNOWN").upper()
        state = {
            "ACTIVE": "running",
            "CREATING": "starting",
            "BUILD": "starting",
            "BUILDING": "starting",
            "STARTING": "starting",
            "REBOOTING": "starting",
            "RESTORING": "starting",
            "SHUTOFF": "stopped",
            "HIBERNATED": "stopped",
            "HIBERNATING": "stopped",
            "DELETING": "terminated",
            "DELETED": "terminated",
            "ERROR": "failed",
        }.get(raw_status, "unknown")
        flavor = payload.get("flavor") if isinstance(payload.get("flavor"), dict) else {}
        floating_ip = payload.get("floating_ip")
        public_host = floating_ip.strip() if isinstance(floating_ip, str) else ""
        image = payload.get("image") if isinstance(payload.get("image"), dict) else {}
        os_name = str(payload.get("os") or image.get("name") or "")
        username = (
            "almalinux"
            if "almalinux" in os_name.casefold()
            else "debian"
            if "debian" in os_name.casefold()
            else "ubuntu"
        )
        ssh = None
        if public_host:
            ssh = SSHConnection(
                host=public_host,
                port=22,
                username=username,
                ready=(raw_status == "ACTIVE"),
                host_key_alias=f"hyperstack-{payload['id']}",
            )
        environment = payload.get("environment") if isinstance(payload.get("environment"), dict) else {}
        disk = _as_int(flavor.get("disk"))
        gpu = flavor.get("gpu")
        gpu_model = gpu.strip() if isinstance(gpu, str) and gpu.strip() else None
        return ProviderPod(
            provider_id=str(payload["id"]),
            name=str(payload.get("name") or payload["id"]),
            state=state,
            raw_status=raw_status,
            gpu_model=gpu_model,
            gpu_count=_as_int(flavor.get("gpu_count")),
            volume_gb=disk,
            hourly_rate=hourly_rate,
            currency="USD",
            created_at=payload.get("created_at"),
            endpoint_url=None,
            ssh=ssh,
            storage_ids=(
                (f"hyperstack-root-disk:{payload['id']}",) if disk and disk > 0 else ()
            ),
            evidence={
                "environment": environment.get("name"),
                "region": environment.get("region"),
                "floating_ip_status": payload.get("floating_ip_status"),
                "keypair": (
                    payload.get("keypair", {}).get("name")
                    if isinstance(payload.get("keypair"), dict)
                    else None
                ),
            },
        )
