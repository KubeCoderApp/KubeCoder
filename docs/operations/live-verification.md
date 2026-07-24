# Live verification against a live KubeCoder instance

How to prove a KubeCoder change actually works against a **live** KubeCoder instance — the
reusable techniques for exercising a change end-to-end once it is deployed, without a real
Telegram client or a hand-built env. KubeCoder runs **two** live instances on the one `srvk8s4`
cluster: a slice's per-slice checks run against **`kubecoder@dev`** (the [slice test
plan](slice-test-plan.md) §3 target that a push rolls), and **`kubecoder@prd`** is the target for
ad-hoc and promotion verification. The techniques are identical for both; only the per-instance
access facts below differ. This is the cluster/live companion to the subprojects' unit-test docs
([controller](../../controller/docs/testing.md), [worker](../../worker/docs/testing.md),
[bot](../../bot/docs/testing.md)), which cover the sandbox suites; nothing here duplicates them.
For the deploy flow and its hazards see [deploy-operations](deploy-operations.md); for why every
pod lands on `srvk8s4` see [node-placement](../platform/node-placement.md).

The orchestrator may take disruptive *cluster* actions freely to verify — recreate envs, cycle
pods, read logs/events — without per-action confirmation; point throwaway envs at the disposable
`pvginkel/KubeCoderTestRepo` so a destructive check never disturbs a real env. The always-gated
steps are the ones that move code: a **push** (rolls `kubecoder@dev`), a **`Deploy-PRD` promotion**
(rolls prd), and a **chart deploy** (see CLAUDE.md).

## The access facts every technique builds on

One admin kubeconfig reaches both instances: **`~/.kube/config-prd`** is full admin on the one
`srvk8s4` cluster, so it reads **both** `kubecoder-dev` and `kubecoder-prd` despite its name. (A
same-named `~/.kube/config-dev` exists but points at a *different* homelab cluster — do **not** use
it for KubeCoder-dev.) What varies between the two instances is only the namespace, the host path
behind the controller's `/zfs` mount, and the ingress base URL:

| fact | `kubecoder@dev` | `kubecoder@prd` |
| --- | --- | --- |
| Namespace | `kubecoder-dev` | `kubecoder-prd` |
| Host path behind `/zfs` | `/zpool5/kubecoder-dev` | `/zpool5/kubecoder` |
| Ingress base URL | `https://kubecoder-dev.home` | `https://kubecoder.home` |

The rest is identical in both namespaces:

- **Controller Service** `kubecoder-controller`, port `8080` (`GET /readyz`, `GET /healthz`, the
  `/environments…` REST surface). Reach it by port-forward:
  `KUBECONFIG=~/.kube/config-prd kubectl -n <namespace> port-forward svc/kubecoder-controller 18080:8080`.
- **Operator bearer token** — secret `kubecoder-api-token`, key `token` (base64):
  `kubectl -n <namespace> get secret kubecoder-api-token -o jsonpath='{.data.token}' | base64 -d`.
  It authorizes surface ① (`Authorization: Bearer <token>`); every `/environments…` operator
  route needs it.
- **Env pods** are **named after the env-id** and carry the label
  `homelab.local/env-id=<env-id>`. Each env pod has a single dev container named **`dev`**
  (`kubectl -n <namespace> exec <env-id> -c dev -- …`); catalog services and toolchains are
  additional sidecar containers in the same pod.
- **Controller pod** container is named `kubecoder-controller` and mounts the ZFS env-storage
  share at `/zfs`.

**The technique bodies below are written against prd** (namespace `kubecoder-prd`, host path
`/zpool5/kubecoder`). To run a slice's checks against `kubecoder@dev`, substitute the dev column —
the namespace, the `/zfs` host path, and the base URL — and change nothing else; `~/.kube/config-prd`
and every command shape carry over unchanged.

## Technique 1 — the controller-API spine

Almost every live check drives the controller REST API and reads the cluster back. Port-forward
the Service, export the bearer token, then curl:

```bash
KUBECONFIG=~/.kube/config-prd kubectl -n kubecoder-prd port-forward svc/kubecoder-controller 18080:8080 &
TOKEN=$(KUBECONFIG=~/.kube/config-prd kubectl -n kubecoder-prd get secret kubecoder-api-token -o jsonpath='{.data.token}' | base64 -d)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18080/environments
```

