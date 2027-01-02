# The operator manual (`manual/`)

KubeCoder's **user-facing** documentation: how to configure an environment, what each `kc` command
does, how the bot behaves, what survives a reset. It is an MkDocs (Material) site under `manual/`,
served under `/help/` on the deployment's own origin (D158); the site has no address of its own, and
the absolute one it carries is [written into it by the instance that serves
it](#an-instances-own-names-are-written-into-what-it-serves-d261). How it is served is a separate
topic — [controller-ingress.md](../platform/controller-ingress.md).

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

`manual/Dockerfile`'s builder stage runs `mkdocs build --strict`, and that is the **only**
structural check the pages get — the MkDocs toolchain sits outside every app environment
([uv-workspace.md](uv-workspace.md)), so no ruff or pytest run ever renders one. What pytest does
reach under `manual/` is [the image's start-up
scripts](#an-instances-own-names-are-written-into-what-it-serves-d261) and nothing else. `--strict`
turns MkDocs' warnings into errors, and `mkdocs.yml` promotes four validations to warnings so they
become build failures:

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

## An instance's own names are written into what it serves (D261)

One image serves every stage (D178), so the site cannot be built for an address, nor for the DNS
suffix environments are named under. It is built with a **placeholder** for each. The image holds it as
it was built, outside the nginx root, and
`manual/docker-entrypoint.d/40-substitute-manual-origin.sh` writes the one that is served from it, with
the serving instance's own names in their place:

| Placeholder | What it stands for | Taken from |
| --- | --- | --- |
| `https://kubecoder.example.com`, the `site_url` default in `mkdocs.yml` | the instance's own origin | `KUBECODER_EXTERNAL_BASE_URL`: the chart passes `controllerConfig.externalBaseUrl` verbatim, no `/help/` suffix |
| `envs.example.com` | the DNS suffix of its environments | `KUBECODER_DNS_SUFFIX`: `controllerConfig.exposure.dnsSuffix` |

The stock nginx entrypoint runs the script at container start, because the image declares no
`ENTRYPOINT` of its own. So the pages read true on whichever instance serves them, and what a reader
copies from one works there, while the source names nobody's deployment.

**An instance that is handed no address asks the controller for it.** Where
`KUBECODER_EXTERNAL_BASE_URL` is empty, `60-follow-own-address.sh` leaves `follow_own_address.py`
running beside nginx. Every ten seconds that asks the controller in the same pod for `GET /address`
([own-address.md](../../controller/docs/architecture/own-address.md)), and after each change runs the
script again with the answer, and the one that
[publishes the desktop extension](../../vscode-desktop/docs/packaging.md) with it. So an address that
comes late or changes needs no restart. Until there is one the pages keep the placeholder, and so again
when the controller answers that it has none; no answer at all changes nothing. Since the script also
runs while nginx serves, each file is written aside and moved in, whole.

**An instance without a DNS suffix has no names for its environments.** There a passage that gives an
environment's address, `<env-id>.envs.example.com`, says `<IP address on the environment's card>`
instead, and the name of an offloaded port becomes that address with `<port>`, in the form its link has
there ([https-offload.md](../../controller/docs/kubernetes/https-offload.md)). What has the suffix
without `<env-id>`, such as `*.envs.example.com`, stays, so such a passage has to say that it takes DNS.

**A script that fails never stops the container**, since without it the controller's pod takes no
traffic ([controller-pod-containers.md](../platform/controller-pod-containers.md)). It logs the failure,
and the image's own build runs both writing scripts once, so an image that can't write its names is
never pushed. `manual/tests/` executes the scripts against a fixture tree.

It rewrites the **whole site**, not an enumerated set of mechanical files: the
`<link rel="canonical">` on every page, `sitemap.xml` and its `sitemap.xml.gz` twin (decompressed,
substituted, recompressed — no text tool can see inside it), `llms.txt`, `llms-full.txt`, the
per-page `.md` copies the llmstxt plugin emits, Material's `search_index.json`, and the page prose
itself. The address occurs in two forms and they take different replacements:
`https://kubecoder.example.com` takes the origin whole, a bare `kubecoder.example.com` takes its
**host** alone. The `/desktop/` tree beside the site is outside the walk: a second script writes it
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
- **A name of somebody's own infrastructure.** Every instance serves the same page and each stamps
  its own names into it ([above](#an-instances-own-names-are-written-into-what-it-serves-d261)), so
  `kubecoder.example.com` is how a page writes the instance's address and
  `<env-id>.envs.example.com` an environment's, in exactly that form and in words that hold for an IP
  address as well: "address", and never "hostname". Any other host, registry, owner, node or pool is
  made up, a host on `example.com`, and reads the same on every copy. A made-up host may contain
  neither placeholder, which `test_no_other_name_in_the_manual_contains_a_placeholder` holds. A
  sentence true of only one instance is wrong on the copies it is not describing: where a page means
  *the production instance* specifically, name the role. For a name that should have been made up,
  the written rule is the whole guard here too.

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
