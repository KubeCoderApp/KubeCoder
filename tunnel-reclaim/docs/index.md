# tunnel-reclaim documentation

Design and conventions for the controller pod's dev-tunnel reclaim actuator. This page is a pure
fan-out: one line per doc — read the entry for the area you are changing.

- [actuator.md](actuator.md) — why the controller hands the identity over per request, the
  `POST /unregister` and `GET /healthz` endpoints and their answers, the per-request scratch data
  dir and keychain environment, and the three environment variables.
- [image.md](image.md) — the `kubecoder-tunnel-reclaim` image: built from the workspace root, the
  unpinned latest-stable `code` CLI fetched at build onto a glibc base, `tini` as PID 1, and how
  Build-Main and Promote-PRD carry it.
- [testing.md](testing.md) — the Flask test client with `subprocess.run` replaced, what the stand-in
  records, and what each test pins.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