The lifecycle routes: `POST /environments {"repo":"pvginkel/<repo>"}` (create; the new env-id is
`slug-<hex>`, minted fresh per create), `GET /environments` / `GET /environments/{id}` (the
reconciled read model), `POST /environments/{id}/stop`, `POST /environments/{id}/start`,
`POST /environments/{id}/kill`, `POST /environments/{id}/reset`, `DELETE /environments/{id}`,
and the `…/tunnel` and `…/sessions` sub-surfaces. Prefer a **throwaway** env (create one against
`pvginkel/KubeCoderTestRepo`) so a destructive check never disturbs a real env — all env pods
share one ZFS home (D061), so treat them as shared state.

**Cycle an env to load a new worker image.** A *deploy* restarts every running env by itself
([deploy-operations](deploy-operations.md), "A deploy restarts every running env"), so a worker
image that arrives through the normal deploy path reaches live envs without your help. A worker
image pushed **without** a deploy does not: the env pod's worker comes from
`registry:5000/kubecoder-worker:latest` delivered as a read-only ImageVolume (see technique 5 for
the binary path), and a floating `:latest` only takes effect on a **fresh pod**. So after such a
build, cycle the env — `POST …/stop` then `POST …/start` — and confirm the new digest landed by
comparing the pod's worker ImageVolume / container image digest before and after. This is the
standard way to put a just-built worker in front of a live check.

## Technique 2 — image-only change via a throwaway pod

An env *image* change (the dev image `registry:5000/kube-coder-dev:latest`, a toolchain image,
etc.) has no controller or worker code to exercise — only the image contents. Building the whole
env is overkill; instead launch a **throwaway pod** in `kubecoder-prd` from `:latest`
(`imagePullPolicy: Always`, since the tag floats) and `kubectl exec` the probes. Give the pod the
**same pod-level securityContext the controller composes** — `runAsUser`, `runAsGroup`, and
`fsGroup` all `1000` (the shared-home uid) — so the probe sees the real uid context, plus the
`srvk8s4` toleration and a node selector so it lands on the dedicated node:

```yaml
apiVersion: v1
kind: Pod
metadata: { name: img-probe, namespace: kubecoder-prd }
spec:
  securityContext: { runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000 }
  tolerations:
    - { key: homelab.local/performance, operator: Equal, value: high, effect: NoSchedule }
  nodeSelector: { homelab.local/performance: high }   # pin to srvk8s4 (where env pods land)
  restartPolicy: Never
  containers:
    - name: probe
      image: registry:5000/kube-coder-dev:latest
      imagePullPolicy: Always
      command: ["sleep", "infinity"]
```

Then `kubectl -n kubecoder-prd exec img-probe -- <probe>` and delete the pod when done. A new
DockerImages `:latest` needs no chart digest bump — pushing DockerImages auto-builds any image
with changes in its dir and moves `:latest`, so the throwaway pod picks it up directly.

**When Jenkins visibility is down** (the Jenkins MCP tools are the primary route to a build's
status), the last-resort fallback observed historically was to read the DockerImages build state
straight off the Jenkins controller pod's filesystem —
`kubectl -n jenkins-prd exec deploy/jenkins -c jenkins -- cat /var/jenkins_home/jobs/DockerImages/builds/<n>/{build.xml,log}`
(job dir `DockerImages`, capitalized). Treat those exact paths as unverified against current
infra — confirm the pod/namespace before relying on them.

## Technique 3 — the worker SSE notifications channel

To watch what the controller projects onto a bot card without a Telegram client, subscribe
directly to the worker's server-sent-events stream and drive actions through the controller API.

The worker serves `GET /notifications` (SSE, surface ③) on the **control port `44555`** on the
pod IP, behind the **per-env control token** — secret `<env-id>-control`, key `controlToken`
(base64). Port-forward the env pod's control port and subscribe:

```bash
CTL=$(kubectl -n kubecoder-prd get secret <env-id>-control -o jsonpath='{.data.controlToken}' | base64 -d)
kubectl -n kubecoder-prd port-forward pod/<env-id> 44555:44555 &
curl -sN -H "Authorization: Bearer $CTL" http://127.0.0.1:44555/notifications
```

