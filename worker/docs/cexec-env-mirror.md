# The cexec environment mirror

`cexec` mirrors **the calling container's ambient environment** into the tool container — usually
the dev container's, and a sidecar's own when the client ran there. The rule, in full (D118):

> **the ambient environment, minus `KUBECODER_*`, minus a curated denylist.**

It is a **denylist**, not an allowlist: a variable crosses unless something removes it. The surviving
set travels as a field of the exec request and the daemon applies it to the remote process
**natively**, as a layer over the tool container's own environment
([exec-socket.md](exec-socket.md)) — never as shell text, so no mirrored value reaches the tool
process's argv.

## The login profile wins over a mirrored value

The remote command runs under `bash -lc`, so the login profile is sourced **over** the environment
the daemon set up — the tool container's own, its `PATH` led by the daemon's bin directory
([exec-socket.md](exec-socket.md)), plus this mirror. A profile that assigns a name the mirror also
carries therefore overrides the mirrored value, and the `PATH` the login shell ends up with is what
resolves the command. That is the
outcome `PATH`'s place on the denylist below is chosen for — the tool image's own login-shell `PATH`
is meant to win. Both halves are pinned against a real shell ([cexec.md](cexec.md)).

## Secrets cross, deliberately

`GH_TOKEN`, catalog variables and arbitrary user variables **do** reach the tool container. This is a
ruling, not an oversight: a tool sidecar is a first-class part of the same env pod and is trusted with
the same secrets the dev container holds, so the earlier env-isolation posture (D031) does not apply
to tool sidecars. Anyone reasoning about the pod's blast radius should read this alongside the
[pod-internal trust model](../../docs/platform/pod-internal-trust.md).

## The three tests, in order

The order is the whole point: the two exclusions are separate layers, not one flat list.

1. **The POSIX-name guard**, over every key first. A key that is not `^[A-Za-z_][A-Za-z0-9_]*$` is
   dropped: a malformed name is never a legitimate variable to forward, so the mirrored set is made
   up exclusively of POSIX-valid names whatever the denylist keeps. Every later test therefore sees
   only keys it has already accepted.
2. **The `KUBECODER_` prefix exclusion.** The whole platform block is dropped, because the controller
   projects it onto every tool sidecar **natively**: the kubelet-set value is authoritative and
   unspoofable, and a mirrored copy would only shadow it. This is a **prefix** rule, so
   `MY_KUBECODER_THING` still crosses, and it sits **above** the denylist — the denylist governs the
   carried-over ambient layer, not the platform layer.
3. **The curated denylist**, exact names plus three patterns.

`HOME` is deliberately never denied and always crosses — a sparse image otherwise has nowhere to
write.

## What the denylist holds

Four exact-name groups:

- **shell and runtime bookkeeping** — `PATH`, `PWD`, `OLDPWD`, `SHLVL`, `_`, `HOSTNAME`, so the tool
  image's own login-shell `PATH` wins rather than the dev container's;
- **toolchain poisoners** — `LD_LIBRARY_PATH`, `LD_PRELOAD`, and the per-language module and library
  paths (`PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, `CONDA_PREFIX`, `NODE_OPTIONS`, `NODE_PATH`,
  `GEM_HOME`, `GEM_PATH`, `PERL5LIB`, `CLASSPATH`, `PKG_CONFIG_PATH`);
- **language homes** — `GOROOT`, `GOPATH`, `JAVA_HOME`, `CARGO_HOME`, `RUSTUP_HOME`, `MAVEN_HOME`. A
  dev-container value would point a *different* tool image's toolchain at a root that does not exist
  there;
- **CA-bundle overrides** — `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`,
  `NODE_EXTRA_CA_CERTS`, `GIT_SSL_CAINFO`.

These are **exact** matches, so `MY_JAVA_HOME` and `GOROOT_HINT` still cross.

Three pattern rules cover the Kubernetes service-link family: the `KUBERNETES_` prefix and the
`_SERVICE_` and `_PORT` substrings. They are largely moot now that service links are disabled on the
pod, and are retained for completeness. The substring rules can over-match a legitimate `MY_APP_PORT`;
that is accepted, and the list is operator-tunable.

## Three of the block have no container-side value to shadow

The prefix exclusion's reason — a native, unspoofable copy is already in the tool container — covers
most of the block. Three members have no such copy, and the rule drops them anyway.

`KUBECODER_SESSION_NAME` lives **only** in the ambient environment and never in a pod spec: the
worker exports it into each Claude session's shell at launch,
so it crossed whenever `cexec` ran from inside a session — the normal path. It cannot join the
platform block at all: that is pod-spec env, and this variable is per-session. A tool container
therefore simply loses a variable it never read — its only consumers are dev-container paths and the
Claude session-start hook. A tool that needs it is a separate change.

`KUBECODER_SANDBOX_SCOPE` lives only in the ambient environment too — the write scope a sandboxed
session's processes run in ([sandbox.md](sandbox.md#the-scope-variable)). It crosses anyway, by the
other road: `cexec` sends it as the exec request's own `sandbox` field, and the daemon boxes the
command and sets the variable on it ([exec-socket.md](exec-socket.md#a-request-can-carry-a-write-scope)).

`KUBECODER_MANUAL_URL` is pod-spec env, but the controller stamps it on the **dev container alone**,
so a tool container has none either and `kc`'s help there renders without its footer
([cli-tree.md](cli-tree.md#help)).
