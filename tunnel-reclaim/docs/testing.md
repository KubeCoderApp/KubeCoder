# Testing

The suite drives the real Flask app through `app.test_client()`; the only thing replaced is
`subprocess.run`, so no `code` binary and no tunnel account are needed. `tests/conftest.py` holds
two fixtures: `client`, and `shared_token`, which writes a stand-in token and points
`SHARED_TOKEN_PATH` at it.

The stand-in for `subprocess.run` (`test_unregister.py`'s `_record_run`) snapshots the scratch dir
at the moment the CLI would run — the argv, the environment, and the bytes of `code_tunnel.json`
and `token.json` — and then returns a chosen exit code or raises `TimeoutExpired`. That snapshot is
what lets a test assert what the CLI would have seen, and then that the dir is gone afterwards.
`_forbid_run` fails any test in which the CLI runs at all.

What the tests pin:

- a successful unregister: the posted bytes verbatim and the shared token in the data dir, the
  keychain environment, an argv of `code tunnel unregister` with no `--name`, and the scratch dir
  removed;
- a non-zero exit and a timeout each answer `502` and still remove the scratch dir;
- an empty and a non-JSON body each answer `400` without running the CLI;
- two requests get two scratch dirs;
- `GET /healthz`.

Run it with `uv run pytest tunnel-reclaim`, or `tools/run_tests.py` for the lint gates as well.