Then drive actions through the controller API (technique 1) — a session create, a tunnel
start/stop, an in-pod `tmux kill-session`, etc. — and watch the `status-changed` and
`agent.notification` frames arrive on the stream. The same events feed the controller's cached
status projection (`WorkerStatusCache`), which is what the controller re-emits to the bot as
surface-② callbacks; observing the frames on this stream proves the worker→controller half of the
chain end to end. (The final bot→Telegram render is the operator's eyeball — see technique 9.)

## Technique 4 — on-disk env layout via the controller's `/zfs` mount

To inspect what a change wrote to durable storage, read it through the controller pod — it mounts
the ZFS env-storage share (`storage.zfsMountPath = /zfs`, host path
`storage.zfsHostPath = /zpool5/kubecoder`) read-write at `/zfs`:

```bash
kubectl -n kubecoder-prd exec deploy/kubecoder-controller -c kubecoder-controller -- ls -la /zfs/<repo-slug>/envs/<hex>
```

An env-id is `<repo-slug>-<hex>`, and the zfs tree splits those two halves apart: the per-env tree is
`/zfs/<repo-slug>/envs/<hex>/{metadata.json, work/, home/<dir>, sidecars/<subfolder>,
state/}` (so env `pvginkel-kubecodertestrepo-fce3cc` lives at
`/zfs/pvginkel-kubecodertestrepo/envs/fce3cc/`) — `work/` is the checkout (mounted at `/work`), `home/<dir>` is one dir per per-env
persistent home overlay (D096), `sidecars/<subfolder>` is each catalog service's persistent data,
and `state/` is the worker's private per-env state (D099, mounted into the dev container at
`/var/lib/kubecoder-worker`; the controller provisions and chowns it but never reads its
contents). System-wide state lives beside the env folders under `/zfs/system/` — the single
shared home `/zfs/system/home` (mounted at `/home/ubuntu` on every env pod) and the repo MRU
`/zfs/system/recents.json`. This is how you confirm an overlay was created/deduped, a sidecar
subfolder was made, or a `reset` wiped only `work/` and `state/`.

## Technique 5 — the connect picker is not drivable without a terminal

There is **no non-interactive way to observe the `kc session` connect picker** in a live pod. This
section exists to say so plainly, because the obvious probes look like reads and are not: bare
`kc session` and `kc session --new`, run without a terminal, both **create a session**.

`kc`'s TTY check is a **real-terminal** test — `term.IsTerminal`, not the `os.ModeCharDevice` idiom —
so a pipe (a FIFO) and `/dev/null` (a character device that is not a terminal) alike report
**non-interactive**. Across `kc session`'s three interactive forms it gates two things, each as a
*pre*-check: every path that would construct the Bubble Tea program, and every path that would exec
the tmux attach (the seam and its rationale are the worker's, in
[connect-cli](../../worker/docs/sessions/connect-cli.md)). It does **not** reach
`kc session attach <name>`, which carries no terminal check of its own. The three forms, with the
default transport:

| invocation, no TTY | what happens |
|---|---|
| `kc session --ui` | one stderr line naming `kc session`, `kc session --new` and `kc session attach <name>`, then **exit 1** — the operator asked for the UI by name, so it refuses rather than falling back |
| bare `kc session` | **creates** a session in the caller's cwd (or `--cwd`), consulting nothing |
| `kc session --new` | creates in the same target — indistinguishable from bare without a terminal |

The transport flags then sit on top of those rows. `--attach` needs a terminal to attach *in*, so
without one it refuses ahead of any create — one stderr line, **exit 1** — and creates nothing: add
it to either creating row above and that row refuses instead. `--no-attach` adds no terminal
requirement at all — it still creates, and reports rather than attaching.

So on the connect verb itself, `--ui` and `--attach` are the only two flags that refuse without a
terminal rather than creating — `--new`, `--no-attach` and `--cwd` all still create. Without one of
those two, `echo | kc session` and `kc session </dev/null` are **mutating probes**, not list reads;
run in a loop they accumulate sessions. `kc session attach <name>` is a different verb — it takes
none of these flags and never creates — and is the non-interactive way to reach one specific
existing session.

