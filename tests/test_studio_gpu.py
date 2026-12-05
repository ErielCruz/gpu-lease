from __future__ import annotations

import unittest
from typing import Mapping, Sequence

from gpu_lease.models import CommandResult, ProvisionContext, SessionContext
from gpu_lease.workloads.studio_gpu import (
    BOOTSTRAP,
    READINESS,
    StudioGpuSettings,
    StudioGpuWorkload,
    build,
)


class FakeTransport:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.scripts: list[str] = []
        self.env: dict[str, str] = {}

    def run(self, argv: Sequence[str], *, timeout: int = 300, input: bytes | None = None):
        return CommandResult(0, "")

    def run_script(self, script: str, *, timeout: int = 300, env: Mapping[str, str] | None = None):
        self.scripts.append(script)
        self.env.update(env or {})
        if self.fail:
            return CommandResult(1, "", "boom")
        return CommandResult(0, "STUDIO_OWNER=worker\nSTUDIO_PRIVILEGE=runuser\n")

    def upload(self, local_path: str, remote_path: str) -> None:
        raise AssertionError("the readiness workload uploads nothing")

    def upload_bytes(self, data: bytes, remote_path: str) -> None:
        raise AssertionError("the readiness workload uploads nothing")

    def download(self, remote_path: str, local_path: str) -> None:
        raise AssertionError("the readiness workload downloads nothing")


def provision_ctx() -> ProvisionContext:
    session = SessionContext(
        id="s-1",
        provider_kind="hyperstack",
        remote_id="vm-1",
        workload="studio-gpu",
        purpose="test",
        state="starting",
        hourly_rate=0.5,
        currency="USD",
        storage_size_gb=100,
        ttl_seconds=3600,
        connection=None,
        safe_to_delete_at=None,
        safe_to_delete_note=None,
    )
    return ProvisionContext(session=session, purpose="test")


def session_ctx(**overrides) -> SessionContext:
    base = dict(
        id="s-1",
        provider_kind="hyperstack",
        remote_id="vm-1",
        workload="studio-gpu",
        purpose="test",
        state="running",
        hourly_rate=0.5,
        currency="USD",
        storage_size_gb=100,
        ttl_seconds=3600,
        connection=None,
        safe_to_delete_at=None,
        safe_to_delete_note=None,
    )
    base.update(overrides)
    return SessionContext(**base)


class SettingsTests(unittest.TestCase):
    def test_defaults_and_images(self) -> None:
        settings = StudioGpuSettings.from_environment({})
        self.assertEqual(settings.job_user, "worker")
        self.assertEqual(settings.job_root, "/opt/studio-jobs")
        self.assertEqual(settings.venv, "/opt/studio-venv")
        self.assertEqual(settings.volume_gb, 100)
        self.assertEqual(
            settings.images["hyperstack"],
            "Ubuntu Server 24.04 LTS R570 CUDA 12.8",
        )
        self.assertIsNone(settings.images["runpod"])

    def test_environment_overrides(self) -> None:
        settings = StudioGpuSettings.from_environment(
            {
                "GPU_LEASE_STUDIO_JOB_USER": "worker",
                "GPU_LEASE_STUDIO_JOB_ROOT": "/srv/jobs",
                "GPU_LEASE_STUDIO_VENV": "/srv/venv",
                "GPU_LEASE_STUDIO_VOLUME_GB": "250",
                "STUDIO_RUNPOD_IMAGE": "runpod-image",
            }
        )
        self.assertEqual(settings.job_user, "worker")
        self.assertEqual(settings.job_root, "/srv/jobs")
        self.assertEqual(settings.venv, "/srv/venv")
        self.assertEqual(settings.volume_gb, 250)
        self.assertEqual(settings.images["runpod"], "runpod-image")

    def test_rejects_unsafe_paths_and_names(self) -> None:
        for environ in (
            {"GPU_LEASE_STUDIO_JOB_ROOT": "relative/path"},
            {"GPU_LEASE_STUDIO_JOB_ROOT": "/"},
            {"GPU_LEASE_STUDIO_VENV": "/opt/../etc"},
            {"GPU_LEASE_STUDIO_JOB_USER": "bad user"},
            {"GPU_LEASE_STUDIO_VOLUME_GB": "5"},
        ):
            with self.assertRaises(ValueError, msg=environ):
                StudioGpuSettings.from_environment(environ)


class WorkloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workload = build({})

    def test_identity_and_gpu_allowlists(self) -> None:
        self.assertEqual(self.workload.name, "studio-gpu")
        self.assertIn("RTX A4000", self.workload.gpu_models("hyperstack"))
        self.assertIn("L4", self.workload.gpu_models("runpod"))
        self.assertEqual(self.workload.gpu_models("openrelay"), ("L4",))

    def test_volume_policy(self) -> None:
        self.assertEqual(self.workload.normalize_volume("hyperstack", None), 100)
        with self.assertRaises(ValueError):
            self.workload.normalize_volume("hyperstack", 250)
        self.assertEqual(self.workload.normalize_volume("runpod", None), 100)
        self.assertEqual(self.workload.normalize_volume("runpod", 250), 250)
        with self.assertRaises(ValueError):
            self.workload.normalize_volume("runpod", 5)

    def test_provision_makes_the_machine_ready_and_reports_the_layout(self) -> None:
        transport = FakeTransport()
        info = self.workload.provision(provision_ctx(), transport)
        self.assertEqual(transport.scripts, [BOOTSTRAP])
        self.assertEqual(
            transport.env,
            {"STUDIO_JOB_USER": "worker", "STUDIO_JOB_ROOT": "/opt/studio-jobs", "STUDIO_VENV": "/opt/studio-venv"},
        )
        self.assertEqual(info["kind"], "studio-gpu")
        self.assertEqual(info["owner"], "worker")
        self.assertEqual(info["privilege"], "runuser")
        self.assertEqual(info["venv"], "/opt/studio-venv")
        self.assertEqual(info["job_root"], "/opt/studio-jobs")
        self.assertEqual(info["python"], "/opt/studio-venv/bin/python")
        self.assertEqual(info["layout_version"], 1)

    def test_provision_requires_the_owner_and_privilege_markers(self) -> None:
        class NoMarkers(FakeTransport):
            def run_script(self, script, *, timeout=300, env=None):
                self.scripts.append(script)
                return CommandResult(0, "studio-gpu machine ready\n", "")

        with self.assertRaises(ValueError):
            self.workload.provision(provision_ctx(), NoMarkers())

    def test_venv_is_owned_by_the_job_owner_and_owner_only(self) -> None:
        self.assertIn('chown -R "$JOB_OWNER":"$JOB_OWNER" "$STUDIO_VENV"', BOOTSTRAP)
        self.assertIn('chmod -R u+rwX,go-rwx "$STUDIO_VENV"', BOOTSTRAP)
        self.assertNotIn("chown -R root:root", BOOTSTRAP)
        self.assertNotIn("chmod -R a+rX", BOOTSTRAP)

    def test_root_or_non_lowercase_job_user_is_rejected(self) -> None:
        for name in ("root", "0", "Ubuntu", "bad user", "a" * 40):
            with self.assertRaises(ValueError, msg=name):
                StudioGpuSettings.from_environment({"GPU_LEASE_STUDIO_JOB_USER": name})

    def test_bootstrap_is_machine_readiness_only(self) -> None:
        # Workflow content must stay with the client's workflow registry.
        for forbidden in ("comfy", "comfyui", "model", "pip install torch", "custom_node"):
            self.assertNotIn(forbidden, BOOTSTRAP.lower())
        self.assertIn("nvidia-smi", BOOTSTRAP)
        self.assertIn("useradd", BOOTSTRAP)
        self.assertIn("python3 -m venv", BOOTSTRAP)

    def test_job_root_is_owned_by_the_login_user_when_ssh_is_not_root(self) -> None:
        # On Hyperstack the SSH user is `ubuntu` (non-root) and jobs run as that
        # user, so a dedicated owner would lock it out of the job tree.
        self.assertIn('if [ "$(id -u)" -eq 0 ]', BOOTSTRAP)
        self.assertIn('JOB_OWNER="$(id -un)"', BOOTSTRAP)
        self.assertIn('chown "$JOB_OWNER:$JOB_OWNER"', BOOTSTRAP)

    def test_readiness_follows_the_machine_check(self) -> None:
        self.assertTrue(self.workload.readiness(session_ctx(), FakeTransport()))
        self.assertFalse(self.workload.readiness(session_ctx(), FakeTransport(fail=True)))

    def test_scratch_workspaces_are_always_safe_to_destroy(self) -> None:
        decision = self.workload.collect_before_shutdown(session_ctx(), force=False)
        self.assertTrue(decision.ready)
        self.assertIn("scratch", decision.reason)
        forced = self.workload.collect_before_shutdown(session_ctx(), force=True)
        self.assertTrue(forced.ready)
        marked = self.workload.collect_before_shutdown(
            session_ctx(safe_to_delete_at="2026-12-05T00:00:00+00:00", safe_to_delete_note="done"),
            force=False,
        )
        self.assertTrue(marked.ready)
        self.assertIn("marked safe", marked.reason)
        self.assertIsNone(self.workload.on_shutdown_complete(session_ctx()))


if __name__ == "__main__":
    unittest.main()
