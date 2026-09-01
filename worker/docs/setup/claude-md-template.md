# The CLAUDE.md preamble template

The in-pod Claude's per-env preamble is rendered from **one editable template** with capability
conditionals, not from snippets combined in code (D035, D054). The operator maintains the template;
the worker only fills it — it computes none of the flags it is handed (D003).

`internal/claudemd` owns the render: `templates/CLAUDE.md.tmpl` is a `text/template` embedded via
`//go:embed`, and `Render(ctx)` executes it against a `Context` and returns markdown. The `Context`
carries `EnvId`, `Cwd`, `GithubLevel` (`none`/`rw`), the two opt-in kube write grants
`KubeDevWrite` / `KubePrdWrite` (D085), and `ImageBuilder`.

`Context.CodeTunnelAutoStart` is read by **no** template. The tunnel prose it gated was cut, and the
field is retained by operator decision — an unused template parameter is not worth the churn. A reader
who finds it with zero readers is looking at a deliberate trade-off, not dead code awaiting a sweep.

## Where it renders

The target is the container-local Managed-memory path **`/etc/claude-code/CLAUDE.md`** (D137), which
Claude Code loads as system/enterprise memory for every session. The per-pod, unshared mount there is
what keeps one env's preamble out of every other env — the shared home cannot give that.

The directory is an injectable seam: `Config.ManagedClaudeMdDir`, defaulted from the single-literal
`DefaultManagedClaudeMdDir` const and overridden to a `t.TempDir()` in tests (mirroring `EnvNamePath`,
see [../config-input.md](../config-input.md)). `setup.RenderAndInstallClaude` owns the write —
`MkdirAll` the directory, then `CLAUDE.md` at `0644`. The preamble does not have the directory to
itself — the worker's hook registrations render beside it as `managed-settings.json` (D235), while
both generated hook scripts and the `settings.json` the worker merges one flag into stay under
`~/.claude` (see [claude-launch.md](claude-launch.md)).

## The sections it renders

| Section | Varies on |
| --- | --- |
| `# Environment: <envId>` + the `/work/<cwd>` working directory | `EnvId`, `Cwd` |
| `## GitHub access` | `GithubLevel` — the test is `eq .GithubLevel "rw"`, so `rw` states push is allowed and **every other value** takes the else branch: no credentials, network git will fail |
| `## Kubernetes access` | `EnvId` names `KUBECODER_ENVIRONMENT_ID`; the kubeconfig inventory (below) and the default read-only `~/.kube/config` are always present, and each write grant adds its own entry — `~/.kube/config-dev-write` under `KubeDevWrite`, `~/.kube/config-prd-write` under `KubePrdWrite` — explicitly **not** merged into `KUBECONFIG` and passed with `--kubeconfig` |
| `## Commits & notifications` | nothing — fixed text |
| `## Sub-agents` | nothing — fixed text |
| `## Waiting on work` | nothing — fixed text |
| `## Tooling` | `ImageBuilder` — the `kaniko` bullet is present only in an environment that has a builder; the rest is fixed text |

The Kubernetes-access section is the **kubeconfig inventory** and nothing else: the files under
`~/.kube`, mounted identically in this container and in every tool container — the D117 parity that
makes `--kubeconfig ~/.kube/…` valid from either side — each with its contexts and its scope. It
names no toolchain and carries no command sample, because the preamble renders into every
environment whatever that environment declares, so a toolchain named here is false wherever it is
not declared (D217, [toolchain-scope.md](../../../docs/conventions/toolchain-scope.md)). What kube
tooling an environment actually has is therefore a pull surface — `kc env describe` (D147), which the
`## Tooling` block advertises.

`TestNoToolchainNamedInShippedPreamble` holds two literals of that over the whole capability matrix:
every `cexec` in the render is followed by a `<` placeholder, and the Kubernetes-access section
contains neither the word `cexec` nor the word `toolchain` — `cexec` is documented once, under
`## Tooling`. Prose that named a toolchain in some other shape would pass it.

## What earns an eager slot

The preamble is **eager**: Claude Code loads it as memory for every session on every pod, so each line
costs tokens whether or not it is ever read. What earns that cost is what an agent must be told
**unprompted** — what this env is, what access it has, and how to behave without being asked. Bulk
reference material an agent needs only occasionally does not: no Trello boards, board ids or card
conventions, no manual pointer, no full `kc` command reference. That material belongs in an operator
Agent Skill in the shared home (D162), which loads only when its description triggers.

