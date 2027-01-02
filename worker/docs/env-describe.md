# `kc env describe` — the per-env rundown

`kc env describe` is the read-only command an agent runs to learn what its environment is and what
it can do (D186). It **joins two halves, split by nature rather than by convenience**: every fact
the pod was *composed* with comes off the pod's own mounted `env.json`, and only what the controller
alone knows is self-read — that, and the repos the environment declares and its capacity exemption.
Beside that self-read it makes one more read, the controller's image drift, which only ever adds a
warning ([below](#the-image-warning-an-image-on-an-older-digest)).

That split is what makes the rundown a uniform picture of **this pod**. The env ConfigMap is written
only immediately before the pod that mounts it is created (D260,
[env-configmap.md](../../controller/docs/kubernetes/env-configmap.md)), whereas the controller's
projection re-reads the repo's `.kubecoder/config.yaml` on every read
([reconcile-from-cluster.md](../../controller/docs/state/reconcile-from-cluster.md), D045). So a
config edit still waiting on a restart reaches the fleet-facing surfaces at once and this command's
picture of the pod not at all: it reports what is running, never what is merely written down. The
**declared repos** and the **capacity exemption** report the file instead
([below](#the-declared-repos-configyaml-as-it-stands-now)).

## The compose-time half: the pod's own `env.json`

### The instruction fields (D147)

A single free-text `instructions` model records what an environment can do. Two feeds carry it, both
read straight from the mounted `env.json`:

- **`preamble.instructions`** — the env-level blurb; an empty string carries no lead paragraph.
- **`instructionSections`** — an ordered `{name, instructions}` list. The controller emits one entry
  per **in-use** service or tool whose resolved `instructions` is non-empty, in a deterministic order;
  the projection lives in the controller's
  [pod-composition doc](../../controller/docs/kubernetes/pod-composition.md).

The text is **static** — no parameterisation and no templating, because ports and commands are
fixed. Instruction text lives only on the shared catalog entry or an inline tool, never on the
per-repo selectors, and changing it is **not** a restart trigger.

These fields do not reach the eager preamble; the preamble carries a short pointer instead
([setup/claude-md-template.md](setup/claude-md-template.md)).

### The composed facts

Beside the blurbs, the same file carries what this pod was built with: the **application ports**,
the **composed service list** with the ports each publishes and the memory limit its container was
composed with, the **memory limit** the dev container runs under, the **host** the env is reached at
and its **DNS name**, the **image-builder** flag, and the three composed capability flags — the
github grant level, fleet reach and the Samba `/work` sidecar. The two port shapes are surface ①'s
own, out of the same derivation the env card is projected from, so the pod's picture of a port and
the fleet's cannot differ in type or URL
([env-configmap.md](../../controller/docs/kubernetes/env-configmap.md)). A `url` the file omits
means the port is not URL-addressable — an L4 port — or that the env was reached at nothing when the
pod was composed, which `reached at:` then says too.

An instruction section's ports come from the **composed** service that shares its name; a tool with no
service ports gets none.

## The live half: the env self-read

The command reads `GET /environments/{envId}` with this env's self-action token (D184) for what only
the controller knows: the **status** and where pod-start **setup** stands beside it
([below](#the-status-line-setup-beside-running-d303)), the environment's **mode**, its display
**name**, its **issues channel**, the two lifecycle capabilities (code-tunnel and sshd), and each
composed service's **readiness** and **last termination**. The self-read is required either way —
an unreachable controller is exit 1 with no output, even though most of the rundown is local.

The service list is the pod's, each entry with its memory limit, and the state and last termination
are the controller's, joined by name. A service the self-read names but the pod does not carry renders
nowhere; a composed service the self-read does not name renders `(none)` for its state and carries no
termination, which is real rather than defensive — the controller re-derives its list from the
on-disk config, so a service removed there leaves the pod still carrying it with nothing live to say
about it.

The **last termination** is the pod's own record of how the service's container last stopped — its
`reason` token (`OOMKilled`, `Error`, `Completed`), `exitCode` and `finishedAt`, each null where the
pod reported none — and is null for a container that has not terminated since its pod was created. It
is what tells a kill: `state` is the pod's readiness, the same on every entry, and says nothing about
one container. `finishedAt` is when that run ended, passed through as the RFC 3339 string the
controller sent. The limit beside it is the one the container was composed with — the catalog
container's, or the selector's `resources` override — which is why it comes off the file rather
than the wire.

The mode and the issues are what let an agent inside the pod learn *why* the rundown looks the way it
does. An environment in [recovery mode](../../controller/docs/lifecycle/recovery-mode.md) is running
a minimal stand-in pod, so `repos:` names the primary repo alone and every other section below the
header reads `(none)` — and the one error entry the controller derives from the mode, carrying the
refusal verbatim, is the only thing that says so.
Both are rendered **generically**: nothing selects an entry by title and nothing parses a detail
(D165).

Dev credentials appear **only** where the operator-authored blurb already carries them. There is no
structured credentials field, and nothing is sourced from a Secret.

## The declared repos: `config.yaml` as it stands now

The self-read also carries the repos the environment declares — the controller's `repos` list on the
`Environment` record ([controller-api.md](../../docs/api/controller-api.md)) — and the command
projects it one-to-one: one `{url, dir, shared, ref}` entry per repo, the **primary first** with
`shared: false`, then each `repos:` extra of `.kubecoder/config.yaml` in declared order. `dir` is the
**absolute in-pod checkout directory**, never the file's relative `path`; for a shared repo it is
where the pod mounts the project's clone. `ref` is `null` where the file names none.

This block is **not** a picture of this pod, and neither is the capacity exemption below. The
controller reads the list live off
`config.yaml` on every read, so it answers "does this environment check out `github.com/o/r`?" the
moment the file says so: after an edit it **runs ahead of the restart** that applies it, and can
name a repo the pod does not check out yet — or no longer name one it still does. It is deliberately
not the pod's composed `repoDirs`, which is what the remote project commands fan out over
([api/surface-3.md](api/surface-3.md)); in that window the two may differ. An environment with no
readable `config.yaml` — recovery mode included — lists its primary repo alone.

The **capacity exemption** — the self-read's `capabilities.capacityExempt.enabled` — is the same
kind of fact. The controller resolves it from `config.yaml` as it stands now and composes no pod
from it, so it is the value the admission gate applies at this moment, and an edit to the key shows
from the next run with no restart
([admission.md](../../controller/docs/lifecycle/admission.md#a-capacity-exempt-env-holds-no-slot-d290)).
An environment with no readable `config.yaml` reads it `false`.

## The config.yaml warning: changed since startup

Because the rest of the rundown is a picture of the pod, an edit still waiting on a restart would
otherwise go unremarked. So the worker daemon records the SHA-256 of the primary repo's
`.kubecoder/config.yaml` at startup, in `/run/kubecoder/config-hash` (`internal/confighash`), and the
command compares the file as it stands now against it. When they differ, the human render prints one
generic line directly above `issues:` — *The config.yaml file has changed since startup. Run kc env
restart to apply any changes.* — without saying what changed or whether the change matters.

The record is written only when absent, on the per-pod `/run/kubecoder` emptyDir: a worker restart
inside the same pod keeps the hash the pod started with, and a new pod records afresh. A
`config.yaml` missing at startup records nothing, and with no record there is no warning; one
recorded and since removed counts as changed. `--output=json` does not carry the warning.

## The image warning: an image on an older digest

An environment's facility images are composed by the digest their tag resolved to at the pod's start
(D274), so a build pushed since then reaches it only at its next start. After a good self-read, the
human render also asks the controller's `GET /environments/{envId}/image-drift` with the same token
([controller-api.md](../../docs/api/controller-api.md)), and prints one line above `issues:`, under
the config.yaml warning, for each image it names as stale. A container's reads
`The <container> container runs an older image than <image> now resolves to. Run kc env restart to pick it up.`,
and an image volume's
`The <volume> image volume, the deployment's local-home image mounted at .local, holds an older image than <image> now resolves to. Run kc env restart to pick it up.`
The volume line states the local-home fact for any `image-volume` row, because the contract names that
volume as the only one compared. The controller asks the registry as the call comes in, under its 5 s lookup budget, so a describe in an
environment whose registry does not answer takes about that much longer.

Any answer short of a decoded `200` prints nothing: a registry that does not answer (the images
come back `unchecked`, a list `kc` does not decode), an older controller's `404`, a fault, or the client's 10 s timeout. The
warning is a hint, never a reason for describe to fail. `--output=json` does not ask for it at all.

## The status line: setup beside `running` (D303)

The self-read's `setup` blob and `setupRunning` flag ride the same document, and the command decodes
them too — each step's name and status, and the flag. The status line of a `running` environment
carries where pod-start setup stands: `running, setting up: <step>` while a step runs,
`running, setting up` between two steps, `running` once setup has ended, `running, setup failed`
once it ended with a failed step, and `running, setup not reported yet` before the worker's first
report. Any other status prints alone. `kc status`'s environment line prints the same text: both
take it from one derivation on the decoded `Environment` (`internal/controllerclient`,
`SetupState` and `StatusText`), so the two commands cannot disagree.

The setup state is an attribute **beside** the status, never a value of it. The advisory phase gates
no readiness ([setup/advisory.md](setup/advisory.md)), so the environment is usable while setup runs
and stays so when a step fails, and the controller's `status` is a pure function of the record and
the live pod ([status-derivation.md](../../controller/docs/state/status-derivation.md), D012). So the
controller keeps answering `running` and `kc` alone reports setup beside it, from facts the self-read
already carried. `--output=json` keeps `status` and adds `setup`, derived whatever the status:

- `running` while `setupRunning` is true, a step that already failed included — the sequence carries
  on past a failure;
- else `not-reported` when the self-read carries no setup blob: the controller holds no report from
  this pod's worker, and the sequence may not have begun, so reading it as done would tell a session
  setup is over before it started;
- else `failed` when a step failed, and `done` otherwise.

A failure is read off the steps. The blob's `overall` is deliberately not decoded: it reads `failed`
from the first failed step while later steps still run, and `succeeded` in every gap between two
steps, so it says neither that setup has ended nor that it is running. The step named is the last
one whose status is `running`; `setupRunning` with no blob reads running with no step named.

## Output

The human render is sectioned: a header block (name, the status line, `mode:`, memory limit,
`reached at:`), then the `issues:` block, then the capabilities, the env-level instructions, the
three joined sections, and last the `repos:` block — one line per repo, its `dir` and `url` followed
by a `(shared, ref …)` note carrying whichever of the two applies. `fleet-admin` renders as a bare
`enabled`/`disabled` — composition already resolved the environment's ask against what the
deployment can hand it, so one word is the whole answer
([fleet-admin.md](../../docs/platform/fleet-admin.md)). `capacity-exempt`, on the line after it, is
a bare `enabled`/`disabled` too. The two worker-derived capabilities — code-tunnel and sshd — share
one projection, a lifecycle state plus the controller's link where the snapshot carries one, so they
render identically and `(none)` means the controller sent no such block at all. For sshd that is
distinct from `disabled`, which is a pod carrying no daemon. The deployment-wide `enabled` flag is
deliberately not decoded: the state already answers the in-pod reader's question, and showing both
would be two switches for one capability.

`capabilities:` splits **leaf by leaf** across the two sources — the three composed grants off the
file, the capacity exemption and the two lifecycle states off the wire — and each leaf's
disposition, where it lands in both forms and which source supplies it, is recorded in a fixture
shared with the contracts package, with a gate holding the command to it: a capability the contract
gains cannot quietly stop appearing here, and neither form may carry anything the fixture does not
claim
([capabilities-inventory.md](../../packages/kubecoder-contracts/docs/capabilities-inventory.md)).

The three joined sections are the tool/service blurbs, the composed services, and the application
ports. Each service prints with its state, then `memory limit:` always and `last termination:` only
where there is one — the parts the pod reported, in a fixed order
(`OOMKilled, exit code 137, finished 2026-11-12T08:15:30Z`), or `(none)` where it reported none of
them. Where the pod carries the **image builder**, it is named under
`tools & services` after the D147 blurbs — the controller pins that list's order and this entry is
not on it — with a blurb of kc's own, because the builder is in neither catalog and so has an
`instructions` field nowhere ([image-builder.md](../../docs/platform/image-builder.md)). A block
holding only the builder is not `(none)`. Under `--output=json` it is a bare `imageBuilder` flag
rather than a `sections` entry, `sections` being where the operator-authored blurbs live. The issues
block sits directly under the header, ahead of the rundown it explains, and renders `(none)` when the
channel is empty, like every other section.

Every instruction blurb — the env-level one and each section's — is **folded** on the way out, under
the indent it renders at ([cli-text-fold.md](cli-text-fold.md)). An issue's `detail` is the one body
here that is **not** folded: it is the controller's own refusal text and prints whole.
`--output=json` carries the source of both, folded by nothing.

`--output=json` emits **kc's own projected view**, not the raw controller `Environment` — a
deliberately narrower shape that excludes the pod's composed `repoDirs` and packages, carries the
declared repos as `repos: [{url, dir, shared, ref}]`, and carries `mode`, `issues[]` and `repos[]`
in the same positions the human render puts them. It has `host` and `dnsName` both, each `null`
where there is none: the human render says the host alone, and a program that wants the name reads
it there. Each service there carries `memoryLimit` and `lastTermination` (`{reason, exitCode,
finishedAt}`, or null), and `setup` sits beside `status`. The decision logic lives in
`internal/envdescribecli`; the worker-local tolerant decode of the controller's document is in
`internal/controllerclient` ([contracts.md](contracts.md)).

Exit codes and the shared controller-facing shape: [cli-exit-codes.md](cli-exit-codes.md).