`kc session list` is the read-only verb, and it proves the **wire read**: the localhost list,
unfiltered, across both session kinds. It applies no state, attachment or mode filter, so it is not a
stand-in for the picker's Reconnect tab — that tab shows only sessions which are **running**, **not
already client-attached** and **not headless**. The worker's sandbox suite unit-tests that tab's
row-building, and its routing / keymap / empty-list / Esc / no-TTY logic, behind injectable seams;
what a live check would add is the render on a real terminal, and that is the operator's eyeball
(LV-01) — the same last leg technique 9 describes.

`kc` is the user-facing CLI: the worker is a single Go binary whose mode is selected from its
`argv[0]` basename (D125) — invoked as `worker` it is the env daemon, as `cexec` the exec
short-circuit, and under any other name (canonically `kc`) the connect/exec command tree. All three
names are on the dev container PATH via `/opt/kubecoder/bin`. The connect surface is one interactive
verb — `kc session`, with `--new` / `--ui` — beside `kc session attach <name>` and `kc session list`;
[the connect CLI doc](../../worker/docs/sessions/connect-cli.md) owns the detail.

## Technique 6 — raw-MCP drive of the worker's MCP tools

You can exercise the worker's mid-session MCP tools **without a working in-pod Claude** by
speaking the MCP protocol directly to the worker's loopback MCP server. It binds
`127.0.0.1:44557` and serves the Streamable-HTTP transport at path `/mcp` (per-pod, loopback-only
— the bind excludes off-pod callers, not co-pod ones, no bearer). From inside the env pod's `dev` container, POST
the handshake and a tool call:

1. `POST /mcp` `initialize` — capture the `Mcp-Session-Id` response header.
2. `POST /mcp` `notifications/initialized` (carrying that session id).
3. `POST /mcp` `tools/call` with `Accept: application/json, text/event-stream`.

The server advertises exactly two tools: `notification` (one `message` arg, HTML allowed) and
`clear` (no args). Each is a thin facade — the worker forwards the call out on the `/notifications`
SSE stream (technique 3) for the controller to act on. So a raw `tools/call` here exercises the
whole worker→controller→bot chain end to end, standing in for Claude.

## Technique 7 — never copy Claude credentials between envs

When live-testing anything that needs a signed-in Claude, do a **fresh `/login` inside each env** —
never copy `~/.claude/.credentials.json` from another machine or env. Anthropic **single-use-rotates
the refresh token**: two Claude instances backing the same token family in separate files will
invalidate each other on the next refresh, and the copy 401s ("Please run /login"). Refresh-token
reuse detection can revoke the whole family, logging out both sides.

This is a live-verification hazard specifically because D061 gives every env pod the **one shared
ZFS home** (`/zfs/system/home`), so all envs share a single `~/.claude/.credentials.json`. Two
concurrent envs driving Claude auth can rotation-race that one file the same way — partly
self-healing because they share the file, but a reason to keep a single signed-in env when checking
auth-dependent flows rather than juggling several.

## Technique 8 — a controller k8s-client-seam change, verified with zero disruption

A change to the controller's Kubernetes client seam (timeouts, ret/read paths, list/get plumbing)
can be proven live **without touching any env**, because two always-on read paths flow through the
same seam:

- **`GET /readyz`** runs the controller's liveness ping on the *timed read path*, so a steady
  stream of `200 OK` proves the timed imperative-read seam works against the real API server.
- **`GET /environments`** (with the operator bearer, technique 1) drives the list/get calls —
  `list_pods` / `list_services` / `get_*` — through the same seam and returns the full reconciled
  read model. A `200` with the expected envs is an end-to-end exercise of the imperative surface.

Confirm no collateral: the controller pod's `restartCount` stays `0`, and its log carries no
`forbidden` / `stale` / `watchdog` / `Traceback` lines. Because this needs no env mutation, it is a
non-disruptive check you can run against prd as-is.

## Technique 9 — wire-proof is not UX-proof

A signal firing on the wire does **not** prove the user-facing feature rendered. Counting the bot's
inbound callback POSTs (e.g. `kubectl logs deploy/kubecoder-bot | grep -c "POST /callbacks"` before
and after a lifecycle action) tells you *how many surface-② events fired* — it proves the **wire**,
not that the Telegram card updated the way the change intended. A bot-render feature is only proven
by the operator **watching the specific tracked message** change on-screen. Treat callback counts,
SSE frames, and REST responses as wire evidence, and hand the pixel-level render to the operator's
eyeball as the last leg the orchestrator cannot observe.
