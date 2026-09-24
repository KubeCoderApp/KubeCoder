# Tab completion for `kc`

`kc` can complete itself in a pod shell. Command and flag names come for free once completion is
switched on, and four kinds of *value* complete as well — session names, container names, component
names, and the one flag with a fixed set of values — each read live from the environment you are
standing in.

It is off until you switch it on, and switching it on is three lines.

## Turning it on

In a shell inside the environment, add this to `~/.bashrc`:

```bash
if command -v kc >/dev/null 2>&1; then
    source <(kc completion bash)
fi
```

Then open a new shell, or run those same lines in the one you already have.

**You do this once, not once per environment.** Your home directory is
[shared by every environment on this KubeCoder](../behavior/persistence.md#the-one-home-every-environment-shares),
shell dotfiles included — so the lines you add here are already in place in the next environment you
create.

That reach is why the `command -v` guard is worth the two extra lines: the same `~/.bashrc` runs in
every shell that opens on this home, and a shell that has no `kc` on its `PATH` should start clean
rather than print an error before its first prompt. Write the guard as `command -v`, not `whereis` —
`whereis` searches a fixed list of standard directories and exits `0` regardless of what it found,
so it cannot tell you whether *this* shell can run `kc`.

Using another shell? Ask `kc` for its script instead: `kc completion zsh`, `kc completion fish` or
`kc completion powershell`. Each one's `--help` prints the install line that shell wants.

## What completes

| Type this, then press TAB | What you get |
| --- | --- |
| `kc session attach ` | this environment's **interactive** sessions |
| `kc session send ` or `kc session interrupt ` | its **headless** sessions |
| `kc session status ` or `kc session end ` | both kinds |
| `kc cexec ` | the tool containers this environment runs |
| `kc project build ` or `kc project build --project ` (also `setup`, `test`, `lint`) | the components in `.kubecoder/project.yaml` |
| `--output ` on any command that takes it | `human`, `json` |

Four of those:

- **Session names are filtered to the verb you typed.** `kc session attach` never offers a headless
  session, because it could not attach to one; `kc session send` and `kc session interrupt` never
  offer an interactive one, because they refuse it. `kc session status` and `kc session end` work on
  either kind, so they offer everything.
- **A stopped session still completes at `attach`, and tells you the price.** It is a legitimate
  target — [`kc session attach`](../reference/cli/kc-session-attach.md) waits up to ten seconds for a
  session that is coming back — so the name is offered, labelled
  `stopped - attach waits up to 10s for it to come back`. Nothing else `kc` completes carries a
  label; that one is there so the wait is visible before you commit to the name.
- **`kc cexec` offers tool containers only.** Those are the `tools:` entries from
  `.kubecoder/config.yaml`, which are exactly the containers
  [`kc cexec`](../reference/cli/kc-cexec.md) can reach — a `services:` sidecar such as a database or
  a queue is not a `kc cexec` target and is not offered. The list is a convenience and not a rule:
  completion changed nothing about which names `kc cexec` accepts.
- **A component is offered once.** `kc project test api ` and then TAB offers every component but
  `api`. `--project` handles the comma form the same way: `kc project test --project api,` and then
  TAB completes to `api,web`, and a component already named in the word is not offered a second time.

## When nothing comes back

Session names are the one thing completion has to go and *ask* for: `kc` calls the environment's own
in-pod agent over localhost. If that call does not answer promptly — the environment is still
starting up, the agent is restarting — completion gives up after a fraction of a second and offers
nothing, and your shell falls back to completing filenames the way it would for any other command.
TAB does not hang, and it never prints an error into the line you are typing.

The other three read a local file, or nothing at all, so they answer whether or not anything else in
the environment is healthy. `kc project` offers no component names when the repository has no
`.kubecoder/project.yaml`, and `kc cexec` offers nothing in an environment that runs no tool
containers.

Nothing completion does leaves the pod. None of the four ever calls the KubeCoder control plane, so
TAB behaves exactly the same when the control plane is busy, upgrading or unreachable.
