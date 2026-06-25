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

## The env allowlist — the security boundary

The dev container's environment holds projected catalog secrets and the control token, so `cexec`
forwards a **curated allowlist only**: exactly `TERM`, `COLORTERM`, `LANG`, and any `LC_*` (and only
keys that are valid POSIX env names, so a malformed name can't inject shell into the export clause)
(`forwardEnv`, D031). Everything else — `GH_TOKEN`, `KUBECODER_CONTROL_TOKEN`, projected catalog vars
— is dropped and never crosses into the author-supplied tool image. The `pods/exec` subresource
cannot set remote env vars, so the allowlist is `export`ed into the remote `bash -lc` body.

## Exit codes

The remote command's exit code passes through **verbatim**. A transport/stream failure maps to 125
(with a distinguishing stderr line); a cexec setup or usage error (missing `POD_NAME`, no in-cluster
config, bad args, a mutual-exclusion violation) maps to 255.
