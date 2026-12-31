# Recovery mode

When KubeCoder will not build an environment from its `.kubecoder/config.yaml`, it does not leave you
without one. It brings the environment up on a **minimal stand-in pod** and marks it **recovery
mode**: you connect to it, fix the file that broke, restart, and you are back in the environment you
meant to have — without ever leaving it.

An environment is in one of two modes, and the card, the CLI and VS Code all say which:

- **normal** — built from your `.kubecoder/config.yaml`. Everything this manual describes elsewhere.
- **recovery** — built from a fixed minimal shape instead, because that file was refused.

## What a recovery environment gives you

The stand-in pod is the **same for every recovery environment**, whatever your file says — nothing
about it depends on the configuration that broke. You get:

- **Your repository, checked out** at `/work/<repository>` where it always is — including the
  `.kubecoder/config.yaml` you are here to fix. It is cloned before anything can be refused, so it is
  there even on a *create* that never got past the file.
- **Everything else on the environment's disk** — the rest of `/work`, and the environment's home
  directory, with whatever was in them.
- **However you normally attach and edit** — **[the SSH server](ssh.md)**, **[the VS Code
  tunnel](tunnel.md)** — where this KubeCoder offers it. Both are properties of the deployment
  rather than of your file, so a recovery environment has exactly the ones a normal one has.
- **The [file share](../using/files.md)** where this KubeCoder serves one, so you can reach the files
  from your desktop too.
- **The deployment's default profile** — its image, its CPU and memory limits, and the
  [home directories it keeps per environment](persistence.md#per-environment-the-persistent-overlays).

And nothing else. **None of what your file declares is in effect**: no services, no tool containers,
no exposed ports, no image builder, no extra or shared repositories, no home overlays, none of your
`env`, `secrets`, `secretFiles`, `packages` or `setup`. The card lists no services and no ports, and
[`kc env describe`](../reference/cli/kc-env-describe.md) prints `(none)` for every section below the
header but `repos:`, which names your primary repository alone.

Three absences are worth calling out because they are not simply "your file, ignored":

- **No GitHub token.** A recovery environment's GitHub level is `none`, whatever your file asked for
  — it is not the environment you declared, so it gets no token you did not build it with. VS Code
  forwards your own Git credentials into the session, so you can still pull and push from the
  terminal; what is missing is the token an agent would use. It comes back with the normal
  environment.
- **No kubeconfig files.** `~/.kube` is empty whatever your deployment normally projects into it —
  including any file it hands *every* environment — so nothing in the environment holds credentials
  for a cluster.
- **None of the secrets your deployment gives every environment.** The variables its operator hands
  every environment from the secret catalog are absent too, so a command that authenticates with one
  fails here. They come back with the normal environment.

Nothing under a recovery environment's `/work` is offered for clean-up, either: with none of your
`repos:` in effect, what is checked out there is what you are working in, not a leftover copy.

## How you know

Every surface says it, in the same words:

- **The Telegram card** heads with the mode beside the status — `✅ Running · Recovery mode` — and
  the environment's row in the **Envs** list reads `· recovery` after its status.
- **An attached VS Code window** shows `KubeCoder: Recovery mode` in the status bar, and the dialog
  behind it opens with *Environment "…" is in recovery mode*.
- **[`kc status`](../reference/cli/kc-status.md)** prints a `mode:` line, and
  **[`kc env describe`](../reference/cli/kc-env-describe.md)** prints one under the status.

All of them also carry the same **error** on the environment's issues list, quoting exactly what
KubeCoder refused — the key it would not accept, the parse error, or the catalog it could not reach.
That entry is the thing to read: it is what tells you which edit to make. A refusal long enough to
outrun the Telegram card — several bad keys at once, say — is shortened there, with a `…` marking
where its middle was; `kc status` and `kc env describe` print it whole, from inside the environment.

## What puts an environment here

Anything that stops KubeCoder building the environment from your file:

- a `.kubecoder/config.yaml` that does not parse, or that
  [fails validation](../reference/config-yaml.md#validation-and-where-the-errors-show-up) — an
  unknown key, a bad `homeOverlays` entry, a tool name colliding with a reserved container, a
  `shared:` repository whose URL will not parse, a `repos:` entry landing on the primary repository's
  own folder;
- a [name the catalog does not have](../reference/config-yaml.md#a-name-the-catalog-does-not-have) —
  a `profile`, a `services` entry, a `tools[].use`, a `secrets` value or a `secretFiles` entry your
  deployment's catalogs do not hold, or a [key the catalog is
  missing](../reference/config-yaml.md#a-key-the-catalog-is-missing) that a service you selected
  needs. Nothing is substituted or dropped to get such a file running;
- a **secret catalog the deployment cannot use** — unreadable, or missing a key the deployment itself
  names — which is not your file's fault at all: the error entry says so, and it is one to take to
  whoever runs the deployment.

One thing that looks similar is **not** this: a `config.yaml` that went bad **after** the pod was
built. That environment is still running what it was built from; it carries a warning saying the file
cannot be read, and is reported with no services and no ports until it can.

## Getting back to normal

1. **Fix what was refused.** Usually that is `.kubecoder/config.yaml`, which was never overwritten —
   it is exactly as you wrote it. Where the error names a catalog key your deployment does not hold,
   nothing you can write in that file fixes it: that one goes to whoever runs the deployment, and
   where a service you selected is what needs it, dropping that service gets you back to normal in
   the meantime.
2. **[Restart the environment.](restart.md)** From inside it,
   [`kc env restart`](../reference/cli/kc-env-restart.md); from Telegram, **Restart** on its card;
   from an attached VS Code window, `F1` → **KubeCoder: Restart Environment**, or **Restart** on the
   dialog behind the status-bar indicator. A Stop and a Start does the same job.

Only a new pod applies the fix, and the restart builds one from the file you have just corrected —
after checking that it composes, so a file that is still wrong costs you a refusal rather than the
pod you are working in.

If the fix is still wrong, the restart is **refused** with the *new* complaint and the stand-in pod
is not even stopped — read it, fix again, restart again. There is no way to get stuck without an
environment this way.

## An environment stays in recovery until a build succeeds

The mode is not a passing note about the last attempt. It **survives a Stop**: a stopped recovery
environment still reads as one, so an environment waiting on a fix cannot quietly look normal while
it is down. Nothing but a build that succeeds on your own file takes it back to normal — and every
route that builds a pod does exactly that: Start, Reset, [Restart](restart.md), and the restarts
[KubeCoder gives running environments itself](restart.md#when-kubecoder-restarts-it-for-you).

There is no way to put an environment into recovery mode on purpose, and no way to force it out other
than fixing the file.
