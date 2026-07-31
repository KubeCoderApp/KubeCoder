# Per-tool activation: shell, wrapper, preflight

A tool container is somebody else's image, and `cexec` has to run a command in it without knowing what
it contains — or, first, where to reach it. One channel carries all of that: the **exec socket** the
container's daemon listens on, the **login shell**, an optional **activation wrapper**, and a
**skip-parity** flag that mutes the diagnostics a deliberately minimal image would fail.

## The delivery channel (D117)

It is **not** a `WorkerEnvConfig` field and never touches the codegen closure. The controller folds
each tool's manifest or catalog entry into a flat JSON object keyed by container name, writes it as a
second key of the env ConfigMap, and mounts it at `/etc/kubecoder/tool-activation.json`. `cexec`
reads the path from `KUBECODER_TOOL_ACTIVATION_JSON`, defaulting to that literal, behind an injected
seam; the parse and normalize steps are pure helpers.

```json
{
  "kaniko":  { "execSocket": "/run/kubecoder-exec/kaniko/exec.sock", "shell": "sh",   "skipParityChecks": true },
  "esp-idf": { "execSocket": "/run/user/1000/cexec-esp-idf.sock",    "shell": "bash", "skipParityChecks": false,
               "activationWrapper": ["/opt/esp/entrypoint.sh"] }
}
```

`execSocket` (string), `shell` (string) and `skipParityChecks` (bool) are always emitted;
`activationWrapper` (array of string) is **omitted entirely** when there is no wrapper — never
`null`, never `[]`. The controller writes the object form for every tool and `cexec` reads the object
form for every tool, with no dual-format tolerance.

The socket path is **opaque to the client** — the controller picks it, and it differs between a
parity sidecar and an isolated build tool, which is exactly why it is delivered rather than derived.
`cexec` never guesses one.

The entry is written for exactly the containers the controller gives a daemon, and for no other, so
its presence **is** reachability:

- **absent or unreadable**, or **an absent container key**, or an entry carrying **no `execSocket`**
  → the target is not an exec target: one setup error (255), raised before anything is dialed
  ([cexec.md](cexec.md));
- **present but malformed** — including a 0-byte file — → **setup error**, fail loud. The controller
  always writes at least `{}`, so an empty or unparseable file is only ever a controller or mount bug;
- an entry with an **empty `shell`** normalizes to the default.

## The per-tool login shell

The remote command always runs as `<shell> -lc <body>`, and the shell **defaults to `bash`**, so an
ordinary tool is byte-for-byte unchanged. A near-scratch image such as the kaniko build toolchain may
declare `sh` (D144).

The shell token is written **literally and unquoted** at all three assembly sites — the real exec, the
inner `<shell> -s` of the wrapper heredoc, and the preflight probe — so `bash` reproduces every
assembled string exactly; single-quoting it would turn `bash -s` into `'bash' -s`. The shell is
trusted operator config, validated non-blank by the controller: `cexec` applies no further validation
and does not defend against a shell name containing spaces or metacharacters.

## The activation wrapper

When the target container **declares** a wrapper, `cexec` prepends it to the command. The environment
and the working directory are already in place before the shell starts — the daemon applies them
natively — so the wrapper still runs after them, and the tool image's own `PATH` and activation still
win. With none declared the remote command runs unchanged.

- **Command form:** `<wrapper…> <cmd>`.
- **`-s` script form:** the wrapper wraps an inner non-login `<shell> -s` fed the script through a
  **quoted heredoc**, so stdin stays unattached and the script passes verbatim:
  `<wrapper…> <shell> -s <<'SENTINEL'\n<script>\nSENTINEL`. There is no silent `-s` carve-out — a
  piped build still activates.

Each wrapper element is single-quote-escaped, **then** space-joined, **then** prepended, so a
legitimate element containing a space keeps its argv boundary and cannot inject shell.

**The wrapper is an exec-prefix, not a sourced fragment.** `argv[0]` must be an executable entrypoint
in the tool image that `exec "$@"`s the command — typically an `entrypoint.sh` that sources the
toolchain's activation and then execs. A mistakenly-sourced wrapper such as `[".", "/opt/esp/export.sh"]`
is a **silent no-op**: the space-join sources the file with the command as positional parameters and
never runs it, and the preflight below cannot catch it, because `command -v -- .` succeeds — `.` is a
shell builtin. Always declare an executable entrypoint.

## The on-connect preflight

Before running the command, `cexec` makes **one** cheap non-TTY, no-stdin probe exec — a second
round-trip behind an injected seam, bounded by a short timeout — that gathers every preflight signal
at once. Each signal is emitted as a `CEXEC_PF <name> <status>` sentinel line, so profile.d noise on
the login shell is ignored, and the warn-versus-error interpretation is pure Go.

Its request carries **`HOME` alone**, not the real command's full mirror, because that is all the
three signals need: the home check reads `$HOME`; the passwd check is environment-independent; and the
wrapper check resolves against the login-shell `PATH`, which the mirror never forwards anyway. The
narrowing keeps every secret-bearing mirrored value out of a purely diagnostic round-trip. It carries
no working directory either — the probe checks the environment, not the caller's cwd.

**Warnings** (non-fatal — the command still runs, exit code unchanged):

- the uid has **no passwd entry** — the `I have no name!` case — with guidance to use an Ubuntu-based
  image or add a user;
- **`HOME` is unset or not writable**, checked against the effective `$HOME` by a self-cleaning
  `touch` and `rm`.

A tool declaring **`skipParityChecks`** mutes both, for a near-scratch image where these gaps are
expected. The probe round-trip still runs, because it also verifies a declared wrapper.

**Hard error** (the command does **not** run; setup exit code): a **declared** wrapper whose `argv[0]`
cannot be resolved by `command -v` in the login-shell and export context. The message names the
wrapper and the container. This is **never** muted by `skipParityChecks` — a declared-but-unresolvable
wrapper is a real breakage, not a parity false positive.

**A probe failure is advisory.** A transport failure, or the probe exceeding its bound, warns and
proceeds to the real exec, so a diagnostic probe can never mask or pre-empt the real command's own
error. This is never gated by `skipParityChecks`. When a wrapper was declared, the warning states the
wrapper was **not verified**, so a subsequent `command not found` is not mistaken for a preflight miss.
