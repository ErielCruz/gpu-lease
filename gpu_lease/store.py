"""SQLite persistence for reservations, sessions, commands, and shutdowns.

The store is deliberately small and explicit. It owns durable intent and claim
fencing; it never performs provider or SSH I/O inside a transaction.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from gpu_lease.models import LaunchCandidate, LaunchIntent

SCHEMA_VERSION = 1
_ACTIVE_RESERVATION_STATES = ("reserved", "create_uncertain", "bound")
_TERMINAL_SHUTDOWN_STATES = ("completed", "cancelled")


class StoreError(RuntimeError):
    pass


class CapacityExceeded(StoreError):
    pass


class IntentConflict(StoreError):
    pass


class StateConflict(StoreError):
    pass


class ClaimLost(StoreError):
    pass


@dataclass(frozen=True)
class CommandClaim:
    command_id: str
    session_id: str
    kind: str
    state: str
    intent_id: str | None
    payload: dict[str, Any]
    claim_token: str
    attempts: int


@dataclass(frozen=True)
class ShutdownClaim:
    shutdown_id: str
    session_id: str
    reason: str
    force: bool
    state: str
    claim_token: str
    attempts: int


class Store:
    def __init__(
        self,
        path: Path,
        *,
        max_sessions: int = 2,
        clock: Any = None,
    ) -> None:
        self.path = Path(path)
        self.max_sessions = max_sessions
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------ setup

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StoreError(
                    f"database schema {version} is newer than supported {SCHEMA_VERSION}"
                )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def now(self) -> str:
        value = self._clock()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat(timespec="seconds")
        return str(value)

    # --------------------------------------------------------------- providers

    def _provider_id(
        self,
        connection: sqlite3.Connection,
        kind: str,
        account_ref: str,
        now: str,
    ) -> str:
        row = connection.execute(
            "SELECT id FROM providers WHERE kind = ? AND account_ref = ?",
            (kind, account_ref),
        ).fetchone()
        if row is not None:
            return row["id"]
        provider_id = str(uuid.uuid4())
        connection.execute(
            "INSERT INTO providers(id, kind, account_ref, created_at) VALUES (?, ?, ?, ?)",
            (provider_id, kind, account_ref, now),
        )
        return provider_id

    # --------------------------------------------------------------- launch

    def reserve_launch(
        self,
        *,
        workload: str,
        purpose: str,
        intent_id: str,
        candidates: Sequence[LaunchCandidate],
        ttl_seconds: int,
        volume_gb: int,
        request_meta: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> LaunchIntent:
        if not candidates:
            raise ValueError("at least one launch candidate is required")
        try:
            canonical = str(uuid.UUID(intent_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("intent_id must be a canonical UUID") from exc
        if canonical != intent_id:
            raise ValueError("intent_id must be a canonical UUID")
        if not purpose.strip():
            raise ValueError("purpose must not be empty")
        if ttl_seconds < 60:
            raise ValueError("ttl_seconds must be at least 60")
        if volume_gb < 1:
            raise ValueError("volume_gb must be positive")

        timestamp = now or self.now()
        first = candidates[0]
        payload = {
            "workload": workload,
            "purpose": purpose,
            "ttl_seconds": ttl_seconds,
            "volume_gb": volume_gb,
            "request": dict(request_meta or {}),
            "candidates": [candidate.to_dict() for candidate in candidates],
        }
        payload_json = _dump(payload)

        with self._transaction() as connection:
            existing = connection.execute(
                """SELECT s.id, r.id AS reservation_id, c.id AS command_id, c.payload
                   FROM reservations r
                   JOIN sessions s ON s.id = r.session_id
                   JOIN commands c ON c.intent_id = r.intent_id
                   WHERE r.intent_id = ?""",
                (intent_id,),
            ).fetchone()
            if existing is not None:
                if existing["payload"] != payload_json:
                    raise IntentConflict("launch intent was reused with different data")
                return LaunchIntent(
                    session_id=existing["id"],
                    reservation_id=existing["reservation_id"],
                    command_id=existing["command_id"],
                    intent_id=intent_id,
                    created=False,
                )

            active = connection.execute(
                f"""SELECT COUNT(*) FROM reservations
                    WHERE state IN ({','.join('?' for _ in _ACTIVE_RESERVATION_STATES)})""",
                _ACTIVE_RESERVATION_STATES,
            ).fetchone()[0]
            if active >= self.max_sessions:
                raise CapacityExceeded(
                    f"GPU Lease already holds {active} of {self.max_sessions} sessions"
                )

            provider_id = self._provider_id(
                connection, first.provider_kind, first.account_ref, timestamp
            )
            session_id = str(uuid.uuid4())
            reservation_id = str(uuid.uuid4())
            command_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO sessions(
                       id, provider_id, workload, purpose, state, created_at,
                       updated_at, storage_size_gb, ttl_seconds
                   ) VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?, ?)""",
                (
                    session_id,
                    provider_id,
                    workload,
                    purpose,
                    timestamp,
                    timestamp,
                    volume_gb,
                    ttl_seconds,
                ),
            )
            connection.execute(
                """INSERT INTO commands(
                       id, session_id, kind, payload, state, next_at,
                       created_at, updated_at, intent_id
                   ) VALUES (?, ?, 'launch', ?, 'pending', ?, ?, ?, ?)""",
                (
                    command_id,
                    session_id,
                    payload_json,
                    timestamp,
                    timestamp,
                    timestamp,
                    intent_id,
                ),
            )
            connection.execute(
                """INSERT INTO reservations(
                       id, session_id, intent_id, state, created_at, updated_at
                   ) VALUES (?, ?, ?, 'reserved', ?, ?)""",
                (reservation_id, session_id, intent_id, timestamp, timestamp),
            )
        return LaunchIntent(
            session_id=session_id,
            reservation_id=reservation_id,
            command_id=command_id,
            intent_id=intent_id,
            created=True,
        )

    # --------------------------------------------------------------- commands

    def claim_command(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 120,
        kinds: Sequence[str] = ("launch", "provision"),
        now: str | None = None,
    ) -> CommandClaim | None:
        if not kinds:
            return None
        timestamp = now or self.now()
        deadline = _after(timestamp, lease_seconds)
        placeholders = ",".join("?" for _ in kinds)
        with self._transaction() as connection:
            row = connection.execute(
                f"""SELECT * FROM commands
                    WHERE kind IN ({placeholders})
                      AND (state IN ('pending','reconciliation_required')
                           OR (state = 'claimed' AND claim_until < ?))
                      AND next_at <= ?
                    ORDER BY next_at, created_at
                    LIMIT 1""",
                (*kinds, timestamp, timestamp),
            ).fetchone()
            if row is None:
                return None
            token = str(uuid.uuid4())
            connection.execute(
                """UPDATE commands
                   SET state = 'claimed', claim_owner = ?, claim_token = ?,
                       claim_until = ?, attempts = attempts + 1, updated_at = ?
                   WHERE id = ?""",
                (worker_id, token, deadline, timestamp, row["id"]),
            )
            return CommandClaim(
                command_id=row["id"],
                session_id=row["session_id"],
                kind=row["kind"],
                state=row["state"],
                intent_id=row["intent_id"],
                payload=json.loads(row["payload"]),
                claim_token=token,
                attempts=int(row["attempts"]) + 1,
            )

    def finish_command(
        self,
        command_id: str,
        claim_token: str,
        *,
        outcome: str,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
        next_at: str | None = None,
        now: str | None = None,
    ) -> None:
        if outcome not in {"pending", "succeeded", "failed", "reconciliation_required"}:
            raise ValueError("invalid command outcome")
        timestamp = now or self.now()
        state = "pending" if outcome == "pending" else outcome
        if outcome == "reconciliation_required":
            state = "reconciliation_required"
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE commands
                   SET state = ?, result = ?, last_error = ?, next_at = ?,
                       updated_at = ?, claim_owner = NULL, claim_token = NULL,
                       claim_until = NULL
                   WHERE id = ? AND state = 'claimed' AND claim_token = ?""",
                (
                    state,
                    _dump(result) if result is not None else None,
                    error,
                    next_at or timestamp,
                    timestamp,
                    command_id,
                    claim_token,
                ),
            )
            if cursor.rowcount != 1:
                raise ClaimLost("command claim was lost")

    def update_command_payload(
        self,
        command_id: str,
        claim_token: str,
        payload: Mapping[str, Any],
        *,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE commands SET payload = ?, updated_at = ?
                   WHERE id = ? AND state = 'claimed' AND claim_token = ?""",
                (_dump(payload), timestamp, command_id, claim_token),
            )
            if cursor.rowcount != 1:
                raise ClaimLost("command claim was lost")

    def enqueue_command(
        self,
        *,
        session_id: str,
        kind: str,
        payload: Mapping[str, Any],
        now: str | None = None,
        next_at: str | None = None,
    ) -> str:
        timestamp = now or self.now()
        with self._transaction() as connection:
            existing = connection.execute(
                """SELECT id FROM commands
                   WHERE session_id = ? AND kind = ?
                     AND state IN ('pending','claimed','reconciliation_required')
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id, kind),
            ).fetchone()
            if existing is not None:
                return existing["id"]
            command_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO commands(
                       id, session_id, kind, payload, state, next_at,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    command_id,
                    session_id,
                    kind,
                    _dump(payload),
                    next_at or timestamp,
                    timestamp,
                    timestamp,
                ),
            )
        return command_id

    def set_command_state(
        self,
        command_id: str,
        state: str,
        *,
        error: str | None = None,
        now: str | None = None,
    ) -> None:
        if state not in {"pending", "succeeded", "failed", "cancelled"}:
            raise ValueError("invalid command state")
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                """UPDATE commands
                   SET state = ?, last_error = ?, updated_at = ?,
                       claim_owner = NULL, claim_token = NULL, claim_until = NULL
                   WHERE id = ?""",
                (state, error, timestamp, command_id),
            )

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM commands WHERE id = ?", (command_id,)
            ).fetchone()
            return _row(row) if row is not None else None

    def get_latest_command(self, session_id: str, kind: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM commands WHERE session_id = ? AND kind = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id, kind),
            ).fetchone()
            return _row(row) if row is not None else None

    def requeue_reconciliation(
        self,
        command_id: str,
        *,
        next_at: str,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE commands
                   SET state = 'pending', next_at = ?, updated_at = ?,
                       claim_owner = NULL, claim_token = NULL, claim_until = NULL
                   WHERE id = ? AND state = 'reconciliation_required'""",
                (next_at, timestamp, command_id),
            )
            if cursor.rowcount != 1:
                raise StateConflict("command is not awaiting reconciliation")

    # --------------------------------------------------------------- sessions

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT s.*, p.kind AS provider_kind, p.account_ref
                   FROM sessions s JOIN providers p ON p.id = s.provider_id
                   WHERE s.id = ?""",
                (session_id,),
            ).fetchone()
            return _row(row) if row is not None else None

    def list_sessions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT s.*, p.kind AS provider_kind, p.account_ref
                   FROM sessions s JOIN providers p ON p.id = s.provider_id
                   ORDER BY s.created_at DESC LIMIT ?""",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return [_row(row) for row in rows]

    def rebind_session_provider(
        self,
        session_id: str,
        *,
        provider_kind: str,
        account_ref: str,
        storage_size_gb: int | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT remote_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateConflict("session does not exist")
            if session["remote_id"] is not None:
                raise StateConflict("cannot change provider after remote binding")
            provider_id = self._provider_id(
                connection, provider_kind, account_ref, timestamp
            )
            connection.execute(
                """UPDATE sessions
                   SET provider_id = ?, storage_size_gb = COALESCE(?, storage_size_gb),
                       updated_at = ?
                   WHERE id = ?""",
                (provider_id, storage_size_gb, timestamp, session_id),
            )

    def bind_session(
        self,
        session_id: str,
        *,
        remote_id: str,
        hourly_rate: float | None,
        currency: str | None,
        storage_size_gb: int,
        state: str = "starting",
        connection_info: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT remote_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateConflict("session does not exist")
            if session["remote_id"] is not None:
                raise StateConflict("session is already bound to a remote resource")
            reservation = connection.execute(
                "SELECT state FROM reservations WHERE session_id = ?", (session_id,)
            ).fetchone()
            if reservation is None or reservation["state"] not in {
                "reserved",
                "create_uncertain",
            }:
                raise StateConflict("reservation is not available for binding")
            cursor = connection.execute(
                """UPDATE sessions
                   SET remote_id = ?, state = ?, hourly_rate = ?, currency = ?,
                       storage_size_gb = ?, connection_json = ?, updated_at = ?
                   WHERE id = ? AND remote_id IS NULL""",
                (
                    remote_id,
                    state,
                    hourly_rate,
                    currency,
                    storage_size_gb,
                    _dump(connection_info) if connection_info is not None else None,
                    timestamp,
                    session_id,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflict("session is already bound to a remote resource")
            connection.execute(
                """UPDATE reservations SET state = 'bound', updated_at = ?
                   WHERE session_id = ? AND state IN ('reserved','create_uncertain')""",
                (timestamp, session_id),
            )

    def set_session_state(
        self,
        session_id: str,
        state: str,
        *,
        connection_info: Mapping[str, Any] | None = None,
        failure_reason: str | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection_db:
            cursor = connection_db.execute(
                """UPDATE sessions
                   SET state = ?, connection_json = COALESCE(?, connection_json),
                       failure_reason = COALESCE(?, failure_reason), updated_at = ?
                   WHERE id = ?""",
                (
                    state,
                    _dump(connection_info) if connection_info is not None else None,
                    failure_reason,
                    timestamp,
                    session_id,
                ),
            )
            if cursor.rowcount != 1:
                raise StateConflict("session does not exist")

    def mark_session_needs_attention(
        self, session_id: str, reason: str, *, now: str | None = None
    ) -> bool:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE sessions
                   SET state = 'needs_attention', failure_reason = ?, updated_at = ?
                   WHERE id = ? AND state = 'starting'
                     AND NOT EXISTS (
                         SELECT 1 FROM shutdowns d
                         WHERE d.session_id = sessions.id
                           AND d.state NOT IN ('completed','cancelled')
                     )""",
                (reason[:1000], timestamp, session_id),
            )
            return cursor.rowcount == 1

    def reset_session_to_starting(self, session_id: str, *, now: str | None = None) -> bool:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE sessions SET state = 'starting', failure_reason = NULL,
                       updated_at = ?
                   WHERE id = ? AND remote_id IS NOT NULL
                     AND state IN ('needs_attention','starting')
                     AND NOT EXISTS (
                         SELECT 1 FROM shutdowns d
                         WHERE d.session_id = sessions.id
                           AND d.state NOT IN ('completed','cancelled')
                     )""",
                (timestamp, session_id),
            )
            return cursor.rowcount == 1

    def set_session_running(
        self,
        session_id: str,
        *,
        connection_info: Mapping[str, Any],
        now: str | None = None,
    ) -> bool:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE sessions
                   SET state = 'running', connection_json = ?, updated_at = ?
                   WHERE id = ? AND state = 'starting'
                     AND NOT EXISTS (
                         SELECT 1 FROM shutdowns d
                         WHERE d.session_id = sessions.id
                           AND d.state NOT IN ('completed','cancelled')
                     )""",
                (_dump(connection_info), timestamp, session_id),
            )
            return cursor.rowcount == 1

    def mark_create_uncertain(
        self, session_id: str, *, reason: str, now: str | None = None
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                """UPDATE sessions SET state = 'create_uncertain',
                       failure_reason = ?, updated_at = ?
                   WHERE id = ? AND state IN ('reserved','creating')""",
                (reason[:1000], timestamp, session_id),
            )
            connection.execute(
                """UPDATE reservations SET state = 'create_uncertain', updated_at = ?
                   WHERE session_id = ? AND state IN ('reserved','create_uncertain')""",
                (timestamp, session_id),
            )

    def mark_safe_to_delete(
        self, session_id: str, note: str, *, now: str | None = None
    ) -> bool:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE sessions
                   SET safe_to_delete_at = ?, safe_to_delete_note = ?, updated_at = ?
                   WHERE id = ? AND safe_to_delete_at IS NULL
                     AND (
                       state = 'running'
                       OR (state = 'stopping' AND EXISTS (
                           SELECT 1 FROM shutdowns d
                           WHERE d.session_id = sessions.id
                             AND d.state IN ('pending','collecting','awaiting_safety')
                       ))
                     )""",
                (timestamp, note[:1000], timestamp, session_id),
            )
            return cursor.rowcount == 1

    def mark_session_deleted(self, session_id: str, *, now: str | None = None) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                "UPDATE sessions SET state = 'deleted', updated_at = ? WHERE id = ?",
                (timestamp, session_id),
            )

    def abandon_session(self, session_id: str, *, now: str | None = None) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT remote_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateConflict("session does not exist")
            if session["remote_id"] is not None:
                raise StateConflict("cannot abandon a session with a remote resource")
            active = connection.execute(
                """SELECT 1 FROM shutdowns WHERE session_id = ?
                   AND state NOT IN ('completed','cancelled') LIMIT 1""",
                (session_id,),
            ).fetchone()
            if active is not None:
                raise StateConflict("cannot abandon while shutdown is active")
            launch = connection.execute(
                """SELECT state, payload FROM commands
                   WHERE session_id = ? AND kind = 'launch'
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
            if launch is not None:
                payload = json.loads(launch["payload"])
                if launch["state"] == "claimed" or payload.get("create_attempted"):
                    raise StateConflict(
                        "launch may be in flight; use reconcile or shutdown instead of abandon"
                    )
            self._cancel_commands(connection, session_id, timestamp)
            connection.execute(
                """UPDATE sessions SET state = 'failed', failure_reason = 'abandoned',
                       updated_at = ? WHERE id = ?""",
                (timestamp, session_id),
            )
            self._release_reservation(connection, session_id, timestamp)

    @staticmethod
    def _cancel_commands(
        connection: sqlite3.Connection, session_id: str, timestamp: str
    ) -> None:
        connection.execute(
            """UPDATE commands
               SET state = 'cancelled', updated_at = ?,
                   claim_owner = NULL, claim_token = NULL, claim_until = NULL
               WHERE session_id = ?
                 AND state IN ('pending','claimed','reconciliation_required')""",
            (timestamp, session_id),
        )

    def get_launch_payload(self, intent_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM commands WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            return json.loads(row["payload"]) if row is not None else None

    def get_launch_intent(self, intent_id: str) -> LaunchIntent | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT s.id, r.id AS reservation_id, c.id AS command_id
                   FROM reservations r
                   JOIN sessions s ON s.id = r.session_id
                   JOIN commands c ON c.intent_id = r.intent_id
                   WHERE r.intent_id = ?""",
                (intent_id,),
            ).fetchone()
            if row is None:
                return None
            return LaunchIntent(
                session_id=row["id"],
                reservation_id=row["reservation_id"],
                command_id=row["command_id"],
                intent_id=intent_id,
                created=False,
            )

    def list_workable_shutdowns(self, *, limit: int = 1) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM shutdowns
                   WHERE state NOT IN ('completed','cancelled','cleanup_uncertain')
                   ORDER BY created_at LIMIT ?""",
                (max(1, min(limit, 100)),),
            ).fetchall()
            return [_row(row) for row in rows]

    def release_orphan_launch(
        self, session_id: str, *, note: str, now: str | None = None
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT remote_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateConflict("session does not exist")
            if session["remote_id"] is not None:
                raise StateConflict("session has a remote resource")
            self._cancel_commands(connection, session_id, timestamp)
            connection.execute(
                """UPDATE sessions SET state = 'failed', failure_reason = ?,
                       updated_at = ? WHERE id = ?""",
                (note[:1000], timestamp, session_id),
            )
            self._release_reservation(connection, session_id, timestamp)

    def resolve_cleanup(
        self,
        shutdown_id: str,
        *,
        release: bool,
        detail: str,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT session_id, state FROM shutdowns WHERE id = ?", (shutdown_id,)
            ).fetchone()
            if row is None:
                raise StateConflict("shutdown does not exist")
            if row["state"] != "cleanup_uncertain":
                raise StateConflict("shutdown is not cleanup_uncertain")
            if not release:
                connection.execute(
                    "UPDATE shutdowns SET detail = ?, updated_at = ? WHERE id = ?",
                    (detail[:1000], timestamp, shutdown_id),
                )
                return
            connection.execute(
                """UPDATE shutdowns SET state = 'completed', detail = ?,
                       completed_at = ?, updated_at = ? WHERE id = ?""",
                (detail[:1000], timestamp, timestamp, shutdown_id),
            )
            connection.execute(
                "UPDATE sessions SET state = 'deleted', updated_at = ? WHERE id = ?",
                (timestamp, row["session_id"]),
            )
            self._release_reservation(connection, row["session_id"], timestamp)

    def release_reservation(self, session_id: str, *, now: str | None = None) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            self._release_reservation(connection, session_id, timestamp)

    @staticmethod
    def _release_reservation(
        connection: sqlite3.Connection, session_id: str, timestamp: str
    ) -> None:
        connection.execute(
            """UPDATE reservations
               SET state = 'released', released_at = ?, updated_at = ?
               WHERE session_id = ? AND state != 'released'""",
            (timestamp, timestamp, session_id),
        )

    def expire_ttl(self, *, now: str | None = None) -> list[str]:
        timestamp = now or self.now()
        created: list[str] = []
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT s.id, s.created_at, s.ttl_seconds FROM sessions s
                   WHERE s.state IN ('starting','running','needs_attention')
                     AND s.remote_id IS NOT NULL
                     AND s.ttl_seconds > 0
                     AND NOT EXISTS (
                         SELECT 1 FROM shutdowns d
                         WHERE d.session_id = s.id
                           AND d.state NOT IN ('completed','cancelled')
                     )"""
            ).fetchall()
        for row in rows:
            deadline = _parse(row["created_at"]) + timedelta(seconds=int(row["ttl_seconds"]))
            if deadline <= _parse(timestamp):
                try:
                    created.append(
                        self.request_shutdown(
                            row["id"], reason="ttl", force=False, forced_by=None, now=timestamp
                        )
                    )
                except StateConflict:
                    continue
        return created

    # --------------------------------------------------------------- shutdowns

    def request_shutdown(
        self,
        session_id: str,
        *,
        reason: str,
        force: bool,
        forced_by: str | None,
        now: str | None = None,
    ) -> str:
        if not reason.strip():
            raise ValueError("shutdown reason must not be empty")
        timestamp = now or self.now()
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT remote_id, state FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise StateConflict("session does not exist")
            if session["state"] == "deleted":
                raise StateConflict("session is already deleted")
            if session["remote_id"] is None:
                raise StateConflict("session has no remote resource")
            existing = connection.execute(
                """SELECT id, state FROM shutdowns WHERE session_id = ?
                   AND state NOT IN ('completed','cancelled') LIMIT 1""",
                (session_id,),
            ).fetchone()
            if existing is not None:
                if force and existing["state"] in {"pending", "collecting", "awaiting_safety"}:
                    connection.execute(
                        """UPDATE shutdowns SET force = 1, forced_by = ?, updated_at = ?
                           WHERE id = ?""",
                        (forced_by, timestamp, existing["id"]),
                    )
                return existing["id"]
            shutdown_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO shutdowns(
                       id, session_id, reason, force, forced_by, state,
                       previous_state, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    shutdown_id,
                    session_id,
                    reason[:200],
                    1 if force else 0,
                    forced_by,
                    session["state"],
                    timestamp,
                    timestamp,
                ),
            )
            self._cancel_commands(connection, session_id, timestamp)
            connection.execute(
                "UPDATE sessions SET state = 'stopping', updated_at = ? WHERE id = ?",
                (timestamp, session_id),
            )
            return shutdown_id

    def get_shutdown(self, shutdown_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM shutdowns WHERE id = ?", (shutdown_id,)
            ).fetchone()
            return _row(row) if row is not None else None

    def get_shutdown_for_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM shutdowns WHERE session_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
            return _row(row) if row is not None else None

    def get_active_shutdown_for_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM shutdowns WHERE session_id = ?
                   AND state NOT IN ('completed','cancelled')
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
            return _row(row) if row is not None else None

    def list_active_shutdowns(self, *, limit: int = 1) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT * FROM shutdowns
                   WHERE state NOT IN ('completed','cancelled')
                   ORDER BY created_at LIMIT ?""",
                (max(1, min(limit, 100)),),
            ).fetchall()
            return [_row(row) for row in rows]

    def claim_shutdown(
        self,
        shutdown_id: str,
        worker_id: str,
        *,
        lease_seconds: int = 120,
        now: str | None = None,
    ) -> ShutdownClaim | None:
        timestamp = now or self.now()
        deadline = _after(timestamp, lease_seconds)
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT * FROM shutdowns WHERE id = ?
                   AND state NOT IN ('completed','cancelled','cleanup_uncertain')
                   AND (claim_until IS NULL OR claim_until < ?)""",
                (shutdown_id, timestamp),
            ).fetchone()
            if row is None:
                return None
            token = str(uuid.uuid4())
            connection.execute(
                """UPDATE shutdowns
                   SET claim_owner = ?, claim_token = ?, claim_until = ?,
                       attempts = attempts + 1, updated_at = ?
                   WHERE id = ?""",
                (worker_id, token, deadline, timestamp, shutdown_id),
            )
            return ShutdownClaim(
                shutdown_id=row["id"],
                session_id=row["session_id"],
                reason=row["reason"],
                force=bool(row["force"]),
                state=row["state"],
                claim_token=token,
                attempts=int(row["attempts"]) + 1,
            )

    def release_shutdown_claim(
        self,
        shutdown_id: str,
        claim_token: str,
        *,
        state: str | None = None,
        detail: str | None = None,
        next_at: str | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE shutdowns
                   SET state = COALESCE(?, state), detail = COALESCE(?, detail),
                       claim_owner = NULL, claim_token = NULL, claim_until = NULL,
                       updated_at = ?
                   WHERE id = ? AND claim_token = ?""",
                (state, detail, timestamp, shutdown_id, claim_token),
            )
            if cursor.rowcount != 1:
                raise ClaimLost("shutdown claim was lost")

    def set_shutdown_state(
        self,
        shutdown_id: str,
        claim_token: str,
        state: str,
        *,
        detail: str | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE shutdowns
                   SET state = ?, detail = COALESCE(?, detail), updated_at = ?
                   WHERE id = ? AND claim_token = ?""",
                (state, detail, timestamp, shutdown_id, claim_token),
            )
            if cursor.rowcount != 1:
                raise ClaimLost("shutdown claim was lost")

    def complete_shutdown(
        self, shutdown_id: str, claim_token: str, *, now: str | None = None
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT session_id FROM shutdowns WHERE id = ?", (shutdown_id,)
            ).fetchone()
            if row is None:
                raise StateConflict("shutdown does not exist")
            cursor = connection.execute(
                """UPDATE shutdowns
                   SET state = 'completed', completed_at = ?, updated_at = ?,
                       claim_owner = NULL, claim_token = NULL, claim_until = NULL
                   WHERE id = ? AND claim_token = ?""",
                (timestamp, timestamp, shutdown_id, claim_token),
            )
            if cursor.rowcount != 1:
                raise ClaimLost("shutdown claim was lost")
            connection.execute(
                "UPDATE sessions SET state = 'deleted', updated_at = ? WHERE id = ?",
                (timestamp, row["session_id"]),
            )
            self._release_reservation(connection, row["session_id"], timestamp)

    def cancel_shutdown(
        self, shutdown_id: str, *, detail: str, now: str | None = None
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT session_id, state, previous_state FROM shutdowns WHERE id = ?",
                (shutdown_id,),
            ).fetchone()
            if row is None:
                raise StateConflict("shutdown does not exist")
            if row["state"] == "completed":
                raise StateConflict("shutdown is already completed")
            if row["state"] == "cancelled":
                return
            if row["state"] in {"deleting", "cleanup_uncertain"}:
                raise StateConflict("cannot cancel after deletion started")
            connection.execute(
                """UPDATE shutdowns SET state = 'cancelled', detail = ?,
                       completed_at = ?, updated_at = ?,
                       claim_owner = NULL, claim_token = NULL, claim_until = NULL
                   WHERE id = ?""",
                (detail[:1000], timestamp, timestamp, shutdown_id),
            )
            connection.execute(
                "UPDATE sessions SET state = ?, updated_at = ? WHERE id = ?",
                (row["previous_state"] or "running", timestamp, row["session_id"]),
            )

    def mark_cleanup_uncertain(
        self,
        shutdown_id: str,
        detail: str,
        *,
        claim_token: str | None = None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            if claim_token is None:
                connection.execute(
                    """UPDATE shutdowns SET state = 'cleanup_uncertain', detail = ?,
                           updated_at = ?
                       WHERE id = ? AND state NOT IN ('completed','cancelled')""",
                    (detail[:1000], timestamp, shutdown_id),
                )
            else:
                connection.execute(
                    """UPDATE shutdowns SET state = 'cleanup_uncertain', detail = ?,
                           updated_at = ?
                       WHERE id = ? AND claim_token = ?
                         AND state NOT IN ('completed','cancelled')""",
                    (detail[:1000], timestamp, shutdown_id, claim_token),
                )

    # --------------------------------------------------------------- inventory

    def persist_inventory(
        self,
        shutdown_id: str,
        *,
        resources: Sequence[Mapping[str, Any]],
        complete: bool,
        expected: int | None,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM shutdown_storage WHERE shutdown_id = ?", (shutdown_id,)
            )
            for resource in resources:
                connection.execute(
                    """INSERT INTO shutdown_storage(
                           shutdown_id, storage_id, kind, size_gb,
                           attached_resource_ids, shared, deleted_with_pod,
                           billing_note, inventory_complete, inventory_note,
                           deletion_state, evidence
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL)""",
                    (
                        shutdown_id,
                        str(resource["storage_id"]),
                        str(resource["kind"]),
                        resource.get("size_gb"),
                        _dump(resource.get("attached_resource_ids", [])),
                        1 if resource.get("shared") else 0,
                        1 if resource.get("deleted_with_pod") else 0,
                        str(resource.get("billing_note") or ""),
                        1 if resource.get("inventory_complete", True) else 0,
                        resource.get("inventory_note"),
                    ),
                )
            connection.execute(
                """UPDATE shutdowns
                   SET inventory_complete = ?, inventory_expected = ?,
                       inventory_captured_at = ?, updated_at = ?
                   WHERE id = ?""",
                (1 if complete else 0, expected, timestamp, timestamp, shutdown_id),
            )

    def get_inventory(self, shutdown_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM shutdown_storage WHERE shutdown_id = ? ORDER BY storage_id",
                (shutdown_id,),
            ).fetchall()
            return [_row(row) for row in rows]

    def set_storage_state(
        self,
        shutdown_id: str,
        storage_id: str,
        *,
        state: str,
        evidence: str,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                """UPDATE shutdown_storage SET deletion_state = ?, evidence = ?
                   WHERE shutdown_id = ? AND storage_id = ?""",
                (state, evidence[:1000], shutdown_id, storage_id),
            )

    # --------------------------------------------------------------- events

    def add_event(
        self,
        *,
        session_id: str | None,
        kind: str,
        detail: str,
        now: str | None = None,
    ) -> None:
        timestamp = now or self.now()
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO events(session_id, kind, detail, created_at) VALUES (?, ?, ?, ?)",
                (session_id, kind[:80], detail[:2000], timestamp),
            )

    def list_events(
        self, *, session_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            if session_id is None:
                rows = connection.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                    (max(1, min(limit, 1000)),),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM events WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, max(1, min(limit, 1000))),
                ).fetchall()
            return [_row(row) for row in rows]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS providers (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('openrelay','runpod','hyperstack')),
    account_ref TEXT NOT NULL DEFAULT 'default',
    created_at TEXT NOT NULL,
    UNIQUE (kind, account_ref)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL REFERENCES providers(id),
    remote_id TEXT,
    workload TEXT NOT NULL,
    purpose TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'reserved','creating','create_uncertain','starting','running',
        'stopping','unreachable','interrupted','failed','deleted','needs_attention'
    )),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    hourly_rate REAL CHECK (hourly_rate IS NULL OR hourly_rate >= 0),
    currency TEXT,
    storage_size_gb INTEGER CHECK (storage_size_gb IS NULL OR storage_size_gb > 0),
    ttl_seconds INTEGER NOT NULL DEFAULT 0 CHECK (ttl_seconds >= 0),
    connection_json TEXT,
    failure_reason TEXT,
    safe_to_delete_at TEXT,
    safe_to_delete_note TEXT,
    UNIQUE (provider_id, remote_id)
);
CREATE INDEX IF NOT EXISTS sessions_state_idx ON sessions(state);
CREATE INDEX IF NOT EXISTS sessions_created_idx ON sessions(created_at);

