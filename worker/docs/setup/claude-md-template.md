# The CLAUDE.md preamble template

The in-pod Claude's per-env preamble is rendered from **one editable template** with capability
conditionals, not from snippets combined in code (D035, D054). The operator maintains the template;
the worker only fills it — it computes none of the flags it is handed (D003).

`internal/claudemd` owns the render: `templates/CLAUDE.md.tmpl` is a `text/template` embedded via
`//go:embed`, and `Render(ctx)` executes it against a `Context` and returns markdown. The `Context`
carries `EnvId`, `Cwd`, `GithubLevel` (`none`/`rw`), `Kubeconfigs` — the files the controller
projected under `~/.kube` for this env, in projection order, each a bare `File` name plus the
deployment's own `Description` of what it grants (D085) — `ImageBuilder`, `FleetAdmin`, and
`ManualURL`. An entry
is a `claudemd.Kubeconfig`, not the contracts type: like `GithubLevel`'s plain `string`, the package keeps
a flat view of the wire model and maps into it at the seam (`setup.claudeMdContext`). That mapping is
pinned by `internal/setup`'s own `TestRenderCarriesProjectedKubeconfigsIntoClaudeMd`, which drives
`RenderPolicy` from a config and reads the rendered file: everything in this package's
tests builds a `Context` directly, so a seam that dropped a field would render cleanly and be caught
nowhere.

