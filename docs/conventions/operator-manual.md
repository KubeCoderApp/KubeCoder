# The operator manual (`manual/`)

KubeCoder's **user-facing** documentation: how to configure an environment, what the `kc` commands
do, how the bot behaves. It is an MkDocs (Material) site under `manual/`, published at
<https://kubecoder.home/help/> (D158). How it is served is a separate topic —
[platform/controller-ingress.md](../platform/controller-ingress.md).

## Why it is not in `docs/`

Two documentation scopes, two rule sets, deliberately kept apart:

| | `docs/` (design) | `manual/` (user) |
| --- | --- | --- |
| Reader | someone changing KubeCoder | someone *using* KubeCoder |
| Rule | state every fact exactly once; link, never restate | **restate freely** — a page is complete on its own |
| Shape | small topic docs, indexed, grounded in code | task-oriented pages and per-file references |

The [documentation model](../documentation-model.md)'s no-restatement rule is what makes a design
doc set cheap to load into a reading list. It is exactly the wrong rule for a manual, where the
reader arrives at one page and must not be sent on a link hunt to understand it. Putting the manual
under `docs/` would force one of the two rule sets to lose.

The manual is **not** a design doc and does not replace one: it says what a config key *does for
you*, not why it exists.

## The build is the gate

`manual/Dockerfile`'s builder stage runs `mkdocs build --strict`, so **CI fails the image build**
on: a broken internal link, a nav entry pointing at a missing page, and — via
`validation.nav.omitted_files: warn` — a page that exists but was never added to the nav. Nothing
else checks the manual: its toolchain is the `manual` dependency group in the root
`pyproject.toml`, deliberately outside `uv sync --all-packages`, so no ruff or pytest run sees it.

Run the same gate locally before committing a page (from the repo root):

```sh
uv run --all-packages --group manual mkdocs build --strict -f manual/mkdocs.yml
```

Add a page **and its nav row** in one change, or the build fails either way. Details and the preview
command: [`manual/README.md`](../../manual/README.md).

## One section is generated, not written

`manual/docs/reference/cli/` — the `kc` command reference — is **generated from the worker's cobra
tree**: one page per command, each the command's own `--help` output captured verbatim. Never
hand-edit a page there; a `kc` change regenerates them and CI's *CLI reference drift gate* fails on
any difference. The generator, its one-line regeneration command, and the two gates:
[worker/docs/binary-modes.md](../../worker/docs/binary-modes.md#the-generated-cli-reference). A new
`kc` command still needs its **nav row** here, in the same commit, like any other page.

## The machine-readable copies are a contract

The [mkdocs-llmstxt](https://pypi.org/project/mkdocs-llmstxt/) plugin emits two files at the site
root:

- **`llms.txt`** — an index of absolute page URLs, for external human/LLM consumers.
- **`llms-full.txt`** — every page's markdown inlined into one file. This is the one the env-pod
  CLAUDE.md points at, over the in-cluster Service. It has to be the full one: an env pod's trust
  store lacks the homelab step-ca root CA, so TLS to `kubecoder.home` fails and in-env Claude
  **cannot follow** the absolute links inside `llms.txt`. One fetch, whole manual, no links.

Both come from the plugin's `sections` globs in `mkdocs.yml`. A page not matched by one is missing
from both files — invisible to in-env Claude, with no build error. The config matches every page at
any depth; keep it that way.

## The maintenance rule

**A slice that changes user-visible behavior updates the manual page that covers it, in the same
slice.** User-visible means: `.kubecoder/config.yaml` or `.kubecoder/project.yaml` keys, bot
controls and flows, `kc` commands and their output, and sync/lifecycle semantics (what Reset does,
when an env restarts). Planning, implementation and review all inherit this — a slice that touches
one of those surfaces and ships no manual change is incomplete, exactly as one that ships no test
is.

The rule is about *behavior the operator relies on*, not internals: a refactor, a controller
implementation change, or a new decision that no user can observe changes nothing here.
