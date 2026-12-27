from __future__ import annotations

import json
import unittest
from typing import Any

from gpu_lease.providers.base import (
    HttpResponse,
    LaunchSpec,
    ProviderError,
    ProviderErrorKind,
)
from gpu_lease.providers.hyperstack import HyperstackProvider


def spec(*, volume_gb: int = 100) -> LaunchSpec:
    return LaunchSpec(
        intent_id="12345678-abcd-4ef0-89ab-cdef01234567",
        name="gpu-lease-fake-desktop",
        image="test-image",
        purpose="test session",
        gpu_model="RTX A4000",
        gpu_count=1,
        volume_gb=volume_gb,
    )


class FakeTransport:
    """Canned Hyperstack responses keyed by (method, path)."""

    def __init__(self, *, flavor_disk: int | None = 100) -> None:
        self.flavor_disk = flavor_disk
        self.calls: list[tuple[str, str]] = []
        flavor: dict[str, Any] = {
            "name": "n3-RTX-A4000x1",
            "gpu": "RTX-A4000",
            "gpu_count": 1,
        }
        if flavor_disk is not None:
            flavor["disk"] = flavor_disk
        self.responses = {
            ("GET", "/core/environments"): {
                "environments": [{"name": "env-norway", "region": "NORWAY-1"}]
            },
            ("GET", "/core/keypairs"): {
                "keypairs": [
                    {"name": "gpu-lease", "environment": {"name": "env-norway"}}
                ]
            },
            ("GET", "/core/images"): {"images": [{"images": [{"name": "test-image"}]}]},
            ("GET", "/pricebook"): [
                {"name": "RTX-A4000", "value": 0.5},
                {"name": "PublicIP", "value": 0.1},
            ],
            ("GET", "/core/stocks"): {
                "stocks": [
                    {
                        "region": "NORWAY-1",
                        "models": [
                            {"model": "RTX-A4000", "configurations": {"1x": 3}}
                        ],
                    }
                ]
            },
            ("GET", "/core/flavors"): {"data": [{"flavors": [flavor]}]},
            ("POST", "/core/virtual-machines"): {
                "instances": [
                    {
                        "id": 42,
                        "name": "gpu-lease-fake-desktop-gpu-lease-12345678abcd",
                        "status": "BUILD",
                        "flavor": {
                            "name": "n3-RTX-A4000x1",
                            "gpu": "RTX-A4000",
                            "gpu_count": 1,
                            "disk": 100,
                        },
                        "floating_ip": "203.0.113.10",
                    }
                ]
            },
        }

    def request(self, method, url, *, headers, body, timeout):
        from urllib.parse import urlsplit

        path = urlsplit(url).path
        # The client's base URL already carries the /v1 prefix.
        key = (method.upper(), path.removeprefix("/v1"))
        self.calls.append(key)
        payload = self.responses.get(key)
        if payload is None:
            return HttpResponse(404, {}, b"{}")
        return HttpResponse(200, {}, json.dumps(payload).encode("utf-8"))


def make_provider(transport: FakeTransport, *, ssh_cidr: str | None = "203.0.113.10/32"):
    return HyperstackProvider(
        api_key="test-key",
        environment="env-norway",
        region="NORWAY-1",
        ssh_key_name="gpu-lease",
        ssh_cidr=ssh_cidr,
        image="test-image",
        transport=transport,
    )


class HyperstackCreateTests(unittest.TestCase):
    def test_volume_mismatch_is_rejected_before_any_create(self) -> None:
        transport = FakeTransport(flavor_disk=100)
        provider = make_provider(transport)
        with self.assertRaises(ProviderError) as caught:
            provider.create(spec(volume_gb=200))
        self.assertEqual(caught.exception.kind, ProviderErrorKind.INVALID_REQUEST)
        self.assertIn("100 GB", str(caught.exception))
        self.assertNotIn(("POST", "/core/virtual-machines"), transport.calls)

    def test_matching_volume_creates(self) -> None:
        transport = FakeTransport(flavor_disk=100)
        provider = make_provider(transport)
        pod = provider.create(spec(volume_gb=100))
        self.assertEqual(pod.provider_id, "42")
        self.assertIn(("POST", "/core/virtual-machines"), transport.calls)

    def test_unknown_flavor_disk_does_not_block(self) -> None:
        transport = FakeTransport(flavor_disk=None)
        provider = make_provider(transport)
        pod = provider.create(spec(volume_gb=200))
        self.assertEqual(pod.provider_id, "42")

    def test_missing_ssh_cidr_is_rejected_before_any_api_call(self) -> None:
        transport = FakeTransport()
        provider = make_provider(transport, ssh_cidr=None)
        with self.assertRaises(ProviderError) as caught:
            provider.create(spec())
        self.assertEqual(caught.exception.kind, ProviderErrorKind.INVALID_REQUEST)
        self.assertIn("GPU_LEASE_HYPERSTACK_SSH_CIDR", str(caught.exception))
        self.assertEqual(transport.calls, [])


