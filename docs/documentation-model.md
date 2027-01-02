# KubeCoder documentation model

How KubeCoder's project documentation is organized and kept current. This is the meta-doc: the rules
every scope's `docs/` follows, and who maintains them. It is not project design itself — for a
change, you want the topic docs, not this file.

## Why the docs exist

The documentation is here to be **assembled into a per-change reading list**. Before a change is
planned, the docs relevant to it are discovered from the index and handed to whoever implements and
reviews it. That single purpose drives every rule below: a doc is useful only if it can be *found*
and *pulled in* without reading the whole set first.

## Layout — the same rules in every scope

Every scope has a `docs/` directory: the **root** (`/work/KubeCoder/docs/`, for cross-cutting and
system-level design) and **each subproject** — `controller/`, `worker/`, `bot/`, `mcp-server/`,
`tunnel-reclaim/`, `packages/kubecoder-contracts/`, `vscode-extension/`, `vscode-desktop/`. The rules
are identical everywhere; only the *content* differs. There is no rigid per-document template — these are rules, not a format:

- **An index.** `docs/index.md` is a pure fan-out: one entry per topic doc, each a path plus one
  precise line on what's inside. A good entry lets the right doc surface for a change without opening
  it. No prose that belongs in the topic docs; no entry without a doc; no doc missing from the index.
- **Separate folders and documents.** Organize topics into folders by area; don't pile everything
  into one file. Reach for subfolders once a scope grows past a handful of docs.
- **Small, targeted topic docs.** One subject per doc, and keep it short — a long doc is usually
  several topics wearing one title. **Split rather than grow** — when a doc starts covering two
  subjects, cut it in two and index both. Small docs keep a reading list cheap to load.
- **State every fact exactly once.** No recap or summary sentences, no restating another doc's
  content (link it), no re-explaining what the previous paragraph established. Every doc is re-read
  by every session whose reading list includes it — each redundant line is paid for indefinitely.
- **Each doc is self-describing.** Its subject is obvious from the title and first lines.
- **State the design as it is.** A topic doc reads as "how it works and why," not "what we decided on
  date X." Rationale is welcome; a chronological log is not. **No tombstones** — when a convention is
  superseded, rewrite the doc; don't append a changelog. No slice numbers: a slice is the vehicle a
  change arrived on, not a property of the design. No tracker references either — no card or issue
  number, id or URL: a tracker item is a working handle for transient material (slices, close-out
  reports, handovers, commits), and a topic doc states the state of the world in its own words; a
  follow-up that exists is found by searching the tracker for those words. Touching a doc that
  carries one, remove the reference and keep the fact it was attached to.
- **Ground every claim.** Document what is true in the code and specs, with enough specificity to be
  checkable. Don't document aspirational or invented conventions. Cite code by **symbol** —
  `server.py`'s `select_north_gate` — never by line number: a line range goes stale on any insertion
  above it and keeps resolving, to the wrong code, so nothing reads as broken.
- **Links must resolve, and stay inside this repository.** `kc project lint --project root`
  (`tools/doc_links`) fails on a dead relative `.md` link or `#anchor` in any Markdown file outside
  `manual/`, and on any relative link that leaves the repository: a reader who has only this one
  can't open it. Name such a file in code marks, as a path in the spec repository or the deploy
  repository.
- **"The chart" is KubeCoder's own**, `charts/kubecoder` in the public repository
  `KubeCoderApp/HelmCharts`, which anyone installs KubeCoder from (D320). A page here says of it what
  another part of the design rests on. What a setting does is explained once, in the comments of that
  chart's values files, and the install steps stand in its `install/README.md` alone. A deployment may
  run a chart of its own, and what that one does differently is for the deploy repository's pages.
- **Nothing in this repository names a deployment or a private repository** (D314). It has to read
  the same for whoever runs KubeCoder, and the rule takes in the manual, comments in code and the
  defaults that ship. A sample host is on `example.com`, and a sample owner, repository, node, pool
  or annotation key is made up. Other repositories are "the spec repository", "the deploy
  repository" and "the image repository". Where only a deployment can know a value, its
  configuration key is required or defaults to empty. What needs a real name to work keeps it —
  `CLAUDE.md`, `.kubecoder/`, `.aiworkflowrc`, the workspace file, the Jenkinsfiles — and so does
  test data. `homelab.local/env-id` is the product's own label. Apart from the links, no gate checks
  any of this.

Scope rule: design belongs to the subproject it describes. Design that spans subprojects, or
describes the system as a whole (the components, the wire surfaces, shared conventions, the
platform), lives in the **root** `docs/`. What is true of one deployment alone — its node, its
stages, how a change reaches them, the live checks — belongs to the deploy repository's `docs/`,
which follows these same rules.

## The manual is the other scope

`docs/` is not the whole documentation set. The **operator manual** (`manual/`, an MkDocs site
served at `/help/`) is user-facing documentation, and it runs under the opposite rule: where a
design doc states every fact exactly once and links rather than restates, a manual page **restates
freely** so its reader is never sent on a link hunt. The two scopes are kept apart precisely so
neither rule has to lose — see [conventions/operator-manual.md](conventions/operator-manual.md),
which also carries its build gate and its maintenance rule: **a slice that changes user-visible
behavior updates the manual page that covers it.**

## Decisions

`DNNN` ids are stable anchors, referenced from slices, the API contracts, and code, and they remain
the unit a slice writer cites. The *content* behind an id lives in the docs:

- The **rationale** for a decision lives in the relevant topic doc, as part of the design it shaped.
  For a decision about one deployment, that doc is in the deploy repository.
- `decisions.md` in the spec repository is the **decision index** — a thin table, nothing more. A
  page here cites a decision by its number alone.

  | ID   | Decision                                | Where                                       |
  | ---- | --------------------------------------- | ------------------------------------------- |
  | D043 | The controller REST API is the boundary | controller/docs/architecture/api-boundary.md |
  | D094 | Back controls render the word `« Back`  | bot/docs/ux/navigation.md                   |

  Keep every line **≤100 characters**: the id, a short description, and a link to the doc that holds
  the rationale. The index is a registry, not a record — depth goes in the doc, never in the table.

Because the index points at doc **paths**, those paths are load-bearing, and so they are for the
deploy repository's pages, which link here by path with no gate over the links. Before renaming or
deleting a doc, grep for it across this repo, the spec repository and the deploy repository; when a
doc is split, the original path stays the home of its primary subject and the new doc takes the
secondary one. If a decision's target genuinely has to move, edit that row's `Where` cell only —
`decisions.md` is one working tree shared by parallel sessions, so re-read it immediately before
editing. Ids are never renumbered and never dropped.

## Maintenance — it follows authorship

A slice's docs are written from what it shipped, not from what it intended. In practice:

- **The run loop's doc phase** is the primary keeper — one writer, before the slice is pushed,
  working from the whole slice's diff ([slice-doc-plan.md](operations/slice-doc-plan.md)). It updates
  every affected topic doc and lands a decision the slice established in its owning doc, with the row in
  the decision index. Neither `/dev:plan-slice` nor `/dev:run-slice`'s close-out does doc work: the plan
  carries no doc content by rule, and the session escalates rather than absorbing.
- **`/update-docs`** seeds a scope from nothing and reconciles drift in bulk — on demand, or with a
  hint to focus. It is how a scope is swept for staleness.

A change that alters the design or a convention is not done until the docs reflect it.