CREATE TABLE IF NOT EXISTS reservations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    intent_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('reserved','create_uncertain','bound','released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    released_at TEXT
);
CREATE INDEX IF NOT EXISTS reservations_active_idx ON reservations(state);

CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'pending','claimed','reconciliation_required','succeeded','failed','cancelled'
    )),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_owner TEXT,
    claim_token TEXT,
    claim_until TEXT,
    next_at TEXT NOT NULL,
    result TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    intent_id TEXT UNIQUE,
    CHECK (
        (state = 'claimed' AND claim_owner IS NOT NULL
         AND claim_token IS NOT NULL AND claim_until IS NOT NULL)
        OR
        (state <> 'claimed' AND claim_owner IS NULL
         AND claim_token IS NULL AND claim_until IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS commands_claim_idx ON commands(state, next_at, created_at);

CREATE TABLE IF NOT EXISTS shutdowns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    reason TEXT NOT NULL,
    force INTEGER NOT NULL DEFAULT 0 CHECK (force IN (0,1)),
    forced_by TEXT,
    state TEXT NOT NULL CHECK (state IN (
        'pending','collecting','awaiting_safety','deleting',
        'cleanup_uncertain','completed','cancelled'
    )),
    previous_state TEXT,
    detail TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_owner TEXT,
    claim_token TEXT,
    claim_until TEXT,
    inventory_complete INTEGER NOT NULL DEFAULT 0 CHECK (inventory_complete IN (0,1)),
    inventory_expected INTEGER,
    inventory_captured_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS shutdown_active_one
    ON shutdowns(session_id)
    WHERE state NOT IN ('completed','cancelled');
CREATE INDEX IF NOT EXISTS shutdowns_state_idx ON shutdowns(state, created_at);

CREATE TABLE IF NOT EXISTS shutdown_storage (
    shutdown_id TEXT NOT NULL REFERENCES shutdowns(id),
    storage_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    size_gb INTEGER,
    attached_resource_ids TEXT NOT NULL,
    shared INTEGER NOT NULL CHECK (shared IN (0,1)),
    deleted_with_pod INTEGER NOT NULL CHECK (deleted_with_pod IN (0,1)),
    billing_note TEXT NOT NULL,
    inventory_complete INTEGER NOT NULL CHECK (inventory_complete IN (0,1)),
    inventory_note TEXT,
    deletion_state TEXT NOT NULL DEFAULT 'pending',
    evidence TEXT,
    PRIMARY KEY (shutdown_id, storage_id)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_session_idx ON events(session_id, id);
"""


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _after(value: str, seconds: int) -> str:
    return (_parse(value) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
