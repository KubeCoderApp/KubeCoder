# The actuator

The `code` CLI has no name-targeted or remote unregister: `code tunnel unregister` acts only on the
`code_tunnel.json` in its local `VSCODE_CLI_DATA_DIR`. So the controller hands this sidecar the
identity to release, per request, in the POST body, and the sidecar reports what the CLI did. The
controller decides what to reclaim and when
([tunnel-reservations.md](../../controller/docs/lifecycle/tunnel-reservations.md)).

## `POST /unregister`

On `127.0.0.1:8092`, pod loopback only, no auth.

| Field | Value |
|---|---|
| Body | The raw bytes of one env's `code_tunnel.json` (`Content-Type: application/json`). |
| `200 {"ok": true}` | `code tunnel unregister` exited 0 (the CLI reset `code_tunnel.json` to `null`). |
| `502 {"ok": false, "detail": ...}` | Non-zero exit, or the timeout fired. |
| `400 {"ok": false, "detail": ...}` | Empty or non-JSON body; the CLI is not run. |
| `500 {"ok": false, "detail": ...}` | Any other exception, logged with its traceback. |

Per request, `main.py`'s `unregister` makes a fresh scratch `VSCODE_CLI_DATA_DIR` holding the posted
`code_tunnel.json` and a copy of the mounted shared `token.json` — a copy because the mount is
read-only and the CLI's file keychain rewrites the token in place. It sets
`VSCODE_CLI_USE_FILE_KEYCHAIN=1` and `VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT=1`, the same keychain
environment the worker's tunnel runs under, runs `code tunnel unregister` with no `--name`, bounded
by `UNREGISTER_TIMEOUT_SECONDS`, then removes the scratch dir. Concurrent requests use independent
scratch dirs.

## `GET /healthz`

Returns `{"status": "ok"}`, unauthenticated. The chart gives the container no probes
([controller-pod-containers.md](../../docs/platform/controller-pod-containers.md)).

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8092` | Loopback listen port. |
| `SHARED_TOKEN_PATH` | `/vscode-cli-shared/token.json` | The shared account login, mounted read-only. The only mount the sidecar needs: it takes no per-env mounts. |
| `UNREGISTER_TIMEOUT_SECONDS` | `10` | Upper bound on one `code tunnel unregister`, so a hung CLI cannot wedge the controller's reaper. |

The process serves with Waitress, and configures logging to stdout in `main`, not at import.
