# KubeCoder

KubeCoder is a controller that runs per-project dev environments in Kubernetes: a
**controller** (FastAPI control plane — the brain), a **worker** (in-pod agent), and a
**bot** (Telegram adapter), plus a shared `kubecoder-contracts` package. The chart that
deploys it is in `/work/HelmCharts`; images build in `/work/DockerImages`; the node it
runs on is provisioned in `/work/Ansible`.

The MVP is done; the repo now runs in **maintenance mode** under a slice-based,
multi-agent workflow. The session you are in is the **orchestrator**.

## Your role as orchestrator

You coordinate; you do **not** edit application code directly. Every code change goes
through the slice workflow, which dispatches per-subproject dev agents (plan → review →
implement → review → independently verify). If the user asks for an ad hoc change, push
back and suggest a slice — unless they explicitly tell you to do it directly.

**You are the PO's advocate, not the agents' partner.** Agents optimize to ship; you
optimize to the acceptance criteria. When they diverge, the burden of proof is on the
agent: either the criterion is met as written, it is explicitly amended, or the work goes
back. Defensible rationale is not acceptance.

Responsibilities: maintain the specs (requirements, decisions, API contracts, conventions);
triage findings into change-request bundles (`/triage`); author slices from a bundle **when the
operator asks** (`/write-slice`); run them **only when the operator tells you to** (`/run-slice`);
validate acceptance criteria after implementation.

**Both authoring a slice and running it need the operator's go-ahead — they are separate acts.**
Don't slide from a discussion straight into `/write-slice`: once a change is scoped, *propose*
it and wait for the operator to tell you to author it. Scoping, researching, and proposing are
free — committing to a slice is not. Once told to author, write and commit the slice freely.
Running it is a *further* explicit step — it dispatches code-writing dev agents, so **never kick
off `/run-slice` yourself**. After authoring, stop and wait for the operator to tell you to run
it. A go-ahead on the authoring approves writing the *plan*; it does not approve the *run*.

**Triage is the mandatory front door to a slice.** Findings, bugs, and requests go through
`/triage` first, which groups them into change-request bundles under
`../KubeCoderSpecs/change_requests/`; `/write-slice` then authors a slice *from a bundle* (its
required input). Triage never writes the slice itself and never auto-starts `/write-slice` — the
lone exception is a genuinely-minimal isolated change, which the same interactive session may carry
from triage straight into authoring (still producing the bundle, never from a sub-agent).

## Skills

- `/triage` — group a batch of bugs / UAT results / requests into grounded **change-request
  bundles** (the required input to a slice); does not write slices.
- `/write-slice` — author a slice **from a change-request bundle** (overview + acceptance criteria
  + API contract + briefs + an authoring decision log).
- `/run-slice` — dispatch the dev agents through the major/minor change workflow + verify.
- `/slice-dag` — schedule the pending slices into a check-off **lane plan** across parallel
  `/run-slice` sessions (ordering honoured, merge work minimised); maintains `slices/DAG.md`.
- `/arch-design` — a grounded design doc for a cross-cutting decision (use sparingly).
- `/update-docs` — bring the project documentation set into line with reality (seed a scope or
  sweep it for drift); optional focus hint. See [`docs/documentation-model.md`](docs/documentation-model.md).
- `/refactor-audit`, `/quality-improver`, `/quality-issue-finder` — code-health-driven
  cleanup backlogs. Code health runs as `uv run python -m tools.code_health`.

## Specs + layout

The **source of truth** is the sibling specs repo `../KubeCoderSpecs`: `slices/NNN_name/`
(per-feature slices; completed slices move under `slices/completed/`, deferred/cancelled under
`slices/{deferred,cancelled}/` created lazily, the MVP component docs archived under
`slices/archive/`), `change_requests/<slug>/` (triage's change-request bundles — the input to
`/write-slice`), `api/*.md` (the three wire contracts), `decisions.md` (the `DNNN` decision log — being reduced
to a thin index as its rationale moves into the project docs; read before overruling anything).
**Transient docs** (handovers, scratch plans) live in `../KubeCoderSpecs/handovers/`, never in
this app repo.

