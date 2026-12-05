from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from gpu_lease.providers.base import ProviderError, ProviderErrorKind
from gpu_lease.providers.runpod import RunpodProvider

GOOD_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGoodKeyForTests"
EVIL_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEvilKeyForTests"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/hostkey":
            if self.server.redirect:
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{self.server.server_port}/evil"
                )
                self.end_headers()
                return
            self._serve(GOOD_KEY)
            return
        if self.path == "/evil":
            self._serve(EVIL_KEY)
            return
        self.send_error(404)

    def _serve(self, key: str) -> None:
        data = (key + "\n").encode("ascii")
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class HostKeyFetchTests(unittest.TestCase):
    def _fetch(self, *, redirect: bool) -> str:
        server = HTTPServer(("127.0.0.1", 0), _Handler)
        server.redirect = redirect
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            provider = RunpodProvider(api_key="test-key")
            with patch(
                "gpu_lease.providers.runpod._hostkey_url",
                lambda pod_id: f"http://127.0.0.1:{port}/hostkey",
            ):
                return provider.ssh_host_public_key("pod-1", timeout_seconds=0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_direct_key_is_accepted(self) -> None:
        self.assertEqual(self._fetch(redirect=False), GOOD_KEY)

    def test_redirects_are_refused(self) -> None:
        # Following a redirect would pin a key from a host that the provider's
        # TLS certificate does not authenticate.
        with self.assertRaises(ProviderError) as caught:
            self._fetch(redirect=True)
        self.assertEqual(caught.exception.kind, ProviderErrorKind.TRANSIENT)
        self.assertNotIn("EvilKey", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
