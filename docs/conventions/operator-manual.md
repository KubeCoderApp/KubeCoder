# The operator manual (`manual/`)

KubeCoder's **user-facing** documentation: how to configure an environment, what each `kc` command
does, how the bot behaves, what survives a reset. It is an MkDocs (Material) site under `manual/`,
served under `/help/` on the deployment's own origin (D158); the site has no address of its own, and
the absolute one it carries is
[stamped into it at container start](#the-served-origin-is-stamped-at-container-start-d261). How it is
served is a separate topic — [controller-ingress.md](../platform/controller-ingress.md).

## Why it is not in `docs/`

Two documentation scopes, two rule sets, deliberately kept apart:

| | `docs/` (design) | `manual/` (user) |
| --- | --- | --- |
| Reader | someone changing KubeCoder | someone *using* KubeCoder |
| Rule | state every fact exactly once; link, never restate | **restate freely** — a page is complete on its own |
| Shape | small topic docs, indexed, grounded in code | task-oriented pages and per-file references |

The [documentation model](../documentation-model.md)'s no-restatement rule is what makes a design doc
set cheap to assemble into a reading list. It is exactly the wrong rule for a manual, where the reader
arrives on one page and must not be sent on a link hunt to understand it. Putting the manual under
`docs/` would force one of the two rule sets to lose.

The manual is **not** a design doc and does not replace one: it says what a config key *does for you*,
not why it exists.

## The build is the gate

`manual/Dockerfile`'s builder stage runs `mkdocs build --strict`, and that is the **only** structural
check the pages get — the MkDocs toolchain sits outside every app environment
([uv-workspace.md](uv-workspace.md)), so no ruff or pytest run ever renders one. What pytest does reach
under `manual/` is [the image's entrypoint script](#the-served-origin-is-stamped-at-container-start-d261)
and nothing else. `--strict` turns MkDocs' warnings into errors, and `mkdocs.yml` promotes four
validations to warnings so they become build failures:

- `nav.not_found` — a nav entry pointing at a page that does not exist;
- `nav.omitted_files` — a page that exists but was never added to the nav, so nothing ships orphaned;
- `links.anchors` — a link to a `#fragment` no heading on the target page produces, which is what a
  renamed heading leaves behind, on the same page and across pages;
- `links.absolute_links` — a root-absolute link such as `/help/…`, which MkDocs cannot validate and
  which breaks the moment the site moves. Write relative links between pages.

Broken relative links between pages fail regardless. Run the same gate before committing a page, from
the repo root:

```sh
uv run --all-packages --group manual mkdocs build --strict -f manual/mkdocs.yml
```

Add a page **and its nav row** in one change, or the build fails either way. The preview command and
the local output layout are in [`manual/README.md`](../../manual/README.md).

## One section is generated, not written

`manual/docs/reference/cli/` — the `kc` command reference — is **generated from the worker's cobra
tree**: one page per command, each the command's own `--help` output captured verbatim, plus the
section index. Never hand-edit a page there. A `kc` change regenerates them, and CI's `Validate CLI
reference` stage stages the directory and diffs it, so an uncommitted regeneration fails the build before
the manual image bakes a stale page. The generator and its one-line regeneration command:
[binary-modes.md](../../worker/docs/binary-modes.md#the-generated-cli-reference). A new `kc` command
still needs its **nav row** here, in the same commit, like any other page.

## The machine-readable copies

The `mkdocs-llmstxt` plugin emits two files at the site root:

- **`llms.txt`** — an index of absolute page URLs, for external human or LLM consumers.
- **`llms-full.txt`** — every page's markdown inlined into one file. Nothing in this repo consumes it.

Both are driven by the plugin's `sections` globs in `mkdocs.yml`. Those are fnmatch patterns, not
pathlib globs, so the single `*.md` entry crosses `/` and matches every page at any depth — keep it
that way. A page not matched by a pattern is absent from both files **silently**: the globs feed only
this plugin, so the page's HTML still builds and ships and `--strict` stays green.

## The served origin is stamped at container start (D261)

One image serves every stage (D178), so the site cannot be built for an address. It is built for a
**sentinel** origin — `https://kubecoder.home`, the `site_url` default in `mkdocs.yml` — and
`manual/docker-entrypoint.d/40-substitute-manual-origin.sh` rewrites that sentinel to the serving
instance's own origin before nginx starts, taking it from `KUBECODER_EXTERNAL_BASE_URL` (the chart
passes `controllerConfig.externalBaseUrl` verbatim, no `/help/` suffix). The stock nginx entrypoint
runs it because the image declares no `ENTRYPOINT` of its own. Unset, or equal to the sentinel, it
writes nothing — and prd declares no `externalBaseUrl` override, so on prd the chart value *is* the
sentinel and the served tree is byte-identical to what the build produced.
`manual/tests/test_substitute_manual_origin.py` executes the script against a fixture tree.

It rewrites the **whole served tree**, not an enumerated set of mechanical files: the
`<link rel="canonical">` on every page, `sitemap.xml` and its `sitemap.xml.gz` twin (decompressed,
substituted, recompressed — no text tool can see inside it), `llms.txt`, `llms-full.txt`, the
per-page `.md` copies the llmstxt plugin emits, Material's `search_index.json`, and the page prose
itself. Two forms are rewritten and they take different replacements: `https://kubecoder.home` takes
the origin whole, a bare `kubecoder.home` takes its **host** alone. The `/desktop/` tree beside the
site in the same nginx root is outside the walk — its own manifest holds a relative URL
([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)).

## What does not belong on a page

The manual restates freely, but it is written for someone *using* KubeCoder, and seven kinds of
sentence fail that reader:

- **Throat-clearing lead-ins.** "Two consequences worth knowing:", "it is worth being exact",
  "worth reading rather than skimming past". Name the thing and move on — the sentence after the
  hedge is the content, and the hedge itself instructs nobody.
- **Implementation rationale.** *Why* the design is as it is, and mechanics the reader cannot
  observe or act on: locks, caches, in-memory bookkeeping, internal call paths, function and class
  names. State what happens and what it means for the reader. A *why* clause earns its place only
  when it changes what the reader should do.
- **Change narration.** "used to", "any more", "still exists", "is now the only place". A page
  states current behaviour; what it replaced belongs in git.
- **`DNNN` citations.** Decision ids are anchors into `docs/`, a different scope with a different
  reader. None has ever appeared here — keep it that way.
- **Justification figures.** Benchmark percentages, sample sizes, measurement results cited to
  defend a design. Every number on a page should be an operative spec the reader acts on — a
  timeout, a byte limit, a port count.
- **Claims about a named toolchain.** What an image contains, which home overlays it declares, which
  ref and tag it runs — and a command example naming one, which asserts the same thing in a shorter
  form. The reader's environment declares whatever its operator chose, so the page uses a
  placeholder; a name kept as a sample **key** in a YAML reference is the one exception.
  [toolchain-scope.md](toolchain-scope.md) has the rule and where it stops. Nothing in the build
  catches this one — the written rule is the whole guard.
- **A hostname that is not the sentinel.** Both instances serve the same page and each stamps its own
  origin into it ([above](#the-served-origin-is-stamped-at-container-start-d261)), so `kubecoder.home`
  is the one address that reads correctly on either — every other literal, and every sentence true of
  only one instance, is wrong on the copy it is not describing. Where a page means *the production
  instance* specifically, name the role rather than the address. The written rule is the whole guard
  here too: `--strict` is blind to prose, and the substitution cannot tell a hostname that should
  follow the instance from one that should not.

What is **not** a defect: restating something another page already says. That is the standalone
rule working, not duplication to clean up.

## The maintenance rule

**A slice that changes user-visible behaviour updates the manual page that covers it, in the same
slice.** User-visible means `.kubecoder/config.yaml` or `.kubecoder/project.yaml` keys, bot controls
and flows, `kc` commands and their output, and lifecycle semantics (what Reset does, what a restart
applies). Planning, implementation and review all inherit this: a change touching one of those
surfaces that ships no manual update is incomplete, exactly as one that ships no test is.

The rule is about *behaviour the operator relies on*, not internals. A refactor, a controller
implementation change, or a decision no user can observe changes nothing here.
