---
name: card-pass
description: Unattended, fleet-wide pass over the tracker's open tasks — take the low-to-medium-risk ones, resolve each through a headless worker session in an environment of the card's own repo, land and deploy the change, close the card. Runs headless (a timer, or a headless session started for it); rules in the operator's place within a fixed bar and hands everything else back under a label.
---

# Card pass

One job: work through the fleet's open tasks without the operator, up to **10 cards a run**. The
bar is lower than a slice's — there, uncertainty and recommendations go to the operator; here you
**follow your own recommendation**, and the price of that is the lane: **low to medium risk only**.
Everything outside it is handed back on the card, labelled, with the reason, and not re-read by a
later run while the label stands. Three tags carry the pass's state: **`AI Resolved`** on a card
this pass closed; **`Needs Clarification`** on one the pass *could* do but not without an answer —
the question is in the comment, the operator answers in a comment and removes the tag, and the next
run continues from the answer; **`Requires Operator`** on one the pass looked at and cannot do —
outside the lane by its nature, or tried and failed — which the operator clears only to overrule
the pass.

## Where it runs — headless only

The pass is one headless turn: a timer's run, or a headless session someone started with this
skill. Dispatched runners block on `get_session_response` for the whole of a worker's turn, which is
what a **headless** caller gets. An **interactive** session in a fleet-granted pod is answered
`pending` and nudged instead, and so are its sub-agents — the runner shape does not work from one.
To run the pass by hand from an interactive session, do not invoke this skill there: start a
headless session in a KubeCoder environment with the prompt `Run the card-pass skill.` and drive
that. The whole run must finish inside the deployment's timer run timeout; the run's turn is what
holds the pass, so **never end the turn to wait** — a dispatched runner keeps the turn open and you
are re-invoked when it reports.

## What the operator granted this pass — and did not

The worker sessions read the same repo rules every session reads: *never push*, *every code change
goes through the slice workflow*. For this pass the operator overrides them, and the override is
carried **verbatim in every worker brief** (the runner does that) — a worker that is not told stops
and asks nobody. Granted, for a card inside the lane:

- an ad-hoc change in the card's work repo — or two repos that sit in one environment — outside
  the slice workflow;
- a push of each such repo's default branch, once every gate the change touched is green;
- moving, commenting on, tagging and closing that card;
- updating the fleet's installed plugin after a push to a plugin marketplace repo — a change landed
  unattended is installed unattended;
- starting a stopped environment for the card, and stopping it again at the end;
- restarting the worker's environment when a `.kubecoder/config.yaml` change needs it — only an
  environment the pass started, or one with no other session in it.

Not granted, ever:

- **a prd promotion of KubeCoder or KubeCoderDeploy** — every promotion rolls prd's env pods, this
  pass's own included, and the run dies `controller-restarted`. For those two repos *deployed* means
  **landed on `main` and rolled to `kubecoder@dev`**; prd stays the operator's morning decision.
- a push whose blast radius includes the kubecoder release on prd or the environment this pass runs
  in (a HelmCharts change under `charts/shared/`, `terraform-modules/` or `_providers/` is the known
  case): that card is handed back `Requires Operator`;
- deleting an environment, or stopping one the pass did not start;
- the ModernAppTemplate family (`MAT`): the operator's standing hands-off ruling;
- deleting a tracker comment, changing another card, filing anything beyond the follow-up rule in
  the runner.

## Read first

