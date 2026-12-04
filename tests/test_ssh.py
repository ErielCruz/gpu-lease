from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gpu_lease.providers.base import SSHConnection
from gpu_lease.ssh import SSHError, ensure_host_key


class Provider:
    def __init__(self, key: str) -> None:
        self.key = key

    def ssh_host_public_key(self, pod_id: str, *, timeout_seconds: float = 90.0) -> str:
        return self.key


class HostKeyTests(unittest.TestCase):
    def test_no_alias_uses_host_or_bracketed_host_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            known = Path(tmp) / "known_hosts"
            connection = SSHConnection(
                host="203.0.113.10",
                port=2222,
                username="ubuntu",
                ready=True,
                host_key_alias=None,
            )
            ensure_host_key(
                Provider("ssh-ed25519 AAAAFIRST"),
                connection,
                remote_id="vm-1",
                known_hosts=known,
            )
            self.assertIn("[203.0.113.10]:2222 ssh-ed25519", known.read_text())

    def test_pins_and_fails_closed_on_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            known = Path(tmp) / "known_hosts"
            connection = SSHConnection(
                host="203.0.113.10",
                port=22,
                username="ubuntu",
                ready=True,
                host_key_alias="hyperstack-vm-1",
            )
            first = ensure_host_key(
                Provider("ssh-ed25519 AAAAFIRST"),
                connection,
                remote_id="vm-1",
                known_hosts=known,
            )
            self.assertTrue(first.startswith("ssh-ed25519"))
            same = ensure_host_key(
                Provider("ssh-ed25519 AAAAFIRST"),
                connection,
                remote_id="vm-1",
                known_hosts=known,
            )
            self.assertEqual(first, same)
            with self.assertRaises(SSHError):
                ensure_host_key(
                    Provider("ssh-ed25519 AAAASECOND"),
                    connection,
                    remote_id="vm-1",
                    known_hosts=known,
                )


if __name__ == "__main__":
    unittest.main()
