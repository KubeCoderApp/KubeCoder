# KubeCoder — Controller

The controller is the FastAPI **control plane** of KubeCoder — "the brain." It owns the inbound REST
API (surface ①), including the two SSE routes its clients subscribe to for pushed environment state,
and it reconciles per-project dev environments as Kubernetes objects labelled `homelab.local/env-id`
(no database). The bot and the worker consume its API, so contract changes here ripple outward.

## Environment

- This app lives under `controller/` (its own uv project) in the `/work/KubeCoder` monorepo —
  one uv workspace (Python 3.13); shared wire models in `packages/kubecoder-contracts`. The
  root `CLAUDE.md` and root `docs/` apply here.
- Work scoped to `controller/`, commit to the single shared repository.

## Specs + docs

Slice artifacts and prior design live in `../KubeCoderSpecs` (requirements + acceptance:
`slices/archive/controller.md`). The wire contract it serves is `../docs/api/controller-api.md`, the
one it calls `../docs/api/worker-api.md`, and the cross-cutting REST conventions
`../docs/api/README.md`. This subproject's design lives in `docs/`, indexed by
[`docs/index.md`](docs/index.md) — a change that alters a design or convention is not done until
its doc (and, for a decision, the thin `DNNN` index) reflects it.

## Testing

Every feature ships with tests — a feature without a test is incomplete. Tests live in
`controller/tests/` (one `test_<module>.py` per source module) and run with no cluster and no
network: `FakeCoreV1` stands in for the k8s API and the FastAPI `TestClient` drives routes.

The fakes, builders and sample data are **not** test-local — they ship in
`kubecoder_controller.testing`, an importable module the bot also uses to drive the real controller
in-process, and `tests/conftest.py` re-exports them. Reuse what is there rather than growing a
parallel set: [`docs/test-harness.md`](docs/test-harness.md). Suite organization and the settled k8s
faking-vs-live-verification policy: [`docs/testing.md`](docs/testing.md).

## Verification commands

```bash
uv run ruff check .        # lint — must be clean before committing
uv run ruff format --check .   # layout — ruff format owns it; `ruff format .` fixes
uv run --all-packages pytest controller   # this app's tests
uv run --all-packages pytest              # the full workspace suite
```
