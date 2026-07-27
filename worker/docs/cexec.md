# cexec — exec into a sibling container

`cexec` execs into a sibling container in the **same** env pod, so the operator and the
in-pod agent can drive a tool sidecar (`cexec esp-idf idf.py build`) from the dev container against the
same `/work` and the same home (D079). It is a foreground mode of the worker binary, reached either as
`kc cexec …` or through the bare `cexec` symlink ([binary-modes.md](binary-modes.md)), and it is the
worker's only Kubernetes-API client.

Two companion topics: the environment it carries across ([cexec-env-mirror.md](cexec-env-mirror.md))
and the per-tool shell, activation wrapper and preflight
([cexec-tool-activation.md](cexec-tool-activation.md)).

## How it reaches the sibling

`cexec` dials the **Kubernetes API server** — never the controller — and uses client-go's
`tools/remotecommand` against the pod `exec` subresource, with a **WebSocket-preferred, SPDY-fallback**
executor. It discovers everything at runtime: its own pod from the downward-API `POD_NAME`, the
namespace from the service-account mount, and the API server, token and CA from the in-cluster config.
Any of those failing is a setup error. The namespace read is `TrimSpace`d, because a trailing newline
would otherwise surface as a confusing transport failure instead of an obvious setup error.

The pod is never chosen — it is always this pod. The **container** is purely the user's first non-flag
token, and nothing validates it: it is not checked against the activation map or the pod spec, so a
wrong name surfaces as a transport failure rather than a usage error. Nothing restricts the target to
*tool* sidecars either; a service sidecar is equally reachable.

The per-env ServiceAccount granting `create pods/exec` scoped to this pod alone is provisioned by the
controller (D077/D080).

All decision logic — parsing the grammar, building the exec plan, mapping the result — is pure and
fakeable. The real client-go executor, the local raw-mode handling and the SIGWINCH wiring live behind
seams in `seams.go`, the only file in the package importing `k8s.io/*`.

## The grammar

`parse` turns argv into an invocation in two phases, and the phases have different rules.

**Before the container**, a dash-leading token must be a known `cexec` flag. A leading `-h`/`--help`
prints usage plus the manual footer to **stdout** and exits 0. A `--` here is an error — a container
name is required first. A bare `-` is not dash-leading, so `cexec - ls` targets a container literally
named `-`.

**The first non-flag token is the container.** From there only `-t`/`-T`/`-s` are recognised as flags;
**any other dash-leading token is a remote-command word, not an error**, so `cexec c idf.py --clean`
works. A `--` consumes itself and ends flag parsing, letting a remote command begin with a dash.
Everything from the first remote-command word on is captured verbatim.

`-s` reads the script body from stdin and is mutually exclusive with a remote command and with `-t`;
`-T` plus `-s` is legal. PTY is forced on by `-t` and off by `-T` and by `-s`; otherwise it defaults on
iff **both** stdin and stdout are TTYs — the ssh default.

### The remote command is argv-exact (D191)

Each captured argv element is **single-quote-escaped and then joined** into the `-lc` body, so the
remote login shell re-parses the clause back to exactly the argv the caller passed — boundaries,
embedded quotes, newlines and empty-string elements all survive, as with `kubectl exec`. Expansion
of `~`, `$VARS` and globs therefore happens in the **caller's** shell (whose cwd and env are
mirrored anyway); remote shell features take an explicit wrapper — `cexec c sh -c 'cd web && npm
run build'` — which now works because the wrapper's argv survives. The flip side: a bare compound
string (`cexec c 'cd web && npm run build'`) is one argv word and fails loudly with *command not
found*, instead of silently becoming a different valid command.

This retires the original ssh-style flattening (space-join and remote re-parse), whose failure
mode was silent re-interpretation — `sh -c 'exit 7'` collapsed to `sh -c exit 7`, exit 0. The
field report that motivated the change is preserved in slice 126
(`../KubeCoderSpecs/slices/completed/126_cexec_argv_exact/`).

## The cwd mirror

The local working directory is mirrored into the remote command, which is valid only because `/work`
and the home are identical paths on both sides. A pwd under `/work` or under the home is `cd`-ed
verbatim; anything else — a dev-container-only path, or a failed `getwd` — falls back to the remote
home with a stderr warning. The command degrades; it never fails. The containment test is a plain
string-prefix check with no symlink resolution and no filesystem probe, and the `cd` target is
single-quote-escaped because it derives from `$PWD`.

## Terminal and signal handling

On a PTY the local terminal is put in raw mode with a restore on every return path, stderr is merged
onto stdout, and SIGWINCH feeds a terminal-size queue so the remote command sees resizes. Off a PTY
the two streams stay separate. `-s` attaches no stdin in either form.

A terminating signal (SIGINT, SIGTERM, SIGHUP) restores the terminal, cancels the stream and exits
**128+N** — a third exit-code family alongside the transport and setup codes
([cli-exit-codes.md](cli-exit-codes.md)).

## Testing boundary

Every unit test drives fakes: no real cluster, exec, network, PTY or raw mode. One tier above that,
`busybox_test.go` runs the **assembled command bodies** against a pinned real busybox `sh` —
including the login-profile PATH-clobber scenario — so the quoting and export composition are checked
against a real shell rather than only against expectations.
