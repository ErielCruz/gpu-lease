# Client quickstart: lease a machine and run your own workload

Any client that can call HTTP and SSH can use the lease. The studio manager is
just one example. AI clients that prefer MCP can use the bundled stdio server;
see [MCP](MCP.md).

## Setup

```sh
export GPU_LEASE_API_URL=http://127.0.0.1:8090
export GPU_LEASE_API_TOKEN='the-token-from-your-env-file'
AUTH="Authorization: Bearer $GPU_LEASE_API_TOKEN"
```

Do not expose the API publicly. See [SECURITY.md](../SECURITY.md).

## 1. Check providers and capacity

```sh
curl -sS -H "$AUTH" "$GPU_LEASE_API_URL/v1/providers"
curl -sS -H "$AUTH" \
  "$GPU_LEASE_API_URL/v1/capacity?workload=gpu-base&providers=hyperstack,runpod"
```

`gpu-base` is the built-in generic readiness workload. Other installed
workloads may differ; see [workloads](WORKLOADS.md).

## 2. Request a lease

Use a stable UUID per logical request. Replaying a live `intent_id` returns the
same session; a consumed intent returns `409`.

```sh
INTENT_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  "$GPU_LEASE_API_URL/v1/sessions" \
  -d "{
        \"workload\": \"gpu-base\",
        \"purpose\": \"example client run\",
        \"intent_id\": \"$INTENT_ID\",
        \"gpu\": \"auto\",
        \"ttl_minutes\": 120
      }"
```

Keep `purpose` generic; it is stored in the lease database. Do not put client
names, filenames, or personal data there.

`ttl_minutes` is a **fail-closed safety cap**, not the expected run duration and
not an idle timeout. Renew while work is active and shut down explicitly when it
is done.

Save the returned `session_id` and poll until `running`, or until the lease
reports a failure and releases the machine:

```sh
SESSION_ID='...'
while :; do
  STATUS=$(curl -sS -H "$AUTH" "$GPU_LEASE_API_URL/v1/sessions/$SESSION_ID")
  STATE=$(echo "$STATUS" | jq -r '.session.state')
  case "$STATE" in
    running) break ;;
    needs_attention|stopping|failed|deleted)
      echo "$STATUS" | jq -r '.session.state, .session.failure_reason'
      exit 1
      ;;
  esac
  sleep 10
done
echo "$STATUS" | jq '.session.state, .ssh, .session.connection'
```

A machine that never publishes SSH within `GPU_LEASE_PROVISION_TIMEOUT_SECONDS`
(default 600) fails with a `failure_reason` naming the provider status. A
provider `ERROR`/`TERMINATED`/`STOPPED` before SSH is retried with a fresh
machine up to 3 times for that GPU, then the next cheapest candidate is tried.
Do not wait indefinitely on `starting`; watch `launch_retry` events and stop on
a terminal state.

## 3. Trust the host key and connect

SSH is already provisioned: the service host holds the key pair and its public
key is imported at the provider, so do not generate or upload one. The lease
publishes the provider-attested host key and the private key path. Enroll the
host key with the published alias and connect with strict checking. The
examples use `jq`; use your own JSON parser if preferred.

```sh
ALIAS=$(echo "$STATUS" | jq -r '.ssh.host_key_alias')
KEY=$(echo "$STATUS" | jq -r '.ssh.host_key')
printf '%s %s\n' "$ALIAS" "$KEY" >> ~/.ssh/known_hosts

KEY_PATH=$(echo "$STATUS" | jq -r '.ssh.private_key')
HOST=$(echo "$STATUS" | jq -r '.ssh.host')
PORT=$(echo "$STATUS" | jq -r '.ssh.port')
USER=$(echo "$STATUS" | jq -r '.ssh.username')
test "$KEY_PATH" != "null" || { echo "no SSH key configured; ask the owner"; exit 1; }

ssh -i "$KEY_PATH" -p "$PORT" \
  -o StrictHostKeyChecking=yes -o HostKeyAlias="$ALIAS" \
  "$USER@$HOST"
```

## 4. Use the published layout facts

```sh
echo "$STATUS" | jq '.session.connection'
```

Example:

```json
{
  "kind": "gpu-base",
  "owner": "worker",
  "privilege": "runuser",
  "venv": "/srv/gpu/venv",
  "python": "/srv/gpu/venv/bin/python",
  "job_root": "/srv/gpu/jobs",
  "layout_version": 1
}
```

Client rules:

- Use the published `venv` and `python`; do not create a system Python.
- The venv and job root are owned by `owner` and are owner-only.
- If `privilege` is `runuser`, the SSH login is root; run workflow commands as
  `runuser -u "$OWNER" -- ...`.
- If `privilege` is `direct`, the SSH login already is the owner.
- Never install or run workflow content as root.
- Install your workflow content yourself; the lease installs none.

Example as the owner:

```sh
OWNER=worker
PYTHON=/srv/gpu/venv/bin/python
runuser -u "$OWNER" -- "$PYTHON" -m pip install ...
runuser -u "$OWNER" -- "$PYTHON" your_job.py ...
```

## 5. Signal activity (renew while working)

The lease window starts when the session is `running`. Renew while working:

```sh
curl -sS -X POST -H "$AUTH" \
  "$GPU_LEASE_API_URL/v1/sessions/$SESSION_ID/renew"
```

The client's renewals are the activity signal; there is no separate idle
detection in the lease. Workflow idleness — an editor, a photo pipeline, a
training job, anything else — is the client's to detect. When work is idle or
done, request shutdown. If renewals stop because the client died or wedged, the
service auto-releases through the fail-closed shutdown; that window is a
backstop, not the normal end of work.

## 6. Collect outputs, mark safe, and shut down

An explicit shutdown is the **normal termination path** when work is done. Keep
the mark-safe note generic; it is stored in the lease database.

```sh
curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  "$GPU_LEASE_API_URL/v1/sessions/$SESSION_ID/mark-safe" \
  -d '{"note":"outputs collected"}'

curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
  "$GPU_LEASE_API_URL/v1/sessions/$SESSION_ID/shutdown" \
  -d '{"reason":"owner_request","force":false}'

curl -sS -H "$AUTH" \
  "$GPU_LEASE_API_URL/v1/sessions/$SESSION_ID/shutdown"
```

`force` bypasses the workspace safety gate, not the storage inventory or
provider-absence check. Confirm the provider console after a test.

## 7. Follow events

```sh
curl -sS -H "$AUTH" "$GPU_LEASE_API_URL/v1/events?after_id=0"
curl -sS -H "$AUTH" "$GPU_LEASE_API_URL/v1/events?after_id=<last-event-id>"
```

Events include structured, allowlisted `data`. See [telemetry](TELEMETRY.md) for
fields, privacy, and retention.

## API reference

The route list is in the [README API table](../README.md#api). If
`GPU_LEASE_ENABLE_DOCS=1` is set on a trusted network, FastAPI exposes OpenAPI
at `/docs`.