`render_test.go`'s `TestTrimmedReferenceMaterialAbsent` asserts that material's **absence** directly,
over every context in the capability matrix. The goldens cannot express the intent — `-update` would
silently bless a return.

Four fixed sections survive that rule because all four are unprompted behaviour, which must not
depend on a skill's description happening to trigger:

- **`## Commits & notifications`** — the commit strategy, plus how and when to reach the operator. The
  mechanism is the worker-hosted **`notification` MCP tool** (see [../api/mcp-server.md](../api/mcp-server.md)),
  never the host-only `send_message` script, which does not exist in a pod. Mechanism and trigger rule
  are stated together: an agent that knows *how* to notify but not *when* either never notifies or spams.
- **`## Sub-agents`** — delegation as a **standing instruction**, worded to override the stock refusal
  to spawn an agent unasked, plus the one agent that needs a prompt shape (`kubecoder:file-editor`) and
  the review-the-diff pass that closes it. It reaches every session in every repo from here, which no
  per-repo or per-role file does.
- **`## Waiting on work`** — how to wait for work that reports back: a backgrounded command and a
  dispatched sub-agent both re-invoke the session when they finish, so ending the turn *is* the wait
  — headless exactly as interactive, which the headless engine's stdin-open turn (`turn.go`'s
  tracker) exists to make true. The second paragraph is the one way that fails: a backgrounded
  command that never exits, which has no deadline left and parks the session until whoever waits
  on it gives up — a dispatching script's cap, headless. AIWorkflow slice 192's reviewer
  backgrounded a mutation run that hung, ended its turn on this section's word, and the run loop
  waited out its hour; the rule was right and the command was not, so the paragraph asks for an
  outer `timeout(1)` on anything that can hang. Unprompted again, and unprompted at the worst
  moment — the choice is made the instant work is launched, with nothing to trigger a skill. The
  third paragraph names the hand-waited cases
  (`track_build.py`, `kill -0` on a captured pid) and is what keeps the ban from being improvised
  around: a prohibition with no legitimate wait beside it is how the `pgrep -f` self-match spin got
  written. This is the **single** copy of a rule that used to be restated in four places across this
  repo and the dev plugin, none of which covered sub-agents — `render_test.go`'s `TestWaitingOnWork`
  is what those out-of-repo readers now lean on.
- **`## Tooling`** (D187) — a few fixed lines naming the commands that wrap the environment (`kc`,
  `kc project`, `kc env describe`, `cexec`) and pointing at the lazily-loaded `/kubecoder:kubecoder-env`
  skill for everything past them. It also names `track_build.py`, which ships in the worker binaries
  image and so resolves on `PATH` ([binary-modes.md](../binary-modes.md)) — the preamble is the only
  thing that tells an agent the tool is there at all, and it earns its slot on that rather than under
  D187's pointer carve-out.

The `## Tooling` block is the deliberate carve-out to the omission policy. A pointer earns the eager
cost the bulk material does not: it is short, and its whole job is to send the agent to the detail the
preamble omits. Naming where the omitted material lives is what makes omitting it safe. D162 fixes
where operator skills live, not whether the preamble may name them, so the carve-out is recorded here.

The per-service and per-tool instruction blurbs are **not** in the preamble; they are surfaced by
`kc env describe` ([../env-describe.md](../env-describe.md)). The **image builder** is the one
capability taught here rather than there, and deliberately so: it is in neither catalog, so it has no
`instructions` field to ride and `kc env describe` says nothing about it — this preamble is the only
place an agent learns the `kaniko` command exists
([image-builder-client.md](../image-builder-client.md)). That is a knowing departure from the D147 split rather
than drift back into it, and it holds only while the builder stays out of the catalogs.

## Goldens

`TestGoldenByteEqual` pins the render byte-for-byte over the **`GithubLevel` axis only** —
`testdata/claude_md_{rw,none}.golden`, both kube write-flags false. The write-flag and autostart
dimensions are independent and covered by `Contains`-style assertions instead, because enumerating
them would only produce byte-identical golden pairs whose names assert a distinction the render does
not make.

Edit the template, then refresh the captured output with `go test ./internal/claudemd -update`. Never
hand-edit a golden.
