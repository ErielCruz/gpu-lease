from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gpu_lease.models import LaunchRequest, ProviderSettings
from gpu_lease.planner import build_offers
from tests.fakes import FakeProvider, FakeWorkload


class PlannerTests(unittest.TestCase):
    def test_only_a4000_is_offered_even_if_provider_lists_a6000(self) -> None:
        class TwoGpuProvider(FakeProvider):
            def capacity(self):
                item = super().capacity()[0]
                return [
                    item,
                    type(item)(
                        gpu_model="RTX A6000",
                        available=True,
                        availability="1",
                        hourly_rate=0.50,
                        currency="USD",
                        provider_model_id="a6000",
                    ),
                ]

        settings = {
            "hyperstack": ProviderSettings(
                kind="hyperstack", account_ref="default", image="image", api_key="x"
            )
        }
        result = build_offers(
            connectors={"hyperstack": TwoGpuProvider()},
            provider_settings=settings,
            workload=FakeWorkload(),
            gpu="auto",
        )
        self.assertEqual(len(result.offers), 1)
        self.assertEqual(result.offers[0].candidate.gpu_model, "RTX A4000")
        self.assertEqual(result.offers[0].candidate.hourly_rate, 0.15)

    def test_disabled_a6000_and_other_providers_are_not_offered(self) -> None:
        runpod = FakeProvider(rate=0.01, gpu="L4")
        runpod.kind = "runpod"
        openrelay = FakeProvider(rate=0.01, gpu="L4")
        openrelay.kind = "openrelay"
        settings = {
            "hyperstack": ProviderSettings(
                kind="hyperstack", account_ref="default", image="h", api_key="x"
            ),
            "runpod": ProviderSettings(
                kind="runpod", account_ref="default", image="r", api_key="x"
            ),
            "openrelay": ProviderSettings(
                kind="openrelay", account_ref="default", image="o", api_key="x"
            ),
        }
        workload = FakeWorkload()
        workload.supported_providers = ("hyperstack", "runpod", "openrelay")
        result = build_offers(
            connectors={"runpod": runpod, "openrelay": openrelay, "hyperstack": FakeProvider()},
            provider_settings=settings,
            workload=workload,
            gpu="auto",
        )
        self.assertEqual(
            [(offer.candidate.provider_kind, offer.candidate.gpu_model) for offer in result.offers],
            [("hyperstack", "RTX A4000")],
        )

    def test_disabled_provider_capacity_is_not_called(self) -> None:
        class Broken:
            kind = "runpod"

            def capacity(self):
                raise AssertionError("disabled provider capacity must not be called")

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
        self.assertEqual(result.errors, [])

    def test_non_usd_offer_sorts_last(self) -> None:
        class MixedCurrencyProvider(FakeProvider):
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
                    ),
                    type(item)(
                        gpu_model=item.gpu_model,
                        available=True,
                        availability="1",
                        hourly_rate=1.0,
                        currency="USD",
                        provider_model_id="usd",
                    ),
                ]

        result = build_offers(
            connectors={"hyperstack": MixedCurrencyProvider()},
            provider_settings={
                "hyperstack": ProviderSettings(
                    kind="hyperstack", account_ref="default", image="h", api_key="x"
                )
            },
            workload=FakeWorkload(),
            gpu="auto",
        )
        self.assertEqual(len(result.offers), 2)
        self.assertEqual(result.offers[0].candidate.currency, "USD")
        self.assertFalse(result.offers[1].candidate.price_comparable)


if __name__ == "__main__":
    unittest.main()
