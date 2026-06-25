# GitHub auth

The first gating setup step wires git so the in-pod Claude can use the operator's repos.
`WireGithubAuth` (`internal/setup/github.go`) does two things, gated on the env's GitHub level and
token.

- **Always:** set `safe.directory=*` and the git identity (`user.name` / `user.email`, defaulting to
  `KubeCoder` / `kubecoder@homelab.local`, overridable via `GIT_USER_NAME` / `GIT_USER_EMAIL`). `HOME`
  is overridden to the env's home so `git config --global` and the credential store land there.
- **Only when a token is present (level `rw`):** write `~/.git-credentials` at mode `0600` with the
  `x-access-token` form and set `credential.helper store`. For level `none` or an empty token it is a
  no-op beyond the identity.

The step does **not** branch on the level beyond that short-circuit — it installs whatever `GH_TOKEN`
it is given. Read-only vs read-write access is enforced by the **scope of the injected token**, not by
worker logic. The token is never logged (only "credential store wired").
