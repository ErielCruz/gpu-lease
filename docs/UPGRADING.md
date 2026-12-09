# Upgrading

GPU Lease stores its state in SQLite. Schema migrations run automatically when
the service starts and are forward-only.

Before an upgrade:

1. Stop the worker and API.
2. Back up the database (`GPU_LEASE_DATABASE_PATH`) and the known-hosts file.
3. Review the release notes or ADRs for breaking contract changes.
4. Upgrade GPU Lease before upgrading a client that uses a new workload name or
   fact shape.

After an upgrade, check:

```sh
curl -fsS http://127.0.0.1:8090/healthz
```

The response includes the current schema version. A newer database is refused
by an older service, so downgrading requires restoring the backup.

## Database schema V1

V1 is the first released database schema. It includes
`sessions.ttl_started_at`, the `events.data` JSON column, and the event indexes.
A fresh database is created at schema 1. A database with a newer schema is
refused, so downgrading requires restoring the backup.

Pre-V1 databases are not migrated. Before upgrading a pre-V1 installation:

1. Back up the database (`GPU_LEASE_DATABASE_PATH`) and known-hosts file.
2. If the existing schema already matches V1 (for example an acceptance
   database created after these columns existed), baseline it once:

   ```sh
   sqlite3 "$GPU_LEASE_DATABASE_PATH" "PRAGMA user_version = 1;"
   ```

3. Otherwise, export anything you need and start a fresh database. The service
   recreates the V1 schema on startup.

Do not baseline a database that is missing V1 columns or indexes; reinitialize
or restore a V1 backup instead.

Event retention is controlled by `GPU_LEASE_EVENT_RETENTION_DAYS` (default
`180`; `0` keeps events indefinitely). See [telemetry](TELEMETRY.md).

## Workload rename — `gpu-base`

The built-in workload is now `gpu-base`. The old `studio-gpu` name is not
accepted; there is no alias. The layout facts and `layout_version: 1` are
unchanged.

Update clients and scripts that pass `--workload studio-gpu` or call
`?workload=studio-gpu`. The default layout is now `/srv/gpu/jobs` and
`/srv/gpu/venv`; clients should consume the published `job_root`, `venv`, and
`python` facts rather than hardcoding paths.

The workload configuration names are:

- `GPU_LEASE_BASE_JOB_USER`
- `GPU_LEASE_BASE_JOB_ROOT`
- `GPU_LEASE_BASE_VENV`
- `GPU_LEASE_BASE_VOLUME_GB`
- `GPU_LEASE_BASE_<PROVIDER>_IMAGE`

The old `GPU_LEASE_STUDIO_*` and `STUDIO_*` workload fallbacks are gone.
Provider-level names such as `GPU_LEASE_HYPERSTACK_IMAGE`,
`GPU_LEASE_RUNPOD_IMAGE`, and `GPU_LEASE_OPENRELAY_IMAGE` remain separate.

Deployment order matters: the new service understands `gpu-base`; an old
service does not. Upgrade the lease first, then the client. See
[ADR 0002](adr/0002-generic-gpu-base-workload.md).

## Reference client note

The reference studio manager now sends the generic purpose `studio pipeline`
instead of `studio pipeline: <shoot>`. Existing lease databases can redact old
values with the SQL shown in [telemetry](TELEMETRY.md).
