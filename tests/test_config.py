from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from gpu_lease.config import Settings, _validate_bind_host


class BindHostTests(unittest.TestCase):
    def test_any_bind_requires_explicit_opt_in(self) -> None:
        with self.assertRaises(ValueError):
            _validate_bind_host("0.0.0.0", {})
        _validate_bind_host("0.0.0.0", {"GPU_LEASE_ALLOW_ANY_BIND": "1"})

    def test_tailscale_and_loopback_are_allowed(self) -> None:
        _validate_bind_host("127.0.0.1", {})
        _validate_bind_host("100.102.239.105", {})

    def test_process_environment_does_not_leak_into_injected_mapping(self) -> None:
        # The opt-in must come from the mapping under test, not from the real
        # process environment.
        with patch.dict(os.environ, {"GPU_LEASE_ALLOW_ANY_BIND": "1"}):
            with self.assertRaises(ValueError):
                _validate_bind_host("0.0.0.0", {})

    def test_event_retention_days_defaults_and_bounds(self) -> None:
        self.assertEqual(Settings.from_environment({}).event_retention_days, 180)
        self.assertEqual(
            Settings.from_environment(
                {"GPU_LEASE_EVENT_RETENTION_DAYS": "30"}
            ).event_retention_days,
            30,
        )
        self.assertEqual(
            Settings.from_environment(
                {"GPU_LEASE_EVENT_RETENTION_DAYS": "0"}
            ).event_retention_days,
            0,
        )
        with self.assertRaises(ValueError):
            Settings.from_environment(
                {"GPU_LEASE_EVENT_RETENTION_DAYS": "3651"}
            )

    def test_only_hyperstack_is_configured_even_with_other_provider_keys(self) -> None:
        settings = Settings.from_environment(
            {
                "HYPERSTACK_API_KEY": "h",
                "RUNPOD_API_KEY": "r",
                "OPENRELAY_API_KEY": "o",
            }
        )
        self.assertEqual(list(settings.providers), ["hyperstack"])
        self.assertEqual(list(settings.provider_connectors()), ["hyperstack"])

    def test_provision_timeout_defaults_and_bounds(self) -> None:
        self.assertEqual(Settings.from_environment({}).provision_timeout_seconds, 600)
        self.assertEqual(
            Settings.from_environment(
                {"GPU_LEASE_PROVISION_TIMEOUT_SECONDS": "900"}
            ).provision_timeout_seconds,
            900,
        )
        for invalid in ("59", "3601"):
            with self.assertRaises(ValueError):
                Settings.from_environment(
                    {"GPU_LEASE_PROVISION_TIMEOUT_SECONDS": invalid}
                )


if __name__ == "__main__":
    unittest.main()
