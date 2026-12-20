# Telemetry and privacy

GPU Lease keeps a local, structured lifecycle event log for operations,
debugging, and analysis. Nothing is sent off the host. This is an engineering
privacy note, not legal advice.

## What is logged

Each `events` row has `id`, `session_id` (internal UUID or `NULL`), `kind`,
`detail` (short static text), `data` (allowlisted JSON), and `created_at`.

Event kinds cover reservation, launch, adoption, reconciliation, provisioning,
lease renewal, mark-safe, shutdown, storage inventory, deletion, TTL, and stale
claim recovery. Examples: `session_reserved`, `launch_succeeded`,
`launch_failed`, `launch_retry`, `launch_uncertain`, `session_adopted`,
`provisioned`, `provision_failed`, `lease_renewed`, `safe_to_delete_marked`,
`shutdown_requested`, `shutdown_request_repeated`, `shutdown_completed`,
`shutdown_uncertain`, `storage_inventory`, `ttl_shutdown_requested`.

### Data allowlist

Only these keys can be persisted in `data`:

- **Context:** `provider`, `workload`, `gpu_model`, `currency`, `privilege`,
  `state`, `phase`, `outcome`, `command_kind`
- **Cost/timing:** `hourly_rate`, `storage_gb`, `ttl_seconds`,
  `lease_expires_at`, `attempt`, `attempt_limit`, `retry_delay_seconds`,
  `duration_seconds`, `lifetime_seconds`, `session_age_seconds`,
  `launch_seconds`, `provision_seconds`, `shutdown_seconds`
- **Shutdown/storage:** `storage_count`, `deleted_with_pod_count`,
  `independent_deleted_count`, `command_count`, `force`, `safety_ok`,
  `inventory_complete`, `storage_deleted`, `absence_confirmed`, `ready`
- **Failure:** `error_type` (exception class only, never the message) and
  `reason_code`, a bounded label. Client-reported intent labels
  (`owner_request`, `owner_cancel`, `editor_idle_timeout`, `idle_default`,
  `max_session_lifetime`, `pipeline_idle`, `pipeline_provision_failed`,
  `pipeline_setup_needs_attention`, `pipeline_stopped`, `scheduled`, `test`,
  `manual`) record why the client acted. Lease-emitted labels (`ttl`,
  `capacity`, `provision_timeout`, `provider_failure`) mark a backstop the
  client did not request. GPU Lease never
  determines workflow idleness: it records the client's label and does not act
  on it beyond the shutdown. Unknown labels become `other`. See
  [ownership](OWNERSHIP.md).

Enforcement at write time: unknown keys and nested values are dropped; strings
are bounded and must match safe patterns; numbers must be finite and are
rounded; booleans are coerced; unknown reasons become `other`; invalid
`error_type` values become `Exception`.

## Never logged

- free-text `purpose`
- provider resource IDs (`remote_id`)
- hostnames, IPs, ports, SSH aliases, host keys
- usernames, owners, login users, job user names
- `job_root`, `venv`, `python`, or any path
- mark-safe, inventory, or shutdown notes
- workflow/shoot names, image filenames, client content
- provider environment, region, account ref, image name, key name
- credentials, tokens, API keys, secrets
- free-form exception messages or provider response bodies

`detail` is written by the lease as short operational text; never put user
content there.

## Storage and retention

Events live in the SQLite database at `GPU_LEASE_DATABASE_PATH`, normally
`<GPU_LEASE_DATA_ROOT>/gpu-lease.sqlite3`. Read them through
`GET /v1/events?after_id=` or the last 50 events in
`GET /v1/sessions/{id}`. There is no remote export or third-party sink.

`GPU_LEASE_EVENT_RETENTION_DAYS` controls retention (default `180`; `0` keeps
events). The worker prunes older events at most hourly. Pruning deletes event
rows only, not sessions, shutdowns, inventory, or provider evidence. Backups
may retain deleted rows until their own retention expires.

## GDPR assessment

The event log is data-minimized: structured allowlisted data, no free text, no
direct identifiers, no special-category fields, local-only storage, and a
random internal `session_id` instead of a person identifier.

Two caveats matter:

1. **Pseudonymous linkage.** `session_id` links events to the `sessions` row,
   which stores `purpose`, `remote_id`, connection facts, notes, and failure
   reasons. The combined database can be personal data if it serves client
   work. Treat the lease database as potentially personal data.
2. **Free text outside telemetry.** `purpose`, `safe_to_delete_note`,
   `failure_reason`, and shutdown details are operational free text. Keep them
   generic; do not put client names, special-category data, or sensitive notes
   there. The reference manager used to write `studio pipeline: <shoot>`; it
   now writes `studio pipeline`. Existing databases can redact old values:

   ```sql
   UPDATE sessions
   SET purpose = 'studio pipeline'
   WHERE purpose LIKE 'studio pipeline:%';
   ```

The operator is the controller for the local database. For third-party work,
the operator still needs a lawful basis, notices, retention rules, access
control, and any required processor agreements. Provider-side billing and
console records are separate and governed by the provider agreements.

### Access and erasure

Protect the data directory and backups. Erase one session's telemetry after
shutdown:

```sql
DELETE FROM events WHERE session_id = '<session-uuid>';
```

Erasing the full session record also requires deleting dependent command,
shutdown, reservation, and storage-inventory rows, or dropping the database.
Do not delete a live session's rows.

## Analysis examples

Pod lifetime and phase durations:

```sql
SELECT session_id,
       json_extract(data, '$.provider')          AS provider,
       json_extract(data, '$.gpu_model')         AS gpu_model,
       json_extract(data, '$.lifetime_seconds')  AS lifetime_seconds,
       json_extract(data, '$.provision_seconds') AS provision_seconds,
       json_extract(data, '$.shutdown_seconds')  AS shutdown_seconds
FROM events
WHERE kind = 'shutdown_completed'
ORDER BY id DESC;
```

Failures by class:

```sql
SELECT kind,
       json_extract(data, '$.provider')   AS provider,
       json_extract(data, '$.error_type') AS error_type,
       COUNT(*) AS count
FROM events
WHERE kind IN ('launch_failed', 'provision_failed', 'shutdown_uncertain')
GROUP BY kind, provider, error_type
ORDER BY count DESC;
```

Approximate compute cost:

```sql
SELECT session_id,
       json_extract(data, '$.hourly_rate')      AS hourly_rate,
       json_extract(data, '$.currency')         AS currency,
       json_extract(data, '$.lifetime_seconds') AS lifetime_seconds,
       ROUND(json_extract(data, '$.hourly_rate')
             * json_extract(data, '$.lifetime_seconds') / 3600.0, 4) AS estimated_cost
FROM events
WHERE kind = 'shutdown_completed';
```

The provider console remains the authoritative billing record.
