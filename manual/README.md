# The operator manual

KubeCoder's user-facing manual: an MkDocs (Material) site, served by the controller pod's `manual`
sidecar at <https://kubecoder.home/help/>.

Pages live under `docs/`; the site is configured in `mkdocs.yml`. This is **not** design
documentation — that is `../docs/`, which states every fact exactly once. The manual is
task-oriented and restates freely. The rules, and the maintenance rule that keeps it true, are in
[`../docs/conventions/operator-manual.md`](../docs/conventions/operator-manual.md).

## Build it (the gate)

From the repository root:

```sh
uv run --all-packages --group manual mkdocs build --strict -f manual/mkdocs.yml
```

`--strict` is the structural gate: a broken internal link, a nav entry pointing at a missing page,
or a page missing from the nav **fails the build** — and the same command runs inside
`manual/Dockerfile`, so it fails the image build in CI too. Run it before you commit a page.

The output lands in `manual/site/` (gitignored). Two of its files are contracts, not artifacts:
`llms.txt` (the index) and `llms-full.txt` (every page's markdown inlined — what Claude inside an
environment fetches).

## Preview it

```sh
uv run --all-packages --group manual mkdocs serve -f manual/mkdocs.yml
```

`--all-packages` is not cosmetic: a bare `uv run --group manual` re-syncs the root environment and
prunes the workspace members out of `.venv` (the same trap the Jenkinsfile's validate stage
documents). If you hit that, `uv sync --all-packages` puts it back.
