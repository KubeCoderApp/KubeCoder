# The write-scope box (`internal/sandbox`)

The box a sandboxed headless session's processes run in: a fresh user and mount namespace in which
every mount outside the session's **write scope** is read-only, entered as the caller's own uid with
no capabilities. Two callers start a command in one — the headless engine, for every turn's `claude`
of a session created with a sandbox knob ([sessions/headless-engine.md](sessions/headless-engine.md#a-boxed-session)),
and the `cexecd` exec daemon, for a request that carries a scope
([exec-socket.md](exec-socket.md#a-request-can-carry-a-write-scope)). What a create asks for and how
it is refused is the wire contract
([worker-api.md](../../docs/api/worker-api.md#create-a-headless-session)); what the box does not
stop is [pod-internal-trust.md](../../docs/platform/pod-internal-trust.md#a-sandboxed-headless-sessions-box).

## The kernel enforces it, the worker builds it (D292)

The box exists to keep an agent driven unattended from writing outside the directories it was given
— a guard against a mistake, not a wall against a process set on leaving. The enforcement is the
kernel's: a read-only mount refuses every writer alike, a shell redirect, a compiler or `git`, where
a check inside one tool sees only the calls that tool makes. Claude Code's own sandbox is not used.
The worker binary builds the box itself, in Go, rather than through `bwrap` or any other helper:
every image an environment runs is the operator's (D217), so a helper binary would be one more thing
every dev and toolchain image had to carry.

The `kc sandbox-hook` command ([below](#the-write-scope-hook)) is the interface the agent sees, not
the enforcement: it tells the agent a file tool's write is out of scope before the call runs, and
where the hook errors the call runs and the mounts decide.

A box needs the container's AppArmor profile to allow `mount` inside a user namespace the process
owns, which neither the runtime's default profile nor `Unconfined` does on a node that restricts
unprivileged user namespaces
([k3s-deployment.md](../../docs/operations/k3s-deployment.md#the-sandbox-apparmor-profile)).
`env.json`'s `sandboxAppArmorProfile` is the worker's only knowledge of that profile — it reads its
confinement off the config it is handed (D003) rather than probing for it — and without it a boxed
create is refused rather than run unboxed.

## The scope

`sandbox.Scope` is a box's writable and read-only roots — JSON `{"writable":[…],"readOnly":[…]}` —
each an absolute, clean path with no symlink in it. The rule is `Scope.AllowsWrite`: a path is
writable inside the box when it lies under `/proc`, `/sys` or `/dev`, or when the **deepest root
enclosing it** is a writable one. A path no root encloses is read-only, a writable root inside a
read-only one stays writable, and the reverse holds too.

`Scope.Validate` refuses what the box cannot hold: a root that is not an absolute, clean path, a root
listed as both writable and read-only, and a read-only root under `/proc`, `/sys` or `/dev`, which
the box leaves as they are.

## Building it

`sandbox.Start(cmd, scope)` takes the place of `cmd.Start()`. It refuses an invalid scope and a
caller running as root, then starts the worker's own binary (`os.Executable()`) under argv[0]
`sandboxinit` — the init's binary mode, which no symlink carries ([binary-modes.md](binary-modes.md))
— in a new user and mount namespace (`CLONE_NEWUSER|CLONE_NEWNS`). The namespace maps the caller's
uid and gid to themselves with `setgroups` denied, and the init holds `CAP_SYS_ADMIN` in it across
its exec as an ambient capability. Its command line carries the roots, the working directory and the
command; a close-on-exec status pipe rides as an extra descriptor.

The init, in order:

1. checks that every root is still the directory the scope names — present, a directory, and
   resolving to itself, so a root gone, replaced or now reached through a symlink fails the box;
2. reads `/proc/self/mountinfo`;
3. makes every mount private, recursively, so nothing it changes propagates out of the namespace;
4. binds each root that no reachable mount sits exactly at onto itself, shallowest first, so the root
   becomes a mount of its own and keeps its own writability through the next step;
5. reads the table again, and sets read-only every reachable mount outside `/proc`, `/sys` and `/dev`
   that is writable now and whose deepest enclosing root is read-only or which no root encloses;
6. enters the working directory — after the mounts, because a directory entered before a bind is
   laid over it stays on the mount beneath;
7. sets `no_new_privs`, drops every capability, and execs the command in its own process.

A mount is **reachable** when a path lookup lands on it. One under a sibling mounted on an ancestor of
its mount point, or with another mount stacked on its own root, is skipped, since a change made by
path never reaches it.

End-of-file on the status pipe with nothing written is the exec closing it: `Start` returns, and
`cmd.Process` is the command itself, so signals, kill and `Wait` act on it as on an unboxed one. A
step that fails writes `<step>: <cause>` there and the init exits 125; `Start` reaps it and returns
a `*sandbox.BoxError`, `sandbox: <step>: <cause>`, and the command never ran. `Start` rewrites
`cmd`'s `Path`, `Args`, `Dir`, `ExtraFiles` and `SysProcAttr`; pipes, `Setpgid` and the `Setsid` /
`Setctty` / `Ctty` a caller set beforehand are kept.

Why each choice:

- **`/proc`, `/sys` and `/dev` stay as they are**, every mount beneath them included. A read-only
  `/proc` breaks the write of `/proc/self/uid_map` that a user namespace created inside the box
  needs.
- **`mount_setattr(MOUNT_ATTR_RDONLY)`, not a `MS_REMOUNT` `mount(2)`.** It sets the read-only flag
  alone. A remount restates every flag, and the kernel refuses one that drops a flag it locked on a
  mount when it copied that mount into the new namespace — `nosuid`, `nodev`, `noexec`, the atime
  flags.
- **The caller's own uid, never root.** The command runs as the uid the worker or the exec daemon
  runs as — Claude Code refuses `--dangerously-skip-permissions` under uid 0 — and `Start` refuses
  a root caller outright.
- **`no_new_privs` and an empty capability set.** No setuid bit and no file capability can then hand
  back `CAP_SYS_ADMIN` in the box's user namespace, where it would be enough to set a mount writable
  again. A user namespace created inside the box gets its mounts with the read-only flag locked, so
  it cannot remount them writable either.
- **No network or PID namespace.** The box shares the pod's; what that leaves in reach is the list in
  [pod-internal-trust.md](../../docs/platform/pod-internal-trust.md#a-sandboxed-headless-sessions-box).

## The scope variable

A boxed command's environment carries its scope as `KUBECODER_SANDBOX_SCOPE`
(`sandbox.ScopeEnvVar`), the scope's JSON. It is informational — the mounts are the enforcement —
and it is what the hook reads and what a `cexec` run inside the box sends on, so the command it
starts in a tool sidecar is boxed too. Both callers set it themselves, over whatever value the
command would otherwise inherit.

## The write-scope hook

`kc sandbox-hook` (`sandbox.RunHook`) is a `PreToolUse` hook on the file tools, matcher
`Write|Edit|MultiEdit|NotebookEdit` (`sandbox.HookMatcher`). A boxed turn registers it in its own
`--settings` value and nowhere else, so it runs in boxed turns alone
([sessions/headless-engine.md](sessions/headless-engine.md#a-boxed-session)); the registered command
is the `kc` beside the worker binary's own executable, an absolute path a `PATH` passed through the
create cannot re-point.

With `KUBECODER_SANDBOX_SCOPE` unset it exits 0 without reading its stdin. Otherwise it reads the
payload and takes the target from `tool_input.file_path`, or `notebook_path` for `NotebookEdit`;
any other tool passes. It resolves the target to where a write would land: a relative path joined to
the payload's `cwd`, every symlink among the existing components followed — a dangling last one
included, since a write through it creates its target — `..` taken from where a link led, components
that do not exist yet kept as given, and more than 40 links an error, the kernel's own bound. Then:

- **in scope** — exit 0, no output;
- **out of scope** — exit 2, the reason on stderr: `Refused before it ran: <target> is outside this
  sandboxed session's write scope.` (the target as `<target> (resolving to <path>)` where the two
  differ), then the writable roots, the read-only ones, and the deepest-root rule. Claude Code hands
  that text to the agent as the call's error result, and the call does not run;
- **a hook error** — an unreadable scope or payload, a call naming no file, a relative target with no
  absolute `cwd`, a link loop — exit 1, which Claude Code runs the call past, leaving the decision to
  the mounts.

The hook covers the file tools only; a write a `Bash` command makes meets the mounts alone. Its
decisions are tested over payloads captured from the real binary
([claude-shim/goldens.md](claude-shim/goldens.md)): `MultiEdit` stays in the matcher but is no tool
of the captured binary, so it has no capture and is tested under its name with `Edit`'s payload.

## What the suite proves

The pure parts are unit tests: the scope rule and validation, mountinfo parsing and reachability, the
binds and remounts over a fixture of a real mount table, the init's command line, and the init's
root checks. `TestStartRunsTheCommandBoxedOrNotAtAll` starts the real init — the package's
`TestMain` serves `sandboxinit`, as the headless, `execsock` and `cexec` test binaries' do — and
accepts only a command that ran boxed or never ran. Under a profile that refuses `mount`, the default
one included, the init stops at `make every mount private: permission denied`, so a gate run there
proves the refusal branch. The boxed branch is a deploy-owed live check in a pod running under the
sandbox profile
([real-implementation-testing.md](../../docs/conventions/real-implementation-testing.md)).
