# KubeCoder — tunnel-reclaim

The dev-tunnel **reclaim actuator**: a sidecar in the controller pod pairing the stock VS Code `code`
CLI with a small Flask app on pod loopback. Given one env's `code_tunnel.json`, it runs
`code tunnel unregister` under the account's shared login to release that env's tunnel reservation,
and reports whether the CLI succeeded. It decides nothing: the controller's tunnel-reservation
reaper chooses what to reclaim and when.

## Environment

- Lives under `tunnel-reclaim/` (uv project `kubecoder-tunnel-reclaim`), a member of the repo's
  single uv workspace (Python 3.13). It takes no dependency on `packages/kubecoder-contracts`: its
  only caller is the controller, over pod loopback, and that exchange is no wire contract. The root
  `CLAUDE.md` and root `docs/` apply.
- Work scoped to `tunnel-reclaim/`, commit to the single shared repository.

## Invariants — check these before writing code here

- **Loopback only, no auth.** The listener binds `127.0.0.1`; the pod boundary is its whole access
  control.
- **Nothing persists between requests.** Each request carries the identity to release and gets its
  own scratch data dir, removed when the request ends. The shared login is the only mount.
- **Every CLI run is bounded** by `UNREGISTER_TIMEOUT_SECONDS`, below the controller client's
  `SIDECAR_TIMEOUT_SECONDS` (`controller/src/kubecoder_controller/tunnel_reservations.py`), so the
  sidecar's verdict, not the client's timeout, decides a slow unregister.

## Specs + docs

This subproject's design lives in `docs/`, indexed by [`docs/index.md`](docs/index.md) — a change
that alters a design or convention is not done until its doc reflects it. Its caller's side is
[`../controller/docs/lifecycle/tunnel-reservations.md`](../controller/docs/lifecycle/tunnel-reservations.md);
its place in the controller pod is
[`../docs/platform/controller-pod-containers.md`](../docs/platform/controller-pod-containers.md).

## Testing

Every feature ships with tests. The suite drives the real Flask app through its test client with
`subprocess.run` replaced, so no `code` binary or tunnel account is needed:
[`docs/testing.md`](docs/testing.md).

## Verification commands

```bash
uv run ruff check .              # lint — must be clean before committing
uv run ruff format --check .     # layout — `ruff format .` fixes
uv run --all-packages pytest tunnel-reclaim     # this app's tests
uv run --all-packages pytest                    # the full workspace suite
```
