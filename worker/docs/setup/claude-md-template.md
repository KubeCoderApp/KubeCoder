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

The `Context` carries exactly the variables the template needs: `EnvId`, `Cwd`, `GithubLevel`
(`none`/`rw`), `CodeTunnelAutoStart`, the definition-authored `Instructions` + `InstructionSections`
(the instructions region below), the two opt-in kube write grants `KubeDevWrite` / `KubePrdWrite`
(D085) — so the preamble truthfully lists the cluster write access the env actually has — and
`ControllerURL` (the manual pointer below). The worker only renders the flags it is given; it
computes none of them (D003).

## The manual pointer (`## The KubeCoder manual`)

The preamble points the in-pod agent at the [operator manual](../../../docs/conventions/operator-manual.md)
so it can *read* the docs, not merely know they exist. It carries two addresses, and which is which
matters:

- the human one, **`https://kubecoder.home/help/`** — a literal, the same address `kc`'s help footer
  carries (`internal/manual`);
- the one the agent fetches, **`{ControllerURL}/help/llms-full.txt`** — rendered by
  `Context.ManualLLMsURL()`.

`llms-full.txt` is the manual's mkdocs-llmstxt `full_output`: every page's markdown inlined into one
document, so the agent reads the manual in a **single fetch and follows no link**. It cannot follow
one — `site_url` is set, so the entries inside the site's `llms.txt` index are absolute
`https://kubecoder.home/…` URLs, and an env pod's trust store has no homelab CA to verify that host
with. The origin is therefore the **in-cluster** controller base URL the deployment already hands the
pod (`Config.ControllerURL` ← `KUBECODER_CONTROLLER_URL`, chart-owned), never a baked host: a copy
would rot silently on any chart-side change. When that value is unset, `ManualLLMsURL()` returns `""`
and the template omits the machine-readable line entirely — a half-built URL that 404s is worse than
an absent one, and the render never invents an origin the deployment did not give it.

## The fixed `## Issue log, commits & notifications` section

Static, capability-independent text present in every env pod regardless of the `Context`. It is a
sync of the operator's own global `CLAUDE.md` — the two shared Trello boards (Triage + Kanban) with
their **board/list/label MCP ids**, the commit strategy, the card conventions, and when to notify —
adapted at exactly one point: the notification goes through the worker-hosted **`notification` MCP
tool** (served by the auto-registered `kubecoder-worker` MCP server), never the host-only
`send_message` script, which does not exist in a pod. The boards are stated as reachable, not hedged:
the Trello MCP server is wired into the env's `~/.claude.json` on the shared home the same as on the
host, and the worker's own merge preserves it (see
[claude-json-write-discipline.md](claude-json-write-discipline.md)). The section references no
`Context` variable, so it is byte-identical across the whole capability matrix.

## The "what this environment can do" region (D147)

A single free-text `instructions` model — replacing the retired `preamble.facts: list[str]` — teaches
the in-pod agent what its environment can do. Two feeds reach the render `Context`, both mapped in
`setup.claudeMdContext`:

- **`Instructions`** — the env-level blurb from `WorkerEnvConfig.preamble.instructions` (an empty
  string omits the lead paragraph).
- **`InstructionSections`** — an ordered `{Name, Instructions}` list from
  `WorkerEnvConfig.instructionSections`: the controller emits one entry per **in-use** service/tool
  whose resolved `instructions` is non-empty, in a deterministic order (the projection lives in the
  controller's `pod-composition.md`).

When either feed carries text the template renders one `## What this environment can do` region: the
env-level `Instructions` as a lead paragraph, then one `### <Name>` subsection per instruction section
(its `Instructions` as the body). The text is inserted **verbatim** — static, no
parameterisation/templating (ports and commands are fixed). A section with an empty body renders
nothing (the template re-guards even though the controller already drops empty entries), and when
neither feed carries text the whole region is absent. Instruction text lives only on the shared
catalog (`ServiceConfig`/`ToolchainConfig`) or an inline `ManifestTool`, never on the per-repo
selectors, and — like the rest of the preamble — a change to it is **not** a restart trigger (D147).

The rendered bytes are **byte-stable** across the capability matrix, verified by a golden test
(`render_test.go`). The maintenance rule: edit the template, then re-run the golden test to refresh
the captured output — never hand-edit a golden.
