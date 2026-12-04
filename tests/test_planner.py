from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gpu_lease.models import LaunchRequest, ProviderSettings
from gpu_lease.planner import build_offers
from tests.fakes import FakeProvider, FakeWorkload


class PlannerTests(unittest.TestCase):
    def test_cheapest_first_across_providers(self) -> None:
        cheap = FakeProvider(rate=0.15, gpu="RTX A4000")
        expensive = FakeProvider(rate=0.50, gpu="RTX A6000")
        cheap.kind = "hyperstack"
        expensive.kind = "hyperstack"
        settings = {
            "hyperstack": ProviderSettings(
                kind="hyperstack", account_ref="default", image="image", api_key="x"
            )
        }
        workload = FakeWorkload()
        result = build_offers(
            connectors={"hyperstack": cheap},
            provider_settings=settings,
            workload=workload,
            gpu="auto",
        )
        self.assertEqual(result.offers[0].candidate.hourly_rate, 0.15)

    def test_capacity_error_does_not_block_another_provider(self) -> None:
        class Broken:
            kind = "runpod"

            def capacity(self):
                raise RuntimeError("down")

        workload = FakeWorkload()
        workload.supported_providers = ("hyperstack", "runpod")
        result = build_offers(
            connectors={"runpod": Broken(), "hyperstack": FakeProvider()},
            provider_settings={
                "runpod": ProviderSettings(
                    kind="runpod", account_ref="default", image="r", api_key="x"
                ),
                "hyperstack": ProviderSettings(
                    kind="hyperstack", account_ref="default", image="h", api_key="x"
                ),
            },
            workload=workload,
            gpu="auto",
        )
        self.assertEqual(len(result.offers), 1)
        self.assertTrue(any("runpod" in item for item in result.errors))

    def test_non_usd_offer_sorts_last(self) -> None:
        class EurProvider(FakeProvider):
            def capacity(self):
                item = super().capacity()[0]
                return [
                    type(item)(
                        gpu_model=item.gpu_model,
                        available=True,
                        availability="1",
                        hourly_rate=0.01,
                        currency="EUR",
                        provider_model_id="eur",
                    )
                ]

        class UsdProvider(FakeProvider):
            def capacity(self):
                item = super().capacity()[0]
                return [
                    type(item)(
                        gpu_model=item.gpu_model,
                        available=True,
                        availability="1",
                        hourly_rate=1.0,
                        currency="USD",
                        provider_model_id="usd",
                    )
                ]

        workload = FakeWorkload()
        workload.supported_providers = ("runpod", "hyperstack")
        result = build_offers(
            connectors={"runpod": EurProvider(), "hyperstack": UsdProvider()},
            provider_settings={
                "runpod": ProviderSettings(
                    kind="runpod", account_ref="default", image="r", api_key="x"
                ),
                "hyperstack": ProviderSettings(
                    kind="hyperstack", account_ref="default", image="h", api_key="x"
                ),
            },
            workload=workload,
            gpu="auto",
        )
        self.assertEqual(result.offers[0].candidate.currency, "USD")
        self.assertFalse(result.offers[1].candidate.price_comparable)


if __name__ == "__main__":
    unittest.main()
