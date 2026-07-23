# The CLAUDE.md template

The in-pod Claude's per-env preamble is rendered from **one editable template** with capability
conditionals, not from a set of snippets combined in code (D054, superseding the earlier
snippets-in-the-app approach). The operator maintains the single template; the worker fills it.

It renders to the **container-local Managed-memory path `/etc/claude-code/CLAUDE.md`** (D137, formerly
`~/.claude/CLAUDE.md` on the shared home): Claude Code loads that path as system/enterprise memory for
every session, and the per-pod, unshared `emptyDir` mount there ends the cross-env preamble pollution
the shared home caused. The render target is an **injectable `Config` path seam**
(`Config.ManagedClaudeMdDir`, defaulted to the `/etc/claude-code` const, overridden to a `t.TempDir()`
in tests — mirroring `EnvNamePath`, see [../config-input.md](../config-input.md)); the caller
(`setup.RenderAndInstallClaude`) `MkdirAll`s it defensively and writes `CLAUDE.md` there. Only the
per-env preamble relocated — `~/.claude/settings.json` and the SessionStart hook stay under `~/.claude`.

`internal/claudemd` owns it: a single `text/template` source embedded in the binary via `//go:embed`
(`templates/CLAUDE.md.tmpl` — the same embed-asset convention reused by the
[VS Code extension](../vscode-extension.md)). `Render(ctx)` executes the template against a `Context`
and returns the markdown.

The `Context` carries the variables the render is handed: `EnvId`, `Cwd`, `GithubLevel` (`none`/`rw`),
and the two opt-in kube write grants `KubeDevWrite` / `KubePrdWrite` (D085) — so the preamble
truthfully lists the cluster write access the env actually has. The worker only renders the flags it
is given; it computes none of them (D003).

It also carries **`CodeTunnelAutoStart`, which no template reads**. The tunnel prose it gated was cut
when the preamble was trimmed to generic/dynamic content: how the *operator* attaches to the env steers
the agent not at all. The field is retained by operator decision — an unused template parameter is
harmless and not worth the churn — so a reader who finds it with zero readers is looking at a deliberate
trade-off, not dead code awaiting a sweep.

## What the preamble carries, and what it does not

The preamble is **eager**: Claude Code loads it as memory for every session on every pod, so each line
costs tokens whether or not it is ever read. What earns that cost is what an agent must be told
**unprompted** — what this env is, what access it has (GitHub, Kubernetes), and how to behave without
being asked. Bulk reference material an agent needs only occasionally does not: no Trello boards, board
ids or card conventions, no manual pointer, no full `kc` command reference. That material belongs in an
operator Agent Skill in the shared home (D162), which loads only when its description triggers rather
than on every session. `render_test.go` asserts its absence directly rather than leaving it to the
goldens, which cannot express the intent: `-update` would silently bless its return.

## The `## Tooling` pointer earns an eager slot (D187)

The lone carve-out to the omission policy above is the static **`## Tooling`** block: a few fixed lines,
byte-identical in every env pod (it reads no `Context` variable), that name the commands wrapping the
environment — `kc`, `kc project` (with `kc project info`), `kc env describe`, and `cexec` — and, for
everything past them, point at the lazily-loaded `/kubecoder:kubecoder-env` skill.

A pointer earns the eager cost the bulk material does not: it is short, and its whole job is to send the
agent to the detail the preamble omits — `kc env describe` for this env's live rundown, the skill for
configuration and lifecycle. Naming where the omitted material lives is what makes omitting it safe, so
the pointer stays eager while the bulk does not. This is the exception **D162 does not cover**: D162
fixes where operator skills live (the shared home, the destination), not whether the preamble may name
them, so the carve-out is recorded here rather than folded into it.

## The fixed `## Commits & notifications` section

Static, capability-independent text present in every env pod regardless of the `Context`: the commit
strategy, plus how and when to reach the operator. The mechanism is the worker-hosted **`notification`
MCP tool** (served by the auto-registered `kubecoder-worker` MCP server), never the host-only
`send_message` script, which does not exist in a pod. Mechanism and trigger rule are stated together —
an agent that knows *how* to notify but not *when* either never notifies or spams.

These two survived the trim above because both are unprompted behaviour: an agent must commit correctly
and notify at the right moment without being asked, and that must not depend on a skill's description
happening to trigger. The section references no `Context` variable, so it is byte-identical across the
whole capability matrix.

## The D147 instruction fields (now surfaced by `kc env describe`, not the preamble)

A single free-text `instructions` model — replacing the retired `preamble.facts: list[str]` — records
what an environment can do. Two feeds carry it, both read from the mounted `env.json`:

- **`preamble.instructions`** — the env-level blurb (an empty string carries no lead paragraph).
- **`instructionSections`** — an ordered `{name, instructions}` list: the controller emits one entry
  per **in-use** service/tool whose resolved `instructions` is non-empty, in a deterministic order (the
  projection lives in the controller's `pod-composition.md`).

The text is **verbatim** — static, no parameterisation/templating (ports and commands are fixed).
Instruction text lives only on the shared catalog (`ServiceConfig`/`ToolchainConfig`) or an inline
`ManifestTool`, never on the per-repo selectors, and a change to it is **not** a restart trigger (D147).

These fields **no longer render into the eager preamble**: the `## What this environment can do` region
was removed (slice 089/121) and replaced by the static `## Tooling` pointer (D187 above). They are now
surfaced only by **`kc env describe`** (D186, below), which joins them with the controller self-read.
The rendered preamble stays **byte-stable** across the capability matrix, verified by a golden test
(`render_test.go`); the maintenance rule is unchanged — edit the template, then re-run the golden test
to refresh the captured output, never hand-edit a golden.

## `kc env describe` — the same instruction fields as a rundown (D186)

The same two instruction feeds are the local half of **`kc env describe`** (slice 089), the
read-only per-env rundown an agent runs to learn what its environment is and can do. The command
reads `WorkerEnvConfig.preamble.instructions` (the env-level blurb) and
`WorkerEnvConfig.instructionSections` (the per-service/tool `{name, instructions}` blocks) straight
from the mounted env.json — the same fields the region above renders — and **joins** them with the
controller's env self-read (`GET /environments/{envId}`, the self-action-token bearer GET, D184) to
add the facts env.json does not carry: each service's state and exposed ports, the application ports,
`endpoints.dnsName`, the `capabilities` (github level / code-tunnel / samba), the `status`, and the
`memoryLimit` (D030). It adds **no new wire surface** (it reuses the task-03 self-read) and **no
env.json extension**; a section's ports come from the self-read service that shares its name. Dev
credentials appear **only** where the operator-authored D147 blurb already carries them (Option A) —
there is no structured credentials field and nothing is sourced from ESO / Secrets. `--output=json`
emits kc's **own** projected view (`envdescribecli`), not the raw controller `Environment`;
`repoDirs`/`packages` are excluded. The decision logic lives in `internal/envdescribecli`; the
worker-local self-read decode is `controllerclient.Environment`.