`ManualURL` is the operator manual's address as the controller stamped it on this pod
(`KUBECODER_MANUAL_URL`). It is no mode's `Config` field and no path passes it through `Load`
([../config-input.md](../config-input.md)): `setup.claudeMdContext` reads it from the process
environment at the seam, which makes the preamble a fourth renderer of that address beside the three
that render the `kc` help footer ([../cli-tree.md](../cli-tree.md#help)). It is never a literal in
the template — the manual is served at whatever address the deployment publishes, so a hard-coded one
is false wherever that is not it — and a pod carrying none renders no pointer at all rather than one
without a target, the absence behaviour the help footer already has.

`Context.CodeTunnelAutoStart` is read by **no** template. The tunnel prose it gated was cut, and the
field is retained by operator decision — an unused template parameter is not worth the churn. A reader
who finds it with zero readers is looking at a deliberate trade-off, not dead code awaiting a sweep.

## Where it renders

The target is the container-local Managed-memory path **`/etc/claude-code/CLAUDE.md`** (D137), which
Claude Code loads as system/enterprise memory for every session. The per-pod, unshared mount there is
what keeps one env's preamble out of every other env — the shared home cannot give that — and it is
read-only to the dev container, so a session cannot edit its own preamble.

The directory is an injectable seam: `Config.ManagedClaudeMdDir`, defaulted from the single-literal
`DefaultManagedClaudeMdDir` const and overridden to a `t.TempDir()` in tests (mirroring `EnvNamePath`,
see [../config-input.md](../config-input.md)). `setup.RenderPolicy` owns the write — `MkdirAll` the
directory, then `CLAUDE.md` at `0644` — and runs in the init container that renders the managed
policy before the dev container starts. The preamble does not have the directory to itself: the
worker's hook registrations render beside it as `managed-settings.json` (D235), with the two hook
scripts they run, and a granted environment's adapter registration as `fleet-mcp.json`. Only the
`settings.json` the worker merges one flag into stays under `~/.claude`
(see [claude-launch.md](claude-launch.md)).

## The sections it renders

| Section | Varies on |
| --- | --- |
| `# Environment: <envId>` + the `/work/<cwd>` working directory | `EnvId`, `Cwd` |
| `## GitHub access` | `GithubLevel` — the test is `eq .GithubLevel "rw"`, so `rw` states push works, leaving whether to push to the repo's conventions and the operator, and **every other value** takes the else branch: no credentials, network git will fail |
| `## Kubernetes access` | `EnvId` names `KUBECODER_ENVIRONMENT_ID`; `Kubeconfigs` gates the inventory below — one bullet per projected entry, wrapped in kubectl's mechanism prose, and nothing at all when the list is empty |
| `## KubeCoder fleet access` | `FleetAdmin` — the whole section is present only in an environment holding the capability, and absent everywhere else ([../../../docs/platform/fleet-admin.md](../../../docs/platform/fleet-admin.md)) |
| `## Commits & notifications` | nothing — fixed text |
| `## Sub-agents` | nothing — fixed text |
| `## Waiting on work` | nothing — fixed text |
| `## Tooling` | `ImageBuilder` — the `kaniko` bullet is present only in an environment that has a builder; `ManualURL` — the closing manual pointer is present only on a pod stamped with an address; the rest is fixed text |

The Kubernetes-access section is the **kubeconfig inventory** and nothing else: the files under
`~/.kube`, mounted identically in this container and in every tool container — the D117 parity that
makes `--kubeconfig ~/.kube/…` valid from either side — one bullet per file, carrying that entry's
`Description` verbatim with nothing appended, in projection order. The only prose around the list is
kubectl's mechanism, and which sentence it gets depends on the list: where the entries include one
named `config`, the paragraph says `~/.kube/config` is the file read when no `--kubeconfig` flag is
passed and that no other file is merged into `KUBECONFIG`; where they do not, it says none of the
files here is the default and each is used only by passing `--kubeconfig` explicitly. The switch is
`Context.DefaultKubeconfigDeclared()`, a method over `Kubeconfigs` rather than a field of its own, so
it cannot drift from the entry list it describes.

So the section asserts no cluster, context or namespace of its own, and no file the pod does not
have: everything deployment-specific arrives as a description the worker renders and does not
compose, and the one file name in its fixed prose — `~/.kube/config`, kubectl's own default path —
is named only in the branch that renders where the deployment declared such an entry. That is the
same rule that keeps a toolchain name and a command sample out of it: the preamble renders into
every environment whatever that environment declares, so a name asserted here is false wherever it
is not declared (D217,
[toolchain-scope.md](../../../docs/conventions/toolchain-scope.md)). With no entries the whole
paragraph is omitted, mechanism sentences included — an environment whose deployment declared no
kubeconfig has nothing under `~/.kube` to say anything about — leaving the
`KUBECODER_ENVIRONMENT_ID` sentence alone under the header. What kube tooling an environment actually
has is therefore a pull surface — `kc env describe` (D147), which the `## Tooling` block advertises.

Four `render_test.go` assertions hold that where the goldens cannot, `-update` being free to bless a
return:

- `TestKubeconfigSectionAssertsNoClusterOfItsOwn` renders a synthetic single entry and fails on
  `dev`, `prd`, `development`, `elevated`, `read-only`, `cluster` or either homelab write-file name
  appearing in the section.
- `TestKubeconfigDefaultOnlyWhereDeclared` covers both branches of the mechanism prose: the default
  sentence renders where an entry named `config` was declared, and a deployment declaring `alpha` and
  `beta` alone gets a section naming neither `~/.kube/config` nor a default it does not have.
- `TestKubeconfigNoneOmitsParagraph` renders the zero-entry context and fails on `~/.kube`,
  `--kubeconfig`, `KUBECONFIG` or the word `kubeconfig` surviving it, while requiring the env-var
  sentence.
- `TestNoToolchainNamedInShippedPreamble` holds three literals over the whole capability matrix:
  `track_build.py` appears nowhere, every `cexec` in the render is followed by a `<` placeholder, and
  the Kubernetes-access section contains neither the word `cexec` nor the word `toolchain` — `cexec`
  is documented once, under `## Tooling`. A command asserted to be on `PATH` is the same class of
  claim as a toolchain: KubeCoder ships neither, so the preamble may name neither. Prose that named a
  toolchain in some other shape would pass it.

## What earns an eager slot

The preamble is **eager**: Claude Code loads it as memory for every session on every pod, so each line
costs tokens whether or not it is ever read. What earns that cost is what an agent must be told
**unprompted** — what this env is, what access it has, and how to behave without being asked. Bulk
reference material an agent needs only occasionally does not: no tracker conventions, no dump of
the manual, no full `kc` command reference. What earns an eager line is the **pointer** to that material, never the material itself — one line naming where it lives is short,
and naming where the omitted detail lives is what makes omitting it safe.

`render_test.go`'s `TestTrimmedReferenceMaterialAbsent` asserts that material's **absence** directly,
over every context in the capability matrix. The goldens cannot express the intent — `-update` would
silently bless a return.

Four fixed sections survive that rule because all four are unprompted behaviour, which must not
depend on a skill's description happening to trigger (the conditional fleet-access section is
unprompted behaviour on the same footing, in the environments that render it):

- **`## Commits & notifications`** — the commit strategy, a tip for a working tree another session
  may share (stage nothing until the commit, commit by path, so a pathless commit cannot take staged
  changes), the ruling that a change swept into the wrong commit in a specs repo is never a problem,
  when to ask before acting, plus how and when to reach the operator. Claude Code's own system prompt
  carries the ask-first sentence for some models and not for others, so the preamble states it for
  every session. The mechanism is the worker-hosted **`notification` MCP tool** (see
  [../api/mcp-server.md](../api/mcp-server.md)),
  never the host-only `send_message` script, which does not exist in a pod. Mechanism and trigger rule
  are stated together: an agent that knows *how* to notify but not *when* either never notifies or spams.
- **`## Sub-agents`** — the mechanics every session that dispatches one needs: a sub-agent's
  findings come back in its final message, never a report file (Claude Code refuses a sub-agent's
  write of one), and none is dispatched to review the session's own work. It carries **no
  instruction to delegate**: the preamble reaches every session in the pod, a role the AI
  workflow's loops dispatch included, which does its work itself. The operator injects delegation
  prose into the top-level sessions it is meant for, from the shared home. It names no plugin
  agent: how to brief one, and the review that follows its edits, are in that agent's own
  description, which the dispatcher sees in the agent listing.
- **`## Waiting on work`** — how to wait for work that reports back: a backgrounded command and a
  dispatched sub-agent both re-invoke the session when they finish, so ending the turn *is* the wait
  — headless exactly as interactive, which the headless engine's stdin-open turn (`turn.go`'s
  tracker) exists to make true. The second paragraph is the one way that fails: a backgrounded
  command that never exits, which has no deadline left and parks the session until whoever waits
  on it gives up — a dispatching script's cap, headless. A reviewer that backgrounded a mutation
  run that hung, then ended its turn on this section's word, left the run loop waiting out its
  hour; the rule was right and the command was not, so the paragraph asks for an outer
  `timeout(1)` on anything that can hang. Unprompted again, and unprompted at the worst
  moment — the choice is made the instant work is launched, with nothing to trigger a skill. The
  third paragraph names the hand-waited cases — a purpose-built waiter, and `kill -0` on a captured
  pid — and is what keeps the ban from being improvised around: a prohibition with no legitimate wait
  beside it is how the `pgrep -f` self-match spin got written. The first is a **category** rather
  than a command name — which waiters an environment has is its own configuration — while `kill -0`
  needs nothing and is true everywhere. It closes on `pkill -f`, whose match does harm outside the
  session too: Claude Code's wrapper around a Bash command holds the command's text, and the pod's
  containers share one process namespace, so one session's `pkill -f 'while :; do'` also ended the
  command another session was waiting with. The fourth paragraph answers the reminder Claude Code adds
  after a slow command, and quotes it so a session knows which one is meant. The reminder asks for
  slow commands to finish sooner and for test suites to be split and run at the same time. Sessions
  that took it to be about a wait on a run loop or a lock cut that wait from most of an hour to ten
  seconds, each return a full read of the conversation; one that takes it to be about tests runs
  suites side by side in a project that serialises them. The fifth paragraph is for the reader the
  first does not fit,
  a sub-agent: its ended turn is its report and the WAITING nudge never reaches it, so it runs a long
  command in the foreground under `timeout(1)` rather than fall back, as one with a backgrounded
  Playwright run did, on the hand-built waiter the third paragraph forbids. This is the **single** copy of a rule that used to be
  restated in four places across this repo and the dev plugin, none of which covered sub-agents —
  `render_test.go`'s `TestWaitingOnWork` is what those out-of-repo readers now lean on.