class CrossRegionTransport(FakeTransport):
    """Account configured for CANADA-1 while the A4000 flavor lives in NORWAY-1."""

    def __init__(self) -> None:
        super().__init__()
        a6000 = {
            "name": "n3-RTX-A6000x1",
            "gpu": "RTX-A6000",
            "gpu_count": 1,
            "disk": 100,
        }
        a4000 = self.responses[("GET", "/core/flavors")]["data"][0]["flavors"][0]
        self.responses[("GET", "/core/environments")] = {
            "environments": [
                {"name": "env-canada", "region": "CANADA-1"},
                {"name": "env-norway", "region": "NORWAY-1"},
            ]
        }
        self.responses[("GET", "/core/keypairs")] = {
            "keypairs": [
                {"name": "gpu-lease", "environment": {"name": "env-canada"}},
                {"name": "gpu-lease", "environment": {"name": "env-norway"}},
            ]
        }
        self.responses[("GET", "/core/stocks")] = {
            "stocks": [
                {"region": "CANADA-1", "models": []},
                {
                    "region": "NORWAY-1",
                    "models": [{"model": "RTX-A4000", "configurations": {"1x": 2}}],
                },
            ]
        }
        self.responses[("GET", "/core/flavors")] = {"data": [{"flavors": [a4000]}]}

        def request(method, url, *, headers, body, timeout):
            from urllib.parse import urlsplit

            parts = urlsplit(url)
            path = parts.path.removeprefix("/v1")
            self.calls.append((method.upper(), path))
            if (method.upper(), path) == ("GET", "/core/flavors"):
                return HttpResponse(
                    200,
                    {},
                    json.dumps({"data": [{"flavors": [a4000, a6000]}]}).encode(),
                )
            payload = self.responses.get((method.upper(), path))
            if payload is None:
                return HttpResponse(404, {}, b"{}")
            if (method.upper(), path) == ("POST", "/core/virtual-machines"):
                self.last_body = body
            return HttpResponse(200, {}, json.dumps(payload).encode("utf-8"))

        self.request = request


class HyperstackCrossRegionTests(unittest.TestCase):
    def test_a4000_is_discovered_outside_the_configured_region(self) -> None:
        transport = CrossRegionTransport()
        provider = HyperstackProvider(
            api_key="test-key",
            environment="env-canada",
            region="CANADA-1",
            fallback_environment="env-canada",
            fallback_region="CANADA-1",
            ssh_key_name="gpu-lease",
            ssh_cidr="203.0.113.10/32",
            image="test-image",
            transport=transport,
        )
        offers = {item.gpu_model: item for item in provider.capacity()}
        self.assertTrue(offers["RTX A4000"].available)
        self.assertIn("NORWAY-1", [
            env["region"] for env in provider._candidate_environments("RTX A4000")
        ])
        pod = provider.create(spec(volume_gb=100))
        self.assertEqual(pod.provider_id, "42")
        sent = json.loads(transport.last_body)
        self.assertEqual(sent["environment_name"], "env-norway")

    def test_stock_is_refreshed_between_capacity_and_create(self) -> None:
        transport = CrossRegionTransport()
        provider = HyperstackProvider(
            api_key="test-key",
            environment="env-canada",
            region="CANADA-1",
            fallback_environment="env-canada",
            fallback_region="CANADA-1",
            ssh_key_name="gpu-lease",
            ssh_cidr="203.0.113.10/32",
            image="test-image",
            transport=transport,
        )
        offers = {item.gpu_model: item for item in provider.capacity()}
        self.assertTrue(offers["RTX A4000"].available)
        transport.responses[("GET", "/core/stocks")] = {
            "stocks": [
                {
                    "region": "CANADA-1",
                    "models": [
                        {"model": "RTX-A4000", "configurations": {"1x": 1}}
                    ],
                },
                {
                    "region": "NORWAY-1",
                    "models": [
                        {"model": "RTX-A4000", "configurations": {"1x": 0}}
                    ],
                },
            ]
        }
        provider.create(spec(volume_gb=100))
        sent = json.loads(transport.last_body)
        self.assertEqual(sent["environment_name"], "env-canada")


if __name__ == "__main__":
    unittest.main()