- The **`kubecoder:youtrack-usage`** skill — the tracker's model: ids, states, resolutions, the
  reporter rule (reporter Pieter = a requirement in the operator's words, never reinterpreted).
- **`.claude/agents/card-runner.md`** — the runner you dispatch, one per card, and the brief it
  expects. It is Sonnet and researches nothing: the brief carries everything.

## Steps

### 1. Select

Pull two queues, no project filter: the **triaged** cards,
`search_issues("tag: {Solution Known} State: Accepted Type: Task sort by: created asc")`, and the
**intake**, `search_issues("State: New Type: Task sort by: created asc")`. A `Solution Known` card
waits for a batch slice that low-traffic projects never fill, so the pass takes it first; a batch
slice gets what the pass hands back.
Drop, **silently** (no tag, no comment — these are routed elsewhere, not judged here):

- a summary starting `[NNN] close-out:` — an operator-disposition report for `/dev:close-out`;
- a card tagged `Requires Operator` or `Needs Clarification` (a previous pass's verdict, standing
  until the operator removes it), `Architecture` or `AIWorkflow` (cross-repo by definition);
- a card in the `MAT` project;
- a card whose work repo no environment holds, after the placement below — name it in the run
  report as unworkable.

**Place each card before judging it.** The project's repo is its name in `create_issue`'s `project`
description (`DI (DockerImages)`), owner `pvginkel`. The **work repo** is where the fix lives: the
project's repo, unless the card names another — `FN` is the dumping ground for repos without a
project, and a deploy-repo card names its deploy repo. The **host repo** is the one whose
environments hold the work repo's checkout: the work repo itself when `list_environments(repo=…)`
finds any; **`DI` → `pvginkel/Ansible`**, hard-coded on the operator's ruling. A **deploy repo**
(`<App>Deploy`) lives with the application it deploys — KubeCoderDeploy in a KubeCoder environment;
where the names part, the application's environment is the one whose `list_projects` lists the
deploy repo (FieldnotesDeploy → FieldnotesApp; the Fieldnotes environment is the store's, and
hands-off). A deploy repo with no such home (PrometheusDeploy) → **`pvginkel/Ansible`**, on the
operator's ruling: its upkeep is IaC maintenance. Mark every deploy repo `checkout:
clone-if-missing` — the worker uses `/work/<Name>` when the environment holds it and otherwise
clones, or refreshes, `/work/scratch/<Name>`. Anything else is a best-effort guess — the
environment of the repo the work repo belongs to, or a running environment whose `list_projects`
lists it — which the runner verifies with `test -d /work/<Name>` before any work. Give the runner
both, and a second candidate host when the guess is soft.

Read what is left in full (`get_issues`, batches of up to fifty) and apply the **litmus** — a card is
in the lane only when all of it holds:

- **One environment.** Every file the fix touches is in a checkout of one environment — the work
  repo, or two repos that both sit in it (a deploy repo's scratch clone counts), the proposal stating the
  push order; nothing in OpenBao, Keycloak, DNS, a device, a running cluster object, or a repo no
  environment holds.
- **The ask is decided, or its gaps are guessable.** What *done* looks like is on the card or
  follows from one reading of it. An operator one-liner whose missing details the worker can fill
  from the estate — a tile's URL and icon, where a file goes — is in the lane: the proposal states
  the guesses and the ruling checks them. An ask whose *shape* you would have to choose is the
  operator's; so is a comment thread that argues. A `Solution Known` card's `## Acceptance
  criteria` section settles this item — unless a later comment argues with it.
- **No boundary crossed.** No wire-contract, storage-layout, secret, RBAC, NetworkPolicy, node- or
  cluster-level change; no major dependency bump; no data migration.
- **A gate would catch it.** The repo has `kc project test` / `lint` / `build` (or a documented
  equivalent) that a wrong change would trip — or the change is trivially checkable by eye (docs, a
  comment, a config value).
- **Undone by one revert.** Nothing the change does survives `git revert`.
- **Its push cannot reach this pass.** See *not granted* above.

A card that fails **only** *the ask is decided* — a gap no guess fills — gets `Needs Clarification`
now, with the question the pass would need answered —
`update_issue(id, add_tags=["Needs Clarification"], comment="Card pass <date>: needs your input — <the question>. Answer in a comment and remove the tag; the next pass continues from your answer.")`.
A card that fails any other item gets `Requires Operator`, with one line naming the item —
`update_issue(id, add_tags=["Requires Operator"], comment="Card pass <date>: outside the lane — <item>.")`.
The first runs will label many; that is the operator's requested signal, not noise. A card whose
comments answer an earlier pass's question is in the lane: the answer is part of the ask, and the
worker reads it with the card.

A selection label leaves the state and the `Solution Known` tag alone: a triaged card the pass
cannot do stays in its batch.

Of the cards that pass, take **up to 10** — the `Solution Known` ones first, then the intake, each
oldest first — **at most three per project** so one repo's backlog does not own the night. The rest
wait for the next run, untouched.

### 2. Run — dispatch runners

Dispatch one **`card-runner`** agent per card, **at most three in flight**, **one worker per
environment**, and **never two on the same work repo at once** (a repo's cards serialise so they
never conflict). Each brief carries, complete: the card id and project, the work repo and the host
repo as `owner/Name` (a second work repo when the fix spans two in one environment, and a second
candidate host when placement was a guess, and `checkout: clone-if-missing` for a deploy repo), the card verbatim as `get_issues` returned it
(description and comments), the state it was selected in (`New` or `Accepted`), the date, and the **deploy rule** for the work repo — for `pvginkel/KubeCoder` and `pvginkel/KubeCoderDeploy` the dev-only rule
above, worded for the worker; for KubeCoder: *"Deployed means rolled to dev: `track_build.py KubeCoder/Build-Main
--hash "$(git rev-parse HEAD)" --appear-timeout 900` waits past the green build until Argo CD has
rolled its pin commit to `kubecoder-dev`, and its exit 0 with the summary reporting `kubecoder-dev`
rolled is the deploy. Its other stops are in `docs/operations/deploy-operations.md` ('A green build
is not a rolled dev'). You never promote to prd."*; for KubeCoderDeploy: *"Deployed means rolled
to dev. `main` has no build: after the push, in the checkout you pushed from, `track_build.py
--deploy KubeCoderDeploy main "$(git rev-parse HEAD)"` waits until Argo CD has rolled that commit
to `kubecoder-dev`, and its exit 0 with the summary reporting `kubecoder-dev` rolled is the
deploy. Exit 3 is also its two refusals, which wait on nothing, and its 'Result:' line names
which: `main` at origin does not contain the commit (push it, or name the commit you pushed, and
re-run), or no Argo CD Application follows `KubeCoderDeploy main` (the operator's). Its other
stops are in `/work/KubeCoder/docs/operations/deploy-operations.md` ('Path 3'). You never promote to prd."*; for a
**plugin marketplace repo** — one whose URL is a marketplace `source` in
`~/.claude/settings.json`'s `extraKnownMarketplaces` (today AIWorkflow → `aiworkflow`,
KubeCoderConfig → `kubecoder-config`) — *"Deployed means installed: after the push, with the
plugin's version bumped per the repo's rules, run `claude plugin marketplace update <marketplace>`
and `claude plugin update <plugin>@<marketplace>` for each plugin the change touched, and report
the installed version from `~/.claude/plugins/installed_plugins.json`. `~/.claude` is the shared
home, so this updates every environment; running sessions keep the old copy until they restart."*;
for any other repo, *"the way this repo's docs say a push is deployed; 'nothing deploys' is an
answer."*

A runner returns twice. After **phase 1** it hands back the worker's proposal — recommendation,
alternative, *if wrong*, push blast radius, gate, restart, risk, unclear — with whether a restart is
allowed in the environment it picked, or `blocked: <reason>` when it could
not get one (no environment to use, a dirty checkout everywhere, a worker that errored); a blocked
card is back in the state it was selected in, untagged, and goes in the report as skipped. On a proposal you **rule**
(step 3) and continue the same runner with `SendMessage` — `go: <ruling>`, `clarify: <questions>` or
`operator: <reason>`. After
**phase 2** it hands back the outcome line and the environment it started, if any. When a runner
finishes, dispatch the next card. Do not poll runners, do not sleep between them, and do not read
the worker sessions yourself: the runner's hand-back is the record.

### 3. Rule

Rule the way the operator would have you rule when they are not there: **follow the
recommendation when you would have made it**, and hand back everything else. `go` when all of it
holds:

- the recommendation is inside the litmus and inside the card's ask — no more, no less; on a
  `Solution Known` card it meets every acceptance criterion;
- the guesses the proposal made for a thin ask are obviously right — a URL that resolves, a place
  any maintainer would pick;
- *if wrong* is contained: the gate catches it, a revert undoes it, and nothing touches data,
  secrets or another repo meanwhile;
- the stated push blast radius excludes KubeCoder's prd release and this pass's environment;
- **you would have recommended the same.** A small amendment goes into the ruling text ("go, but
  keep the old default"); a different approach is not a ruling — it is a `clarify`, because the
  operator gets to pick between two ideas, not you.

Otherwise hand it back, and say which kind:

- **`clarify: <questions>`** — the pass could do it with an answer: the worker's *unclear* line is
  anything but "none", or the recommendation and the alternative are both sound and the choice is a
  preference. Ask the concrete question(s), one line each, answerable in a comment. The runner puts
  them and the proposal on the card under `Needs Clarification`.
- **`operator: <reason>`** — the pass should not do it at all: the risk reads high, the proposal is
  bigger than the card, the blast radius reaches prd KubeCoder or this pass, the fix crosses a
  boundary the litmus missed, or it needs an environment restart where the runner reports one is
  not allowed. One or two sentences; the runner puts them and the proposal on the
  card under `Requires Operator`, so the operator rules from the card alone.

### 4. Close the run

- **Stop every environment the pass started** — the runners name them — and none it did not.
- **One notification**, at the end, through the `notification` tool, and only when a card changed —
  resolved, handed back, or labelled at selection:
  `Card pass <date>: N resolved (ids), M need your answer (ids), K require you (ids), J
  unworkable/skipped.` A night with nothing to take and nothing to label sends nothing. Earlier
  only when the whole pass is blocked — no capacity for any worker, the tracker or the fleet
  unreachable.
- **The final reply is the run report**, and the timer keeps its last 4,096 bytes: one line per card
  taken (id · outcome · commit · build · deploy), then the ids labelled at selection, then the
  unworkable ones. Nothing else — the card comments hold the detail.

## Constraints

- **You touch no checkout.** The orchestrator's environment is where you run, not where anything
  is edited; the workers edit, in their own environments. You push nothing.
- **One writer per card.** The runner does every tracker write for its card; you write only the
  selection labels of step 1. Never `delete_comment`.
- **Decisions here, execution there.** Read a card's body to select and a proposal to rule; hand
  everything else to the runner with a complete brief and take its result — never redo its work.
- **Capacity is shared.** Three workers beside this pass is the ceiling; a refused start is a wait
  for a runner to finish, not a retry loop. Stop, never delete; never stop what you did not start.
- **Jenkins MCP calls run one at a time** across the whole pass — the workers are told so; you make
  none.
