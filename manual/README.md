# The operator manual

KubeCoder's user-facing manual: an MkDocs (Material) site, served by the controller pod's `manual`
sidecar under `/help/` on each instance's own origin.

Pages live under `docs/`; the site is configured in `mkdocs.yml`. The header logo and the favicon
are both `docs/assets/kubecoder.png`, a **symlink** to the repository's own `assets/kubecoder.png`
— one committed copy of the logo, pulled into the site because MkDocs resolves `theme.logo` and
`theme.favicon` inside `docs/`. Moving or deleting the file at the top of the repository leaves a
dangling symlink here, and the build no longer has a logo to copy. This is **not** design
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

The output lands in `manual/site/` (gitignored), including the two machine-readable copies the
llmstxt plugin writes to the site root: `llms.txt` (the index) and `llms-full.txt` (every page's
markdown inlined).

The absolute URLs a build mints — each page's `<link rel="canonical">`, `sitemap.xml` and its
`.gz` twin, and the page entries in those two files — come from `site_url`, which `mkdocs.yml` reads
from the `KUBECODER_MANUAL_URL` environment variable and `manual/Dockerfile` feeds from its
`MANUAL_URL` build arg. Both fall back to `https://kubecoder.example.com/help/`, and nothing
overrides them: that origin is a placeholder, and so is `envs.example.com`, the DNS suffix a page
writes an environment's address with. The image writes the serving instance's own over both, so a local
build carries them and a served copy has them only for a name that its instance lacks
([../docs/conventions/operator-manual.md](../docs/conventions/operator-manual.md)).

**Every other name on a page is made up and must contain neither placeholder**: the rewrite replaces
text, so a sample host such as `registry.envs.example.com` would be served half rewritten.

## Preview it

```sh
uv run --all-packages --group manual mkdocs serve -f manual/mkdocs.yml
```

`--all-packages` is not cosmetic: a bare `uv run --group manual` re-syncs the root environment and
prunes the workspace members out of `.venv` (the same trap the Jenkinsfile's `Lint` stage
documents). If you hit that, `uv sync --all-packages` puts it back.
