# cexec — exec into a sibling container

`cexec` execs into a sibling tool container in the **same** env pod, ssh-style, so the operator can
drive a tool sidecar (e.g. `cexec esp-idf idf.py build`) from the dev container against the same
`/work` and home (D079). It is a foreground CLI mode of the worker binary (see
[binary-modes.md](binary-modes.md)) and the worker's only Kubernetes-API client.

## How it reaches the sibling

`cexec` (`internal/cexec`) dials the **Kubernetes API server** — never the controller (D002) — and
uses client-go's `tools/remotecommand` against the pod `exec` subresource (a WebSocket-preferred,
SPDY-fallback executor). It discovers everything at runtime: its own pod from the downward-API
`POD_NAME`, the namespace from the service-account mount, and the API server + token + CA from the
in-cluster config. The per-env ServiceAccount that grants `create pods/exec` scoped to the pod's own
pod is provisioned by the controller (D077/D080) — see the controller's RBAC docs.

All decision logic (parsing the grammar, building the exec plan, mapping the result) is pure and
fakeable; the real client-go executor, the PTY/raw-mode, and the SIGWINCH wiring live behind seams
(`seams.go`, the only file importing `k8s.io/*` and `golang.org/x/term`).

## The grammar

`parse` (`grammar.go`) turns `argv` into an `Invocation`: cexec's own flags (`-t`/`-T`/`-s`) are
recognised before the container token or in the flag-cluster immediately after it; the first non-flag
token is the **container**; everything from the first remote-command word on is captured **verbatim**
and never re-interpreted as a flag (so `cexec c idf.py build` works); a `--` after the container
terminates flag parsing so a remote command may begin with a dash. `-s` reads the script body from
stdin (mutually exclusive with a remote command, and with `-t`). PTY is forced by `-t`/`-T`, else
defaults on iff **both** stdin and stdout are TTYs (the ssh default).

## The cwd mirror

The local cwd is mirrored into the remote command — valid because `/work` and the home are identical
paths on both sides. A pwd under `/work` or home is `cd`-ed verbatim; a dev-container-only pwd falls
back to the remote home with a stderr warning (the command degrades, never fails). The `cd` target is
single-quote-escaped because it derives from `$PWD`.

## The env mirror — a denylist

`cexec` mirrors the dev container's **full invocation environment** into the tool image, **minus** a
curated denylist (`forwardEnv`/`envDenied`, slice 055). The denylist is a `cexec` constant
(operator-tunable) in three categories:

- **shell/runtime bookkeeping** — `PATH`, `PWD`, `OLDPWD`, `SHLVL`, `_`, `HOSTNAME` (so the tool
  image's own login-shell `PATH` wins, not the dev container's);
- **k8s service-links** — the `KUBERNETES_*` prefix and the `*_SERVICE_*` / `*_PORT` substring family
  (moot post-slice-040's `enableServiceLinks:false`, retained for completeness — note the substring
  rule can over-match a legitimate `MY_APP_PORT`; accepted, operator-tunable);
- **toolchain poisoners** — `LD_LIBRARY_PATH`/`LD_PRELOAD`; the per-language module/lib paths
  (`PYTHONPATH`/`PYTHONHOME`/`VIRTUAL_ENV`/`CONDA_PREFIX`, `NODE_OPTIONS`/`NODE_PATH`,
  `GEM_HOME`/`GEM_PATH`, `PERL5LIB`, `CLASSPATH`, `PKG_CONFIG_PATH`); and the CA-bundle overrides
  (`SSL_CERT_FILE`/`SSL_CERT_DIR`/`REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE`/`NODE_EXTRA_CA_CERTS`/
  `GIT_SSL_CAINFO`).

`HOME` is deliberately kept (a minimal-image HOME fix). The POSIX-name guard is unchanged and runs
**before** the denylist, so a malformed key name can never inject shell into the export clause; each
value is still `shellSingleQuote`-escaped. The `pods/exec` subresource cannot set remote env vars, so
the mirrored set is `export`ed into the remote `<shell> -lc` body (the per-tool login shell — see
below).

