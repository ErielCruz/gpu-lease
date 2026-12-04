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


if __name__ == "__main__":
    unittest.main()
