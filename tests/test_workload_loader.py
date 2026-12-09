from __future__ import annotations

import unittest
from unittest.mock import patch

from gpu_lease.workloads import loader


class FakeEntryPoint:
    def __init__(self, name, factory, *, fail=False):
        self.name = name
        self._factory = factory
        self._fail = fail

    def load(self):
        if self._fail:
            raise ImportError("broken plugin")
        return self._factory


class FakeWorkload:
    def __init__(self, name):
        self.name = name


class WorkloadLoaderTests(unittest.TestCase):
    def test_loads_plugins_with_environment(self) -> None:
        seen = {}

        def factory(environ):
            seen["environ"] = environ
            return FakeWorkload("demo-desktop")

        with patch.object(loader, "entry_points", return_value=[FakeEntryPoint("demo", factory)]):
            workloads = loader.load_workloads({"A": "1"})
        self.assertEqual(sorted(workloads), ["demo-desktop", "gpu-base"])
        self.assertEqual(seen["environ"], {"A": "1"})

    def test_builtin_gpu_base_is_always_present(self) -> None:
        with patch.object(loader, "entry_points", return_value=[]):
            workloads = loader.load_workloads()
        self.assertEqual(sorted(workloads), ["gpu-base"])
        self.assertIn("RTX A4000", workloads["gpu-base"].gpu_models("hyperstack"))

    def test_broken_plugin_is_skipped(self) -> None:
        with patch.object(
            loader,
            "entry_points",
            return_value=[FakeEntryPoint("broken", None, fail=True)],
        ):
            self.assertEqual(sorted(loader.load_workloads()), ["gpu-base"])

    def test_duplicate_name_keeps_first(self) -> None:
        first = FakeEntryPoint("first", lambda env: FakeWorkload("same"))
        second = FakeEntryPoint("second", lambda env: FakeWorkload("same"))
        with patch.object(loader, "entry_points", return_value=[first, second]):
            workloads = loader.load_workloads()
        self.assertEqual(sorted(workloads), ["gpu-base", "same"])

    def test_plugin_cannot_override_the_builtin(self) -> None:
        clash = FakeEntryPoint("clash", lambda env: FakeWorkload("gpu-base"))
        with patch.object(loader, "entry_points", return_value=[clash]):
            workloads = loader.load_workloads()
        self.assertEqual(list(workloads), ["gpu-base"])
        self.assertTrue(hasattr(workloads["gpu-base"], "gpu_models"))

    def test_no_plugins_is_valid(self) -> None:
        with patch.object(loader, "entry_points", return_value=[]):
            self.assertEqual(sorted(loader.load_workloads()), ["gpu-base"])


if __name__ == "__main__":
    unittest.main()
