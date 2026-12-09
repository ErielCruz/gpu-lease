from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from gpu_lease.cli import run_provider_check
from gpu_lease.providers.base import HttpResponse
from gpu_lease.providers.hyperstack import HyperstackProvider
from gpu_lease.providers.openrelay import OpenRelayProvider
from gpu_lease.providers.runpod import RunpodProvider
from tests.test_hyperstack import FakeTransport as HyperstackTransport


class FakeHttp:
    def __init__(self, responses):
        self.responses = responses

    def request(self, method, url, *, headers, body, timeout):
        path = urlsplit(url).path
        payload = self.responses.get((method, path))
        if payload is None:
            return HttpResponse(404, {}, b'{"error":"missing"}')
        return HttpResponse(200, {}, json.dumps(payload).encode())


def runpod_transport(*, ssh_keys=("ssh-ed25519 AAAA test",)):
    return FakeHttp(
        {
            ("GET", "/v2/catalog/gpus"): {
                "gpus": [
                    {
                        "id": "NVIDIA L4",
                        "name": "NVIDIA L4",
                        "availability": "HIGH",
                        "price": {"secure": 0.5},
                    }
                ]
            },
            ("GET", "/v2/account/ssh-keys"): {"keys": list(ssh_keys)},
        }
    )


class ProviderCheckTests(unittest.TestCase):
    def test_hyperstack_check_reports_api_key_image_key_and_capacity(self) -> None:
        provider = HyperstackProvider(
            api_key="test-key",
            environment="env-norway",
            region="NORWAY-1",
            ssh_key_name="gpu-lease",
            ssh_cidr="203.0.113.10/32",
            image="test-image",
            transport=HyperstackTransport(),
        )
        result = provider.check(image="test-image")
        self.assertTrue(result.api_ok)
        self.assertTrue(result.ssh_key_ok)
        self.assertTrue(result.image_ok)
        self.assertGreaterEqual(result.offers, 1)

    def test_runpod_check_reports_api_key_image_key_and_capacity(self) -> None:
        provider = RunpodProvider(api_key="test-key", transport=runpod_transport())
        result = provider.check(image="runpod-image")
        self.assertTrue(result.api_ok)
        self.assertTrue(result.ssh_key_ok)
        self.assertTrue(result.image_ok)
        self.assertEqual(result.offers, 1)

    def test_runpod_check_catches_missing_ssh_key(self) -> None:
        provider = RunpodProvider(
            api_key="test-key", transport=runpod_transport(ssh_keys=())
        )
        result = provider.check(image="runpod-image")
        self.assertTrue(result.api_ok)
        self.assertFalse(result.ssh_key_ok)
        self.assertTrue(any("SSH key" in note for note in result.notes))

    def test_openrelay_check_reports_api_key_image_key_and_capacity(self) -> None:
        provider = OpenRelayProvider(
            api_key="test-key",
            ssh_key_ids=("key-1",),
            transport=FakeHttp(
                {
                    ("GET", "/v1/pods/capacity"): {
                        "items": [
                            {
                                "gpuModelId": "l4",
                                "name": "NVIDIA L4",
                                "freeUnits": 1,
                                "rateOnDemandCentsPerHour": 50,
                            }
                        ]
                    }
                }
            ),
        )
        result = provider.check(image="openrelay-image")
        self.assertTrue(result.api_ok)
        self.assertTrue(result.ssh_key_ok)
        self.assertTrue(result.image_ok)
        self.assertEqual(result.offers, 1)

    def test_cli_check_returns_success_with_a_readable_private_key(self) -> None:
        class Workload:
            def image_for(self, provider_kind):
                return "runpod-image"

        class Settings:
            def __init__(self, key):
                self.key = key

            def provider_connectors(self):
                return {
                    "runpod": RunpodProvider(
                        api_key="test-key", transport=runpod_transport()
                    )
                }

            def ssh_key_for(self, provider_kind):
                return self.key

        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "id_ed25519"
            key.write_text("private")
            with patch(
                "gpu_lease.cli.load_workloads",
                return_value={"gpu-base": Workload()},
            ):
                code = run_provider_check(
                    Settings(key), provider="runpod", workload_name="gpu-base"
                )
        self.assertEqual(code, 0)

    def test_cli_check_fails_on_missing_private_key(self) -> None:
        class Workload:
            def image_for(self, provider_kind):
                return "runpod-image"

        class Settings:
            def provider_connectors(self):
                return {
                    "runpod": RunpodProvider(
                        api_key="test-key", transport=runpod_transport()
                    )
                }

            def ssh_key_for(self, provider_kind):
                return Path("/nonexistent/gpu-lease-key")

        with patch(
            "gpu_lease.cli.load_workloads",
            return_value={"gpu-base": Workload()},
        ):
            code = run_provider_check(
                Settings(), provider="runpod", workload_name="gpu-base"
            )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