## The per-tool login shell

`cexec` runs the remote command under the **target tool's per-tool login shell** — `Command` is
always `[<shell>, "-lc", <body>]` (and the on-connect probe uses the same shell). The shell is
resolved from the tool-activation channel (below); it **defaults to `bash`**, so every existing tool
is byte-for-byte unchanged, and a near-scratch image such as the kaniko build toolchain may declare
`sh` (slice 073 / IC-02). The shell token is written **literally/unquoted** at all three sites — the
real exec `Command[0]`, the inner `<shell> -s` of the `-s`+wrapper heredoc, and the probe `Command[0]`
— so `bash` reproduces every current assembled string exactly (a `shellSingleQuote` would turn
today's `bash -s` into `'bash' -s` and break parity). The shell is trusted operator config
(controller-validated non-blank); `cexec` applies no allowlist and does not defend against a shell
name with spaces/metacharacters. An empty/zero-value shell normalizes to `bash`.

**Security posture (accepted, R1/D-7).** Projected secrets (`GH_TOKEN`, `KUBECODER_CONTROL_TOKEN`,
the self-action token, catalog vars) and arbitrary user vars now **do** cross into the author-supplied
tool sidecar. This is a deliberate ruling: the original D031 env isolation is **retired for tool
sidecars** — a tool sidecar is a first-class part of the same env pod and is trusted with the same
secrets the dev container holds.

## Activation wrapper

When the target container **declares** an activation wrapper, `cexec` prepends it so it runs **after**
the env exports and the `cd` (the tool image's own `PATH`/activation must win). When none is declared
the remote command runs exactly as today, byte-for-byte.

- **Delivery — the widened tool-activation channel (controller-committed, D117 / IC-02).** The
  activation is resolved **by target container name** (`inv.Container`) from a controller-projected
  file — env var `KUBECODER_TOOL_ACTIVATION_JSON`, defaulting to `/etc/kubecoder/tool-activation.json`
  (mirroring how `config.Load` defaults `KUBECODER_ENV_JSON`). Shape: a flat object keyed by container
  name whose per-tool **value is an object** carrying the shell, the skip-parity flag, and the wrapper
  together:
  ```json
  {
    "kaniko":  { "shell": "sh",   "skipParityChecks": true },
    "esp-idf": { "shell": "bash", "skipParityChecks": false, "activationWrapper": ["/opt/esp/entrypoint.sh"] },
    "default": { "shell": "bash", "skipParityChecks": false }
  }
  ```
  The keys are spelled exactly `shell` (string, always emitted, controller default `"bash"`),
  `skipParityChecks` (bool, always emitted, default `false`), and `activationWrapper` (array of
  string; the key is **omitted entirely** when no wrapper — never `null`, never `[]`). This is a
  **full clean break** — the controller writes the object form for every tool and `cexec` reads the
  object form for every tool; there is no dual-format tolerance, so an old array-form value fails to
  parse (255). It is **not** a `WorkerEnvConfig` field — an in-process `map[string]activationEntry`
  resolved to a defaulted `toolActivation` (shell, skip-parity, wrapper), no contracts regen, no drift
  gate. It arrives behind an injected `Deps` seam; the JSON parse + normalize are pure helpers.
- **File robustness (A4).** Absent/unreadable → resolve to all-defaults (`bash` shell, no skip, no
  wrapper), `cexec` proceeds (a non-atomic deploy never bricks a wrapper-free `cexec`).
  Present-but-malformed JSON → **setup error (255)**, fail loud (an unambiguous controller bug). A
  present-but-**empty (0-byte)** file is malformed JSON → also 255: the controller always writes at
  least `{}`, so an empty file is only ever a controller/mount bug. An **absent container key**, or a
  present entry with an empty/zero-value `shell`, resolves through the same normalization to the
  defaults (empty shell → `bash`).
- **Body composition.** The per-tool login shell (default `bash`) is written literally/unquoted:
  - **Command form:** `export …; cd '<t>' && <wrapper…> <cmd>`.
  - **`-s` script form:** the wrapper wraps an inner `<shell> -s` (non-login) fed the script through a
    **quoted heredoc** so stdin stays unattached and the script is passed verbatim:
    `export …; cd '<t>' && <wrapper…> <shell> -s <<'SENTINEL'\n<script>\nSENTINEL`. (There is no silent
    `-s` carve-out — a piped build still activates.)
- **Quoting (A5).** Each wrapper argv element is `shellSingleQuote`-escaped, **then** space-joined,
  **then** prepended — so a legitimate element with a space/metacharacter keeps its argv boundary and
  cannot inject shell.
- **The wrapper is an exec-prefix, NOT a sourced fragment.** `argv[0]` must be an **executable
  entrypoint in the tool image** that `exec "$@"`s the command (e.g. an `entrypoint.sh` that sources
  the toolchain's activation then `exec "$@"`). It is *not* sourced. A mistakenly-sourced wrapper
  (e.g. `[".", "/opt/esp/export.sh"]` or `["source", …]`) is a **silent no-op**: the space-join
  `… && '.' '…/export.sh' idf.py build` sources the file with the command as positional params and
  never runs it, and the preflight below **cannot catch it** — `command -v -- .` succeeds because `.`
  is a shell builtin. Always declare an executable entrypoint.

## On-connect preflight

Before running the command, `cexec` runs a **single** cheap non-TTY probe exec (a second `pods/exec`
round-trip, behind an injected seam) that gathers all preflight signals in one shot, with the **same
export prefix** as the real command so `HOME`/`PATH` resolution match. The warn-vs-hard-error
interpretation is pure Go (each signal is a `CEXEC_PF <name> <status>` sentinel line so profile.d
noise is ignored).

- **Warn (non-fatal — the command still runs, exit code unchanged):** the uid has **no passwd
  entry** (`getent passwd "$(id -u)"` empty — the `I have no name!` case; guidance: use an
  Ubuntu-based image or add a uid-1000 user); **`HOME` unset or not writable** (checked against the
  effective `$HOME` by a self-cleaning `touch`+`rm`). A tool that declares **`skipParityChecks`**
  (IC-02 — for a near-scratch image where these gaps are expected, e.g. the kaniko toolchain) **mutes
  both of these warnings**; the probe round-trip still runs (it verifies a declared wrapper) and the
  hard error below still fires.
- **Hard-error (the command does NOT run; exit **255**):** a **declared** activation wrapper whose
  `argv0` can't be resolved via `command -v -- <argv0>` in the login-shell + export context. The
  message names the wrapper and the tool (container). This is **never** muted by `skipParityChecks` —
  a declared-but-unresolvable wrapper is a real breakage, not a parity false positive.
- **Probe failure is advisory.** A probe transport failure — or the probe exceeding its short bound
  (`preflightTimeout`, ~5s) — is **not** fatal: `cexec` warns and proceeds to the real exec so a
  diagnostic probe can never mask or pre-empt the real command's own error (this advisory is never
  gated by `skipParityChecks`). When a wrapper was declared, the warning states the wrapper was **NOT
  verified** (so a subsequent `command not found` → 127 isn't mistaken for a preflight miss).

## Exit codes

The remote command's exit code passes through **verbatim**. A transport/stream failure maps to 125
(with a distinguishing stderr line); a cexec setup or usage error maps to 255 — missing `POD_NAME`,
no in-cluster config, bad args, a mutual-exclusion violation, a **malformed/empty activation file**,
or a **declared activation wrapper the preflight cannot resolve** (the preflight hard-error).

**255, never the tree's usage 2.** `cexec` sets `DisableFlagParsing` and carries no `Args` validator, so
cobra parses nothing after `cexec` and can raise **no** error for it — `internal/cexec`'s grammar is the
sole parser and the sole reporter of a bad invocation, and every one of its usage errors is **255** with
its own `Usage()` text. The generic cobra usage code **2**
([binary-modes.md](binary-modes.md#no-rejection-is-ever-silent)) is therefore unreachable through
`cexec`, in both the `kc cexec …` and the bare `cexec …` symlink form.