- **`## Tooling`** (D187) — a few fixed lines naming the commands that wrap the environment (`kc`,
  `kc project`, `kc env describe`, `kc timer`, `cexec`), closed by one line sending the agent to the
  operator manual for everything past them. Every command it names is one KubeCoder itself ships, so the block
  asserts nothing about the environment's configuration.

The `## Tooling` block is the deliberate carve-out to the omission policy, and its closing line is
the pointer that pays for it. It aims at the **manual's own front page** at `ManualURL` — the same
address `kc --help` prints — rather than at `llms.txt` or the bulk `llms-full.txt` dump, which is the
material the eager rule exists to keep out; the manual's index is what a lazily-reading agent can
follow from cheaply.

It aims at the manual rather than at an operator Agent Skill because a skill needs no pointer: the
agent harness lists every installed skill with its description whatever the preamble says, so naming
one adds nothing where it is installed and dangles where it is not. Skills are operator content
outside the product (D162, [operator-skills.md](../../../docs/platform/operator-skills.md)); the
manual ships with KubeCoder and covers what the pointer promises — `config.yaml`, `project.yaml`, the
`kc` CLI and lifecycle each have a page of their own.

The per-service and per-tool instruction blurbs are **not** in the preamble; they are surfaced by
`kc env describe` ([../env-describe.md](../env-describe.md)). Two capabilities are taught here as
well, and deliberately so — for both, the reason is that the rundown is a command the agent may never
run. The **image builder** has no catalog entry and so no `instructions` field to ride; the rundown
names it in kc's own words, and this preamble is what makes the `kaniko` command discoverable without
being asked for ([image-builder-client.md](../image-builder-client.md)). **Fleet access** is taught
here because the tools themselves arrive silently, registered into the session by `--mcp-config`: the
preamble is what tells the agent the reach is fleet-wide and that another environment is someone
else's workspace, and an unprompted caution does not belong behind a command. It also says which
timer surface to reach for — `kc timer` for the environment's own project, the adapter's
`create_timer` for any other ([timer-cli.md](../timer-cli.md)) — since such an environment holds
both. What one fleet call means — the wait levels and budget, how long to let it hold the turn, an
expired wait, the reply shapes — is not taught here: it is in that tool's description, which the
agent reads before it can make the call. Nor is what to do when a drive call is refused while an
environment restarts: that next step rides the refusal's own text, which the agent reads when it
meets it ([error-mapping.md](../../../mcp-server/docs/error-mapping.md)). Both are a knowing
departure from the D147 split rather than drift back into it.

## Goldens

`TestGoldenByteEqual` pins the render byte-for-byte over two axes. `GithubLevel` gives
`testdata/claude_md_{rw,none}.golden`, both carrying the homelab deployment's three projected
entries; the kubeconfig conditional gives `testdata/claude_md_nokube.golden`, the zero-entry render.
The third is a case of its own rather than a variant of the populated pair, because it is the only
golden in which the mechanism prose is absent along with the file list. The autostart and fleet-access dimensions are
covered by `Contains`-style assertions instead — autostart because enumerating it would only produce
byte-identical golden pairs whose names assert a distinction the render does not make, fleet access
because what matters is the section's presence under the flag and its complete absence without it,
which a pair of goldens states less directly than the assertion does. The manual
pointer is not an axis either: all three goldens carry a stamped address, and the unstamped
render — an absence a golden cannot express — is byte-checked in
`TestManualPointerReplacesSkillPointer`, which also holds that no render in the matrix names an
operator skill.

Edit the template, then refresh the captured output with `go test ./internal/claudemd -update`. Never
hand-edit a golden.
