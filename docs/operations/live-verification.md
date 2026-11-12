# Live verification — proving a change on a running instance

How to exercise a KubeCoder change end to end against a live instance, without a Telegram client
and without hand-building an environment. This is the cluster companion to the subprojects' sandbox
suites ([controller](../../controller/docs/testing.md), [worker](../../worker/docs/testing.md),
[bot](../../bot/docs/testing.md), [mcp-server](../../mcp-server/docs/testing.md)), which prove code
against fakes and in-process seams; only a live instance runs the whole
controller→worker→bot→cluster stack for real. Three companions carry the techniques that do not run
through the controller API: [live-state-reads.md](live-state-reads.md) (the env's ZFS tree and the
controller's read paths), [live-event-channels.md](live-event-channels.md) (the worker's SSE stream
and its MCP tools), and [live-image-checks.md](live-image-checks.md) (a new worker or env image).

A slice's own checks run against `kubecoder@dev` ([slice-test-plan.md](slice-test-plan.md));
`kubecoder@prd` is the target for ad-hoc and post-promotion verification. Every technique here is
identical on both — substitute the namespace, host path and base URL from
[stages.md](stages.md) and change nothing else.

Disruptive *cluster* actions are free while verifying: recreate envs, cycle pods, read logs and
events, no per-action confirmation. Point throwaway envs at the disposable
`pvginkel/KubeCoderTestRepo` so a destructive check never disturbs a real env. The gated steps are
the ones that move code — a push, a `Promote-PRD` promotion, a KubeCoderDeploy commit
([deploy-operations.md](deploy-operations.md)). Under the driver's devlock a slice's test phase is
pre-authorized for its pushes, a KubeCoderDeploy push among them
([slice-test-plan.md](slice-test-plan.md) §1); the promotion stays the operator's.

## The access spine

**Every `kubectl` here runs in the `iac` toolchain sidecar** — the dev container ships no `kubectl`,
`helm`, `terraform`, `bao` or `step`, so an environment that runs these procedures declares
`- use: iac` in its `config.yaml` and every command below carries the `cexec iac` prefix. Three
mechanics the form depends on, none of them guessable from a command line:

- A `KUBECONFIG=…` prefix still belongs in **front** of `cexec`: the tilde expands in the dev
  container's shell, the variable crosses the mirror
  ([cexec-env-mirror.md](../../worker/docs/cexec-env-mirror.md)), and the sidecar mounts the
  identical `~/.kube` projections the dev container does (D117).
- Each `cexec` call gets a **fresh** remote shell, so a procedure whose steps share exports is one
  `cexec iac sh -c '…'` call rather than several.
- A port-forward is backgrounded by backgrounding the **`cexec` invocation**, never with a `&`
  inside the remote command — a client disconnect kills the remote process group
  ([exec-socket.md](../../worker/docs/exec-socket.md)). The forwarded port is reachable from the dev
  container either way: the pod shares one network namespace, so a `127.0.0.1` bind is pod-scoped
  ([pod-internal-trust.md](../platform/pod-internal-trust.md)).

One admin kubeconfig reaches both instances: **`~/.kube/config-prd-write`** is full admin on the
single prd cluster, so it reads `kubecoder-dev` and `kubecoder-prd` alike despite its name. A
same-shaped `~/.kube/config-dev-write` exists but addresses a *different* homelab cluster — never
use it for KubeCoder-dev. Both files, and the `capabilities.kubePrdWrite` / `kubeDevWrite` keys an
environment's `config.yaml` sets to ask for them, are **this deployment's** declaration — the
`controllerConfig.kubeconfigs` list in `/work/KubeCoderDeploy/chart/values.yaml` — rather than
a fixed shape of the product. Ungranted, the file is **absent**: `~/.kube` is rebuilt with the pod
and holds exactly the granted set, so a missing file means a missing grant and not a broken
projection. The default `~/.kube/config` is read-only on dev and read-only on prd everywhere but
the `development` namespace, where that same identity also holds `edit`.

- **Controller Service** `kubecoder-controller`, port `8080`. Its `targetPort` is `8090`, the
  ingress sidecar, which routes `/help/` and `/desktop/` to the manual container and everything
  else to the controller on 8080 ([controller-ingress.md](../platform/controller-ingress.md)) — so a
  port-forward to the Service exercises the real front door:

  ```bash
  KUBECONFIG=~/.kube/config-prd-write cexec iac kubectl -n <namespace> port-forward svc/kubecoder-controller 18080:8080
  ```

