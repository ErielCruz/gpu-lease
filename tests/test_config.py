from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from gpu_lease.config import _validate_bind_host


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


if __name__ == "__main__":
    unittest.main()
