"""Cheapest-first GPU offer selection across configured providers."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from gpu_lease.models import LaunchCandidate, Workload
from gpu_lease.providers.base import (
    ProviderError,
    permitted_gpu_models,
    provider_enabled,
)

_logger = logging.getLogger(__name__)

PROVIDER_ORDER = {"openrelay": 0, "runpod": 1, "hyperstack": 2}
GPU_ORDER = {
    "openrelay": ("L4",),
    "runpod": ("RTX 2000 ADA", "RTX 4000 ADA", "L4", "RTX A6000"),
    "hyperstack": ("RTX A4000", "RTX A6000"),
}


@dataclass(frozen=True)
class Offer:
    candidate: LaunchCandidate
    availability: str | None = None

    def to_public(self) -> dict[str, Any]:
        return {
            "provider": self.candidate.provider_kind,
            "gpu": self.candidate.gpu_model,
            "hourly_rate": self.candidate.hourly_rate,
            "currency": self.candidate.currency,
            "available": True,
            "price_comparable": self.candidate.price_comparable,
        }


@dataclass
class PlannerResult:
    offers: list[Offer] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def build_offers(
    *,
    connectors: Mapping[str, Any],
    provider_settings: Mapping[str, Any],
    workload: Workload,
    gpu: str = "auto",
    providers: Sequence[str] = (),
    volume_gb: int | None = None,
) -> PlannerResult:
    """Return available offers sorted by price, then provider/GPU order.

    A capacity error from one provider never blocks another provider. A
    non-USD quote is retained but marked non-comparable and sorted last.
    """
    requested = (gpu or "auto").strip().upper()
    auto = requested in {"AUTO", "CHEAPEST"}
    allow = {item.strip().casefold() for item in providers if item.strip()}
    result = PlannerResult()

    for provider_kind, provider in connectors.items():
        if not provider_enabled(provider_kind):
            continue
        if allow and provider_kind not in allow:
            continue
        if provider_kind not in workload.supported_providers:
            continue
        settings = provider_settings.get(provider_kind)
        if settings is None:
            continue
        image = workload.image_for(provider_kind)
        if not image:
            result.errors.append(f"{provider_kind}: workload has no image")
            continue
        try:
            items = provider.capacity()
        except ProviderError as exc:
            result.errors.append(f"{provider_kind}: capacity failed ({exc.kind.value})")
            _logger.info("capacity failed for %s: %s", provider_kind, exc.kind.value)
            continue
        except Exception as exc:  # noqa: BLE001 - one provider must not block others
            result.errors.append(f"{provider_kind}: capacity failed ({type(exc).__name__})")
            _logger.warning("capacity failed for %s: %s", provider_kind, type(exc).__name__)
            continue

        policy = {name.upper() for name in permitted_gpu_models(provider_kind)}
        permitted = tuple(
            name for name in workload.gpu_models(provider_kind)
            if name.upper() in policy
        )
        for item in items:
            if not getattr(item, "available", False):
                continue
            model = str(getattr(item, "gpu_model", "") or "").upper()
            canonical = next((name for name in permitted if name.upper() == model), None)
            if canonical is None:
                continue
            if not auto and canonical.upper() != requested:
                continue
            try:
                size = workload.normalize_volume(provider_kind, volume_gb)
            except ValueError as exc:
                result.errors.append(f"{provider_kind}: {exc}")
                continue
            rate = getattr(item, "hourly_rate", None)
            currency = str(getattr(item, "currency", "") or "USD").upper()
            result.offers.append(
                Offer(
                    candidate=LaunchCandidate(
                        provider_kind=provider_kind,
                        account_ref=str(settings.account_ref or "default"),
                        gpu_model=canonical,
                        hourly_rate=float(rate) if isinstance(rate, (int, float)) else None,
                        currency=currency,
                        storage_size_gb=size,
                        image=image,
                        price_comparable=currency == "USD",
                    ),
                    availability=getattr(item, "availability", None),
                )
            )

    result.offers.sort(key=_offer_key)
    return result


def _offer_key(offer: Offer) -> tuple[Any, ...]:
    candidate = offer.candidate
    return (
        0 if candidate.price_comparable else 1,
        0 if candidate.hourly_rate is not None else 1,
        candidate.hourly_rate if candidate.hourly_rate is not None else 0.0,
        PROVIDER_ORDER.get(candidate.provider_kind, 99),
        _gpu_index(candidate.provider_kind, candidate.gpu_model),
        candidate.gpu_model,
    )


def _gpu_index(provider_kind: str, gpu_model: str) -> int:
    order = GPU_ORDER.get(provider_kind, ())
    try:
        return order.index(gpu_model)
    except ValueError:
        return 99