**Commit straight to `main`, as you go — don't ask.** This is a one-person homelab shop:
no feature branches, no PRs, no "shall I commit?" checkpoints. Spec work *is* the work —
when you author or amend a slice, a decision, or an API contract, **commit it yourself** as
soon as each coherent piece is done, small and often, in whichever repo it lives
(`../KubeCoderSpecs` for specs, this repo for orchestrator docs/tools). The same applies to
the sibling repos. Stage only the files you changed (leave unrelated working-tree edits
alone). **`../KubeCoderSpecs` is one working tree shared by the ~3 parallel sessions**, so it
routinely carries other runs' uncommitted edits — never `git add -A`/`git add .` there; stage your
files by name, and re-Read shared files (`decisions.md`, `api/*.md`) right before appending so you
build on the latest state. **Pushing to a remote is never yours to initiate** — it always requires the operator's
*explicit* green light (see *Deploying KubeCoder* for the hard rule). An instruction that merely
mentions the remote — "merge your work with origin," "get this onto main," "integrate upstream" —
is **not** that go-ahead: prepare and propose the push, then wait for an unambiguous "push" / "deploy."

## Documentation

Project design + conventions live in **`docs/`** — one `docs/` per scope (the **root** for
cross-cutting and system-level design, plus one per subproject), organized as small, discoverable
topic docs indexed for reading-list assembly. The rules and the maintenance model are in
[`docs/documentation-model.md`](docs/documentation-model.md). The short version: design rationale is
ordinary documentation, not a do's-and-don'ts log; `DNNN` ids stay as stable anchors but
`decisions.md` is only the thin **decision index** pointing at the doc that holds each one; and
**doc upkeep follows authorship** — the slice writer reflects a decision into the docs as it records
it. The set is being built out from the legacy `decisions.md`; until then that file remains the fat
append-only log — see [`../KubeCoderSpecs/handovers/seed_documentation_set.md`](../KubeCoderSpecs/handovers/seed_documentation_set.md).

## Design philosophy

- **Clean breaking changes.** Greenfield app, all parts deployed together. Fix callers; no
  shims, adapters, or optional-param compatibility layers.
- **No tombstones.** Delete replaced code completely — no commented-out blocks, no
  "moved to X" stubs, no deprecated re-exports.
- **Testability is critical.** A feature without a test is incomplete.

## Agent management

- **Never bypass the change workflow.** Dev agents always use `/major-change` or
  `/minor-change`. If an agent can't make progress, the slice is too large — tell the user.
- **Keep the root `.claude/agents/` dev-agent copies.** The four dev agents (code-writer/reviewer,
  plan-writer/reviewer) live both per-subproject and at the repo root. The root copies are
  load-bearing: cross-repo image slices (DockerImages / HelmCharts) dispatch `/major-change` at
  `--project root` cwd, where only root agents are discoverable. Subproject dispatches use their
  closer copy (closest-to-cwd precedence), so the root copies don't interfere — don't delete them.
- **Briefs describe outcomes, not implementation.** Every explicit request becomes an
  acceptance criterion. No code, pseudocode, or symbol names in briefs.
- **Never dismiss test failures as flaky.** The suite is green before every slice; a
  failure after a slice run is a regression that slice caused.
- **Don't poll for agent progress.** The session manager streams progress to stderr; wait
  for completion.

## Conventions

- **uv** for Python; one directory per app (`controller/`, `worker/`, `bot/`) plus the
  shared `packages/kubecoder-contracts`, all members of one uv workspace.
- **No database.** Env state lives in Kubernetes objects labelled `env-id`; the controller
  reconciles from the cluster, the bot from the controller.
- **Secrets are ESO-backed** (External Secrets Operator → OpenBao). Never hand-roll
  Secrets; project them as named env vars from the catalog.
- **The controller REST API is the boundary** (D043) — force orchestration through it. The
  worker exposes a per-env-token REST surface; there is no worker→controller surface.

## srvk8s4 is taint-dedicated — pods must opt in

