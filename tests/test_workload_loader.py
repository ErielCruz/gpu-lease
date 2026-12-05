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
        self.assertEqual(sorted(workloads), ["demo-desktop", "studio-gpu"])
        self.assertEqual(seen["environ"], {"A": "1"})

    def test_builtin_studio_gpu_is_always_present(self) -> None:
        with patch.object(loader, "entry_points", return_value=[]):
            workloads = loader.load_workloads()
        self.assertEqual(sorted(workloads), ["studio-gpu"])
        self.assertIn("RTX A4000", workloads["studio-gpu"].gpu_models("hyperstack"))

    def test_broken_plugin_is_skipped(self) -> None:
        with patch.object(
            loader,
            "entry_points",
            return_value=[FakeEntryPoint("broken", None, fail=True)],
        ):
            self.assertEqual(sorted(loader.load_workloads()), ["studio-gpu"])

    def test_duplicate_name_keeps_first(self) -> None:
        first = FakeEntryPoint("first", lambda env: FakeWorkload("same"))
        second = FakeEntryPoint("second", lambda env: FakeWorkload("same"))
        with patch.object(loader, "entry_points", return_value=[first, second]):
            workloads = loader.load_workloads()
        self.assertEqual(sorted(workloads), ["same", "studio-gpu"])

    def test_plugin_cannot_override_the_builtin(self) -> None:
        # The built-in wins: a plugin claiming the studio-gpu name is ignored.
        clash = FakeEntryPoint("clash", lambda env: FakeWorkload("studio-gpu"))
        with patch.object(loader, "entry_points", return_value=[clash]):
            workloads = loader.load_workloads()
        self.assertEqual(list(workloads), ["studio-gpu"])
        self.assertTrue(hasattr(workloads["studio-gpu"], "gpu_models"))

    def test_no_plugins_is_valid(self) -> None:
        with patch.object(loader, "entry_points", return_value=[]):
            self.assertEqual(sorted(loader.load_workloads()), ["studio-gpu"])


if __name__ == "__main__":
    unittest.main()
