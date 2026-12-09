from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from gpu_lease.api import create_app
from tests.test_kernel import make_kernel, make_settings
from tests.fakes import FakeProvider, FakeWorkload


class ApiTests(unittest.TestCase):
    def test_auth_create_mark_safe_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}

            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(
                client.get("/v1/sessions").status_code, 401
            )

            response = client.post(
                "/v1/sessions",
                headers=headers,
                json={
                    "workload": "fake-desktop",
                    "purpose": "test session",
                    "gpu": "auto",
                },
            )
            self.assertEqual(response.status_code, 202, response.text)
            session_id = response.json()["session_id"]
            self.assertEqual(response.json()["state"], "reserved")

            kernel.run_once()
            kernel.run_once()
            status = client.get(f"/v1/sessions/{session_id}", headers=headers)
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.json()["session"]["state"], "running")

            marked = client.post(
                f"/v1/sessions/{session_id}/mark-safe",
                headers=headers,
                json={"note": "synced"},
            )
            self.assertEqual(marked.status_code, 200, marked.text)

            shutdown = client.post(
                f"/v1/sessions/{session_id}/shutdown",
                headers=headers,
                json={"reason": "owner_request", "force": False},
            )
            self.assertEqual(shutdown.status_code, 202, shutdown.text)
            self.assertEqual(shutdown.json()["state"], "pending")

            kernel.run_once()
            current = client.get(f"/v1/sessions/{session_id}/shutdown", headers=headers)
            self.assertEqual(current.json()["state"], "completed")
            final = client.get(f"/v1/sessions/{session_id}", headers=headers)
            self.assertEqual(final.json()["session"]["state"], "deleted")

    def test_unknown_workload_is_404_not_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            client = TestClient(create_app(kernel, store, settings))
            response = client.get(
                "/v1/capacity?workload=studio-gpu",
                headers={"Authorization": "Bearer test-token"},
            )
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()["error"]["code"], "not_found")

    def test_cors_preflight_is_not_blocked_by_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            settings = type(settings)(
                **{**settings.__dict__, "cors_origins": ("https://app.example",)}
            )
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            response = client.options(
                "/v1/sessions",
                headers={
                    "Origin": "https://app.example",
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.headers.get("access-control-allow-origin"),
                "https://app.example",
            )

    def test_missing_session_post_returns_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}
            response = client.post(
                "/v1/sessions/not-a-session/shutdown",
                headers=headers,
                json={"reason": "owner_request"},
            )
            self.assertEqual(response.status_code, 404)

    def test_force_shutdown_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}
            response = client.post(
                "/v1/sessions",
                headers=headers,
                json={"workload": "fake-desktop", "purpose": "force test"},
            )
            session_id = response.json()["session_id"]
            kernel.run_once()
            kernel.run_once()
            response = client.post(
                f"/v1/sessions/{session_id}/shutdown",
                headers=headers,
                json={"reason": "owner_request", "force": True},
            )
            self.assertEqual(response.status_code, 202, response.text)
            self.assertTrue(response.json()["forced"])
            kernel.run_once()
            current = client.get(f"/v1/sessions/{session_id}/shutdown", headers=headers)
            self.assertEqual(current.json()["state"], "completed")

    def test_blank_fields_are_rejected_with_422(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}
            response = client.post(
                "/v1/sessions",
                headers=headers,
                json={"workload": "fake-desktop", "purpose": "   "},
            )
            self.assertEqual(response.status_code, 422, response.text)
            created = client.post(
                "/v1/sessions",
                headers=headers,
                json={"workload": "fake-desktop", "purpose": "ok"},
            )
            session_id = created.json()["session_id"]
            kernel.run_once()
            kernel.run_once()
            shutdown = client.post(
                f"/v1/sessions/{session_id}/shutdown",
                headers=headers,
                json={"reason": "  "},
            )
            self.assertEqual(shutdown.status_code, 422, shutdown.text)

    def test_replay_of_released_intent_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, FakeProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}
            body = {
                "workload": "fake-desktop",
                "purpose": "replay",
                "intent_id": "3f2b1c4d-5e6a-4b7c-8d9e-0a1b2c3d4e5f",
            }
            first = client.post("/v1/sessions", headers=headers, json=body)
            self.assertEqual(first.status_code, 202, first.text)
            session_id = first.json()["session_id"]
            kernel.abandon(session_id)
            replay = client.post("/v1/sessions", headers=headers, json=body)
            self.assertEqual(replay.status_code, 409, replay.text)

    def test_confirm_inventory_endpoint_unblocks_shutdown(self) -> None:
        class EmptyStorageProvider(FakeProvider):
            def list_storage(self, pod_id: str):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store, kernel = make_kernel(root, EmptyStorageProvider(), FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}
            created = client.post(
                "/v1/sessions",
                headers=headers,
                json={"workload": "fake-desktop", "purpose": "inventory"},
            )
            session_id = created.json()["session_id"]
            kernel.run_once()
            kernel.run_once()
            client.post(
                f"/v1/sessions/{session_id}/shutdown",
                headers=headers,
                json={"reason": "owner_request", "force": True},
            )
            kernel.run_once()
            current = client.get(f"/v1/sessions/{session_id}/shutdown", headers=headers)
            self.assertEqual(current.json()["state"], "collecting")

            confirmed = client.post(
                f"/v1/sessions/{session_id}/shutdown/confirm-inventory",
                headers=headers,
                json={"note": "checked the console"},
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertTrue(confirmed.json()["inventory_complete"])
            kernel.run_once()
            current = client.get(f"/v1/sessions/{session_id}/shutdown", headers=headers)
            self.assertEqual(current.json()["state"], "completed")


    def test_adopt_renew_and_event_cursor(self) -> None:
        from gpu_lease.providers.base import ProviderPod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = FakeProvider()
            provider.pods = [
                ProviderPod(
                    provider_id="vm-console",
                    name="console-vm",
                    state="running",
                    raw_status="ACTIVE",
                    gpu_model="RTX A4000",
                    gpu_count=1,
                    volume_gb=100,
                    hourly_rate=0.5,
                    currency="USD",
                    created_at="2026-12-05T00:00:00+00:00",
                )
            ]
            settings = make_settings(root)
            store, kernel = make_kernel(root, provider, FakeWorkload())
            app = create_app(kernel, store, settings)
            client = TestClient(app)
            headers = {"Authorization": "Bearer test-token"}

            adopted = client.post(
                "/v1/sessions/adopt",
                headers=headers,
                json={
                    "provider_kind": "hyperstack",
                    "remote_id": "vm-console",
                    "workload": "fake-desktop",
                    "purpose": "console vm",
                    "ttl_minutes": 60,
                },
            )
            self.assertEqual(adopted.status_code, 201, adopted.text)
            session_id = adopted.json()["session_id"]

            kernel.run_once()
            status = client.get(f"/v1/sessions/{session_id}", headers=headers)
            self.assertEqual(status.json()["session"]["state"], "running")
            self.assertEqual(status.json()["ssh"]["host_key_alias"], "hyperstack-vm-console")
            self.assertTrue(status.json()["ssh"]["host_key"].startswith("ssh-ed25519 "))

            renewed = client.post(f"/v1/sessions/{session_id}/renew", headers=headers)
            self.assertEqual(renewed.status_code, 200, renewed.text)
            self.assertIsNotNone(renewed.json()["lease_expires_at"])

            events = client.get("/v1/events", headers=headers, params={"after_id": 0})
            kinds = [event["kind"] for event in events.json()["events"]]
            self.assertIn("session_adopted", kinds)
            self.assertIn("lease_renewed", kinds)
            by_kind = {event["kind"]: event for event in events.json()["events"]}
            self.assertEqual(
                by_kind["session_adopted"]["data"]["provider"], "hyperstack"
            )
            self.assertNotIn("remote_id", by_kind["session_adopted"]["data"])
            self.assertIn("lease_expires_at", by_kind["lease_renewed"]["data"])
            self.assertIsInstance(by_kind["lease_renewed"]["data"], dict)
            tail = events.json()["events"][-1]["id"]
            empty = client.get("/v1/events", headers=headers, params={"after_id": tail})
            self.assertEqual(empty.json()["events"], [])


if __name__ == "__main__":
    unittest.main()