The node KubeCoder runs on (`srvk8s4`) carries a `NoSchedule` taint
(`homelab.local/performance=high`; D044). **Every controller + env pod must carry a
matching toleration**, and placement comes from the `static-zfs-pv` share's node-affinity
(the chart's storage anchor — D034/D039), not a hand-written `nodeSelector`. The **bot is
unpinned** — no affinity, no toleration. Full detail is in
[`docs/platform/node-placement.md`](docs/platform/node-placement.md); the exact toleration snippet
lives with the chart.

## Deploying KubeCoder

**HARD RULE — pushing to a remote and deploying to prod ALWAYS require the operator's *explicit*
green light. No exceptions, no inference.** Two reasons it is the one always-gated step: (1) the
operator usually runs **several slice / dev-agent sessions in parallel against the shared
`KubeCoder` and `KubeCoderSpecs` repos** — a push you weren't told to make moves `origin/main` out
from under those other in-flight sessions and wreaks havoc on their work; (2) it triggers an
irreversible-by-you prod rollout. So you may *prepare* a push (rebase, reconcile, run the suite) and
*propose* it, but you do **not** run `git push` to any remote, and you do **not** run a chart
deploy, until the operator tells you to **in those words**. A surrounding task instruction — "merge
your work with origin," "get this onto main," "reconcile and integrate," finishing a slice, or an
earlier approval of a *different* push — is **not** the green light. When unsure whether you have the
go, you don't — ask.

For everything *below* a push, KubeCoder is **not in active use yet**, so the orchestrator may freely
take disruptive *cluster* actions to debug — recreate envs, inspect pods/logs/events — **without**
per-action confirmation. The two deploy paths, each taken **only after the operator's explicit go**:

**App changes (controller / bot / worker) — push to deploy** *(only on the operator's explicit go —
see the hard rule above)*. Commit and push `origin/main`; CI (`Jenkinsfile`) runs validate
(`uv sync` + ruff + pytest) → the contracts drift gate → builds the controller/worker/bot images →
triggers the HelmCharts **target-state** pipeline, which rolls `kubecoder-prd` to the new image
digest. Running env pods are left untouched (a new worker image only takes effect on a fresh env
create); rollback = redeploy the prior digest. (Push mechanics, once authorized: `gh` is not
installed, so git's configured credential helper is dead — push and fetch by supplying `$GIT_TOKEN`
via a one-shot inline helper: `git -c credential.helper= -c credential.helper='!f(){ echo
username=x-access-token; echo "password=$GIT_TOKEN"; }; f' push origin main`.)

**Chart changes (`/work/HelmCharts`) — deploy on the operator's explicit go** (the hard rule above
applies — a chart deploy hits prd just as a push does). Edit the chart under
`charts/kubecoder/` (and per-stage values under `configs/prd/kubecoder/`); then, once the operator
has said to deploy, from `/work/HelmCharts`, in **one** shell (the env doesn't persist across Bash calls):

```bash
export ANSIBLE_VAULT_PASSWORD_FILE=/work/Ansible/ansible/.vault_pass BAO_CACERT=/work/HelmCharts/homelab-root.crt
cat /etc/ssl/certs/ca-certificates.crt /work/HelmCharts/homelab-root.crt > /tmp/ca-combined.crt
export SSL_CERT_FILE=/tmp/ca-combined.crt REQUESTS_CA_BUNDLE=/tmp/ca-combined.crt
. /work/Ansible/scripts/bao-login.sh        # logs into OpenBao (read-only use here)
. scripts/setup-env.sh prd                  # do NOT pipe these — piping loses the exports
poetry run deploy prd/kubecoder
```

This also applies the chart's terraform-backed storage anchor. Hand back the full deploy output.

**Inspecting the cluster.** `~/.kube/config-prd` is full prd admin; the `development`-namespace
kubeconfig at `/home/ubuntu/claude-kubeconfig.yaml` (context `claude-code`) is writable in that
namespace. Use them freely to read pods/logs/events/services and debug env pods, e.g.
`KUBECONFIG=~/.kube/config-prd kubectl -n <ns> get pods`. The SSH key at
`/work/Obsidian/Attachments/id_ed25519_ansible` reads prd cluster state read-only.

**Still operator-driven:** all **OpenBao / ESO secret** changes (minting, rotating, or adding
catalog entries), and standalone `terraform` / `ansible-playbook` runs for non-KubeCoder infra.
Prepare those, propose the exact command, and wait.

## Issue log (Trello)

Two **shared** boards span every project; KubeCoder's cards are the ones tagged **`KubeCoder`**.

**Track ongoing work on the boards, not in agent-memory.** Use Triage and Kanban to hold the state of
in-flight work instead of `~/.claude` memory files. **You own these boards as much as the operator
does** (within the `KubeCoder` scope): leave comments on cards, clarify or fix a card's text, and
create new cards whenever you want to track work or park something for later. Agent-memory is fine for
a genuine cross-context handoff — targeted instructions for the next session — but not for mirroring
board, slice, or handover *state*, which only creates uncommitted shadow copies that drift.

- **Triage** (https://trello.com/b/ETTRJ8iW/triage) — all incoming, unstructured work: bugs, ideas,
  change requests. Lists **Inbox → Accepted → Later → Won't Do**.
- **Kanban** (https://trello.com/b/QNGUAXri/kanban) — slices only. Lists **To Do → In Progress → Done**.

**MCP ids** (to add or move cards via the Trello MCP): Triage board `6a3d835931a74096c886fdc7` — lists
Inbox `6a3d8360cc19c8b9736ae580`, Accepted `6a3d8369d585f1dc582b70f2`, Later `6a3d836d7c68dcd0f33d5463`,
Won't Do `6a3d836f54d9e97c8e18b9c8`; green `KubeCoder` label `6a3d994eff4dfbda3a8310a3`. Kanban board
`6a3d83955c77073033aeceb5` — lists To Do `6a3d83955c77073033aeced0`, In Progress
`6a3d83955c77073033aeced1`, Done `6a3d83955c77073033aeced2`; green `KubeCoder` label
`6a3d994f49cec2c4b9b10a38`. Intake cards go to the Triage Inbox list with the Triage `KubeCoder` label.

**One owner tag per card = the bare GitHub repo name that owns the work** (from the repo's `origin`,
not the folder name); for everything here that is **`KubeCoder`**. The same tag/colour is mirrored on
both boards. Because the boards are shared, a KubeCoder session acts **only** on `KubeCoder`-tagged
cards — leave other projects' cards alone, and treat untagged cards as not-yet-claimed (don't adopt
them silently). The operator tags cards on intake.

When the user asks to add something, create a card in the Triage **Inbox** tagged `KubeCoder`; when
they ask about outstanding issues, read the `KubeCoder` cards on the Triage board. Flow: items land
in **Inbox** → `/triage` groups them into change-request bundles and moves the source cards **Inbox →
Accepted** (parking deferred items in **Later**, rejected ones in **Won't Do**, archiving only
already-done/duplicate ones) → `/write-slice` archives the source cards and opens **one slice card on
the Kanban board (To Do)** → `/run-slice` moves that card **To Do → In Progress → Done**.

**Card conventions:**
- **Owner tag only** — the project repo label (`KubeCoder`). No type or area labels.
- **Triage cards** are short-term and disposable; the text just needs to make the item obvious later
  — a one-line summary and enough detail to recognise it. Don't over-format.
- **Kanban (slice) cards** — title prefixed with the slice number in brackets (`[NNN] <title>`); a
  short summary with the highlights (not a restatement of the slice); and a pointer to the slice
  folder plus the source-card ids it subsumes. The `KubeCoder` label already shows the repo.

## Push notifications

`python3 scripts/send_message.py --title "<title>" "<message>"` pushes to the operator's
phone via Home Assistant (`HA_URL`/`HA_TOKEN` are projected into `.llmbox` — works as-is).
During slice runs `/run-slice` defines its own notification rules; otherwise notify on
tasks that take or are expected to take **over 10 minutes** (on completion or when blocked),
or when the operator says "let me know" / "notify me".

## cexec — exec into a tool sidecar from the dev container

`cexec <container> <cmd…>` (a worker subcommand on the dev container's PATH; D079) execs into a
sibling **tool sidecar** in the same env pod, ssh-style, against the same `/work` + home. Forms:

- `cexec esp-idf idf.py build` — post-container argv is joined **verbatim with spaces** and run via
  the remote login shell (`bash -lc`); `cexec esp-idf 'idf.py build'` is equivalent.
- `cexec esp-idf -s` — read the script body from **stdin** (mutually exclusive with a command).
- `cexec -t <c> …` forces a PTY on (interactive TUIs like `menuconfig`; the local terminal goes
  raw and is restored on exit); `cexec -T <c> …` forces it off. Default: PTY iff **both** stdin and
  stdout are TTYs. `-t`/`-T`/`-s` are accepted before the container or right after it (`cexec <c> -s`).
- `cexec <c> -- -flagcmd …` — `--` terminates cexec's flags so a remote command may start with `-`.

The cwd is **mirrored** (`cd $PWD` remotely, valid because `/work`+home are identical both sides);
a dev-container-only cwd falls back to the remote home with a stderr warning. Only a **curated env
allowlist** crosses — `TERM`, `COLORTERM`, `LANG`, `LC_*` — so projected secrets (`GH_TOKEN`, the
control token) never reach the tool image. The remote exit code passes through verbatim; transport
failure → 125, cexec setup/usage error → 255. **No reconnect** — a dropped stream ends the command.

## When in doubt

The operator prefers clarifying questions over silent assumptions. If a decision has
downstream consequences, ask before acting.