- **A surface-① bearer** — the bot's client credential, Secret `kubecoder-client-token-bot`, key
  `token`, base64:

  ```bash
  cexec iac kubectl -n <namespace> get secret kubecoder-client-token-bot -o jsonpath='{.data.token}' | base64 -d
  ```

  It authorizes surface ① like any named client's credential; every `/environments…` route needs
  `Authorization: Bearer <token>`. `GET /healthz` and `GET /readyz` are open. Hand-verification and
  the bot share this one credential, so revoking the bot takes these commands with it — and, on the
  [fleet stream](live-event-channels.md), borrowing it moves the bot's own notification cursor. Where
  that matters, mint a credential of your own with `POST /clients` and revoke it with
  `DELETE /clients/{name}` when you are done
  ([client-credentials.md](../../controller/docs/architecture/client-credentials.md)); it is
  displayed once, at the moment it is minted.
- **Env pods are named after the env-id** and labelled `homelab.local/env-id=<env-id>`. An env-id is
  `<repo-slug>-<6 hex>`, minted per create. The main container is named `dev` (the deployed
  profile's `mainContainer.name`); catalog services and toolchains are further sidecars in the same
  pod.
- **Controller pod**: container `kubecoder-controller`, with the ZFS env-storage share mounted
  read-write at `/zfs`.

## Driving the controller API

Almost every live check drives surface ① and reads the cluster back:

```bash
KUBECONFIG=~/.kube/config-prd-write cexec iac kubectl -n kubecoder-prd port-forward svc/kubecoder-controller 18080:8080 &
TOKEN=$(KUBECONFIG=~/.kube/config-prd-write cexec iac kubectl -n kubecoder-prd get secret kubecoder-client-token-bot -o jsonpath='{.data.token}' | base64 -d)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18080/environments
```

The `&` on the first line backgrounds the `cexec` client in the dev container, which is what keeps
the forward alive; the `curl` runs in the dev container against the pod-scoped `127.0.0.1`.

The lifecycle routes are `POST /environments {"repo":"owner/Name"}` (create),
`GET /environments`, `GET /environments/{id}`,
`POST /environments/{id}/{stop,start,kill,reset,restart}`, `DELETE /environments/{id}`, plus the
`…/tunnel`, `…/sessions` and `/clients` sub-surfaces and the two SSE streams
([live-event-channels.md](live-event-channels.md)). The full inventory —
including `/projects`, `/repos`, `/profiles`, `/capacity`, `/catalog` and `/logs/{envId}` —
is [route-inventory.md](../../controller/docs/architecture/route-inventory.md).

Prefer a **throwaway** env created against `pvginkel/KubeCoderTestRepo`: every env pod shares one
ZFS home (D061, [shared-home.md](../platform/shared-home.md)), so envs are shared state and a
destructive check on a real one is not recoverable. Create it through that `POST /environments`
route on the instance under test. The `kubecoder-fleet` MCP tools a `fleetAdmin` session holds are
not a shortcut: they drive the control plane *this* environment runs on (kubecoder-prd), so a
`create_environment` call there lands a real env on prd, not a throwaway on kubecoder-dev.

**Shut a throwaway env down when done — do not delete it.** Stopping frees the resources and leaves
it restartable.

## Proving an optional `controllerConfig` key on dev

An optional `controllerConfig` key defaults to empty, so a slice that adds one and leaves it unset
runs on dev with the feature idle. A test phase proves the key live by setting it on dev through git
and taking it back out the same way — a commit to dev's stage file, `config/dev/values.yaml` in
KubeCoderDeploy, then its revert. That is Path 3 of [deploy-operations.md](deploy-operations.md):
the commit is on `main` and changes no file prd renders, so a promotion that carries it changes
nothing on prd, and D178 needs no exception. Declare the key in that file only; the shared
`chart/values.yaml` reaches prd at the next promotion ([config-key-rollout.md](config-key-rollout.md)).

1. **Confirm dev runs the image that knows the key**: `track_build.py` on the Build-Main that
   carries the slice exited `0` with `kubecoder-dev` rolled (Path 1). A value that lands ahead of
   that image is a half-landed pair: dev's controller refuses to start, and neither the build nor
   the sync goes red ([deploy-hazards.md](deploy-hazards.md)).
2. **Commit the value and push.** Pull `main` first, since every Build-Main commits its pins into
   this same file. Add the key at the end of the `controllerConfig:` block, clear of the `images:`
   pins, so a pin commit landing in between cannot conflict with the revert. A key that a startup
   guard pairs with something outside the file, such as a Secret, needs that half confirmed in
   `kubecoder-dev` first ([deploy-hazards.md](deploy-hazards.md)). Run KubeCoderDeploy's
   `kc project test` and the render-load check
   ([cross-repo-tasks.md](../conventions/cross-repo-tasks.md)) in its dev form —
   `config/dev/values.yaml`, `kubecoder-dev`, `hook.stage=dev`, since prd's render does not carry
   the key — then push with Path 1's credential helper.
3. **Wait for Argo to roll the controller.** The value changes the `controllerConfig` checksum on
   the controller's pod template, so the sync rolls it with no further step. Look rather than wait
   for a red: the live ConfigMap carries the key, and the controller pod is `Running` with every
   container ready and is younger than the push:

   ```bash
   cexec iac kubectl -n kubecoder-dev get configmap kubecoder-controller-config -o jsonpath='{.data.controller\.yaml}' | grep -n '<key>'
   cexec iac kubectl -n kubecoder-dev get pod -l app.kubernetes.io/name=kubecoder-controller
   ```

   The same checksum is the deployment id, so the roll also restarts every running env pod on dev
   ([deploy-operations.md](deploy-operations.md)); a stopped env takes the key at its next start.
4. **Verify** the behaviour the key turns on, through the controller API against a throwaway env.
5. **Revert and push, whatever the check found.** Pull again, `git revert` the value commit, push,
   and look again: the ConfigMap no longer carries the key, and a new controller pod is `Running`
   with every container ready. The revert removes a defaulting key, so the image that knows it
   boots on its default ([config-key-rollout.md](config-key-rollout.md)); it rolls dev's running
   env pods a second time.

## The connect picker cannot be probed non-interactively

There is no non-interactive way to observe the `kc session` picker in a live pod, and the obvious
probes are **mutating**: `kc`'s TTY check is a real-terminal test (`term.IsTerminal`), not the
`os.ModeCharDevice` idiom, so a pipe and `/dev/null` both read as non-interactive — and without a
terminal, bare `kc session`, `kc session --new` and `kc session --no-attach` all **create** a
session. Only `--ui` and `--attach` refuse instead. `echo | kc session` in a loop accumulates
sessions. Use `kc session list` — read-only, unfiltered across both session kinds. The sibling verb
`kc session attach <name>` is safe too (it never creates, and without a terminal it refuses before
attaching anything), but for that reason it cannot demonstrate an attach either. The per-flag
behaviour is [connect-cli.md](../../worker/docs/sessions/connect-cli.md).

`kc` is one of seven names on the PATH for the single worker binary, which dispatches on its
`argv[0]` basename (D125) — `worker` is the env daemon, `cexecd` the tool sidecar's exec daemon,
`kanikod` the image builder's daemon, `renderpolicy` the policy-render init's managed policy render,
`cexec` the exec short-circuit, `kaniko` the image-builder client, anything else the user CLI; an
eighth, `sandboxinit`, is set only by the binary's own re-exec into a sandboxed session's box. The
seven resolve on the dev container's PATH via `/opt/kubecoder/bin` and its
`imagebuilder` subdirectory ([binary-modes.md](../../worker/docs/binary-modes.md)). Every name but
`kaniko` also resolves inside a tool sidecar, for the commands the exec daemon there starts — so a
nested `cexec go sh -c 'cexec python …'` is an ordinary check to run
([exec-socket.md](../../worker/docs/exec-socket.md)).

## Never copy Claude credentials between envs

When live-testing anything that needs a signed-in Claude, run a fresh `/login` **inside** the env.
Never copy `~/.claude/.credentials.json` from another machine or env: Anthropic single-use-rotates
the refresh token, so two Claude instances backing the same token family in separate files
invalidate each other on the next refresh and the copy 401s. Reuse detection can revoke the whole
family, logging out both sides.

D061 makes this a live-verification hazard specifically: every env pod shares the one ZFS home, so
all envs share a single `~/.claude/.credentials.json` and two concurrent envs driving Claude auth
can rotation-race that one file. Keep a single signed-in env for auth-dependent flows rather than
juggling several. The controller reads the same file for the subscription's usage and never
refreshes it, so it is no party to that race — and it is why `GET /usage` goes `token-expired` once
no `claude` anywhere has refreshed the token: run any `claude` turn in an env, and the next poll
reads fresh ([usage.md](../../controller/docs/surfaces/usage.md)).

## Wire proof is not UX proof

A signal firing on the wire does not prove the user-facing feature rendered. Subscribing to the
controller's fleet stream and counting the frames a lifecycle action produces
([live-event-channels.md](live-event-channels.md)) tells you what the controller pushed — it proves
the **wire**, not that the Telegram card updated the way the change intended. The bot's own leg is
provable the same way and no further: its log says it connected (`fleet subscription established`)
and the controller's access log shows the one long-lived `GET /stream` from the bot's pod IP, which
is a channel that is open, not a message that was rendered. Treat frame counts and REST responses as
wire evidence, and hand the pixel-level render to the operator's eyeball as the last leg the
orchestrator cannot observe.
