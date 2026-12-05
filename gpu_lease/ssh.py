"""Strict SSH transport and provider-reported host-key pinning."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from gpu_lease.models import CommandResult, RemoteTransport
from gpu_lease.providers.base import ProviderError, SSHConnection


class SSHError(RuntimeError):
    pass


class SSHTransport(RemoteTransport):
    def __init__(
        self,
        connection: SSHConnection,
        *,
        private_key: Path,
        known_hosts: Path,
        ssh_binary: str = "ssh",
        scp_binary: str = "scp",
    ) -> None:
        if not connection.ready:
            raise SSHError("SSH connection is not ready")
        self.connection = connection
        self.private_key = Path(private_key)
        self.known_hosts = Path(known_hosts)
        self.ssh_binary = ssh_binary
        self.scp_binary = scp_binary

    def _common(self) -> list[str]:
        args = [
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self.known_hosts}",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
        ]
        if self.connection.host_key_alias:
            args.extend(["-o", f"HostKeyAlias={self.connection.host_key_alias}"])
        if self.private_key:
            args.extend(["-i", str(self.private_key)])
        return args

    def _target(self) -> str:
        return f"{self.connection.username}@{self.connection.host}"

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: int = 300,
        input: bytes | None = None,
    ) -> CommandResult:
        command = shlex.join(str(item) for item in argv)
        args = [
            self.ssh_binary,
            *self._common(),
            "-p",
            str(self.connection.port),
            self._target(),
            "--",
            command,
        ]
        return _run(args, timeout=timeout, input=input)

    def run_script(
        self,
        script: str,
        *,
        timeout: int = 300,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        lines = ["set -euo pipefail"]
        for key, value in (env or {}).items():
            if not key.replace("_", "").isalnum() or key[0].isdigit():
                raise ValueError("environment variable names must be shell-safe")
            lines.append(f"export {key}={shlex.quote(str(value))}")
        lines.append(script)
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        args = [
            self.ssh_binary,
            *self._common(),
            "-p",
            str(self.connection.port),
            self._target(),
            "--",
            "bash -s",
        ]
        return _run(args, timeout=timeout, input=payload)

    def upload(self, local_path: str, remote_path: str) -> None:
        args = [
            self.scp_binary,
            *self._scp_common(),
            "-P",
            str(self.connection.port),
            str(local_path),
            f"{self._target()}:{remote_path}",
        ]
        result = _run(args, timeout=300)
        if result.returncode != 0:
            raise SSHError(f"scp upload failed: {(result.stderr or result.stdout)[:800]}")

    def upload_bytes(self, data: bytes, remote_path: str) -> None:
        with tempfile.NamedTemporaryFile(prefix="gpu-lease-", delete=False) as handle:
            handle.write(data)
            local = handle.name
        try:
            self.upload(local, remote_path)
        finally:
            try:
                os.unlink(local)
            except OSError:
                pass

    def download(self, remote_path: str, local_path: str) -> None:
        args = [
            self.scp_binary,
            *self._scp_common(),
            "-P",
            str(self.connection.port),
            f"{self._target()}:{remote_path}",
            str(local_path),
        ]
        result = _run(args, timeout=300)
        if result.returncode != 0:
            raise SSHError(f"scp download failed: {(result.stderr or result.stdout)[:800]}")

    def _scp_common(self) -> list[str]:
        args = [
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self.known_hosts}",
        ]
        if self.connection.host_key_alias:
            args.extend(["-o", f"HostKeyAlias={self.connection.host_key_alias}"])
        if self.private_key:
            args.extend(["-i", str(self.private_key)])
        return args


def ensure_host_key(
    provider: Any,
    connection: SSHConnection,
    *,
    remote_id: str,
    known_hosts: Path,
) -> str:
    """Pin the provider-reported host key under the connection alias.

    This is provider-attested trust, not independent attestation. The key is
    fetched over the provider's authenticated API/console channel and then
    pinned; a later change fails closed.
    """
    alias = connection.host_key_alias or (
        connection.host if connection.port == 22 else f"[{connection.host}]:{connection.port}"
    )
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_alias(known_hosts, alias)
    method = getattr(provider, "ssh_host_public_key", None)
    if method is None:
        if existing is not None:
            return existing
        raise SSHError("provider does not expose a host key for pinning")
    try:
        public_key = str(method(remote_id)).strip()
    except ProviderError as exc:
        raise SSHError(f"host key is not available yet: {exc}") from exc
    parts = public_key.split()
    if len(parts) < 2:
        raise SSHError("provider returned a malformed host key")
    current = f"{parts[0]} {parts[1]}"
    if existing is not None:
        if existing != current:
            raise SSHError("provider host key changed; refusing to trust the new key")
        return existing
    line = f"{alias} {current}\n"
    descriptor = os.open(
        known_hosts,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o600,
    )
    try:
        os.write(descriptor, line.encode("ascii"))
    finally:
        os.close(descriptor)
    return f"{parts[0]} {parts[1]}"


def _read_alias(path: Path, alias: str) -> str | None:
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and fields[0] == alias:
            return f"{fields[1]} {fields[2]}"
    return None


def pinned_host_key(known_hosts: Path, alias: str) -> str | None:
    """Return the pinned ``keytype base64`` pair for an alias, if enrolled.

    Lets a client enroll the same provider-attested key in its own trust store
    without ever taking a key from an SSH handshake.
    """
    return _read_alias(Path(known_hosts), alias)


def _run(
    args: Sequence[str],
    *,
    timeout: int,
    input: bytes | None = None,
) -> CommandResult:
    try:
        completed = subprocess.run(
            list(args),
            input=input,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SSHError(f"remote command timed out after {timeout}s") from exc
    except OSError as exc:
        raise SSHError(f"remote command failed to start: {exc}") from exc
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout.decode("utf-8", "replace"),
        stderr=completed.stderr.decode("utf-8", "replace"),
    )
