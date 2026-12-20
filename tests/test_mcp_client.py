from __future__ import annotations

import io
import json
import unittest
from urllib.error import HTTPError
from urllib.request import Request

from gpu_lease.mcp_client import GpuLeaseApi, LeaseApiError


class FakeResponse:
    def __init__(self, body: dict) -> None:
        self._body = json.dumps(body).encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class RecordingOpener:
    def __init__(self, body: dict | None = None, error: HTTPError | None = None) -> None:
        self.body = body or {}
        self.error = error
        self.requests: list[Request] = []

    def __call__(self, request: Request, *, timeout: float):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return FakeResponse(self.body)


class GpuLeaseApiTests(unittest.TestCase):
    def test_capacity_sends_bearer_token_and_query(self) -> None:
        opener = RecordingOpener(
            {"offers": [{"provider": "hyperstack"}], "errors": []}
        )
        api = GpuLeaseApi(
            base_url="http://127.0.0.1:8090/",
            token="secret",
            opener=opener,
        )
        result = api.capacity(
            workload="gpu-base", gpu="auto", providers=["hyperstack", "runpod"]
        )
        self.assertEqual(result["offers"][0]["provider"], "hyperstack")
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1:8090/v1/capacity?"
            "workload=gpu-base&gpu=auto&providers=hyperstack%2Crunpod",
        )
        self.assertEqual(request.headers["Authorization"], "Bearer secret")

    def test_launch_posts_json_body(self) -> None:
        opener = RecordingOpener({"session_id": "sess-1"})
        api = GpuLeaseApi(base_url="http://lease", token="secret", opener=opener)
        api.launch(workload="gpu-base", purpose="test", providers=["runpod"])
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["providers"], ["runpod"])
        self.assertEqual(body["purpose"], "test")

    def test_session_id_is_path_escaped(self) -> None:
        opener = RecordingOpener({})
        api = GpuLeaseApi(base_url="http://lease", token="secret", opener=opener)
        api.session("abc/../def")
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/sessions/abc%2F..%2Fdef"))

    def test_http_error_surfaces_the_api_message(self) -> None:
        error = HTTPError(
            "http://lease/v1/sessions",
            409,
            "Conflict",
            {},
            io.BytesIO(
                b'{"error": {"code": "capacity", "message": "no permitted GPU is available"}}'
            ),
        )
        opener = RecordingOpener(error=error)
        api = GpuLeaseApi(base_url="http://lease", token="secret", opener=opener)
        with self.assertRaises(LeaseApiError) as raised:
            api.sessions()
        self.assertIn("no permitted GPU is available", str(raised.exception))

    def test_missing_token_fails_before_network(self) -> None:
        opener = RecordingOpener({})
        api = GpuLeaseApi(base_url="http://lease", token="", opener=opener)
        with self.assertRaises(LeaseApiError):
            api.sessions()
        self.assertEqual(opener.requests, [])

    def test_health_needs_no_token(self) -> None:
        opener = RecordingOpener({"ok": True})
        api = GpuLeaseApi(base_url="http://lease", token="", opener=opener)
        self.assertTrue(api.health()["ok"])
        self.assertNotIn("Authorization", opener.requests[0].headers)


if __name__ == "__main__":
    unittest.main()
