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
(`none`/`rw`), `CodeTunnelAutoStart`, the operator-supplied `Facts`, and the two opt-in kube write
grants `KubeDevWrite` / `KubePrdWrite` (D085) — so the preamble truthfully lists the cluster write
access the env actually has. The worker only renders the flags it is given; it computes none of them
(D003).

The rendered bytes are **byte-stable** across the capability matrix, verified by a golden test
(`render_test.go`). The maintenance rule: edit the template, then re-run the golden test to refresh
the captured output — never hand-edit a golden.
