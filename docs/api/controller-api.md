# Surface ① — Controller REST API (north, inbound)

**Producer:** controller. **Consumer:** the Telegram bot and the MCP adapter
(D151), plus the in-pod clients that call for their own environment under the per-env self-action
principal below (D101). Everything the operator can do is a call here (D043). Cross-cutting
conventions (no versioning, problem+json, idempotency, async-with-events) are in
[`README.md`](README.md); base URL is the controller Service, e.g.
`http://kubecoder-controller:8080`.

### Authentication — named client principals + per-env self-action principal (D102, D224)

Every route requires `Authorization: Bearer <token>` **except** the **ten open routes** — the two
health probes, the three browser-followed redirects (`GET .../tunnel/open`, `GET .../ssh/open`,
`GET /logs/{envId}`), the unauthenticated `GET /catalog`, KubeCoder's own address (`GET /address`),
its root certificate (`GET /ca.crt`), and the two client-enrollment routes a machine holding no
credential has no bearer to call anything else with (`POST /clients/enrollments`,
`GET /clients/enrollments/{requestId}`), each stated at its own section below — and resolves the
bearer to a **principal**:

- a **named client's credential** — one credential per client, each holding its own → a **client
  principal** carrying that client's stable **name**, and
  **unrestricted**: every named client authorizes every route. The model is flat — naming the
  clients buys identity, not per-client scoping;
- a **per-env self-action token** `"<env-id>.<secret>"` (delivered into the env pod, see
  [worker-api.md](worker-api.md)) → an **env-scoped** principal authorized **only** on a whitelisted
  self-action route **and only** when the route's `{envId}` is the token's own env. The whitelist is
  **default-deny** and holds **`restart`**, **`stop`**, **`rename`**, **`read`** (the env's own
  state, both ways it is served: `GET /environments/{envId}` and the pushed
  `GET /environments/{envId}/state` stream, and its `GET /environments/{envId}/image-drift`),
  **`timers`** (the timers of the env's own project,
  through the env-scoped family of [Timers](#timers--per-project-scheduled-prompts)) and
  **`check`** (restart's composition check on a manifest the caller sends,
  `POST /environments/{envId}/manifest-check`) — each
  callable by an env principal only for its own env. Everything else, `reset` and the fleet-wide
  `/timers` included, is operator-only: callable by any named client, never by an env principal.

A client credential is **fully opaque** — it carries no structure, nothing parses one, and no client
name is readable out of the string. The name lives in the controller's record of the client, not in
the credential, so replacing a client's credential swaps the secret and leaves the name: durable
per-client state the controller keys by that name survives the replacement. A controller holding
**no** client credential denies every client bearer rather than opening the surface.

Named clients come in **two halves**, disjoint and both resolved on every request
([Clients](#clients--the-named-client-credential-lifecycle) is the routes). A **static** client is
chart-provisioned — one Secret per client, arriving as `KUBECODER_CLIENT_TOKEN_<NAME>` — and is
revoked by dropping that entry from the stage values and redeploying, after which the controller no
longer holds it. A **minted** client is a record in the controller's durable store, created by
`POST /clients` or by an approved enrollment and revoked by `DELETE /clients/{name}`; that
revocation takes effect on the **next request**, with no controller restart. A store record whose
name a static client also holds is dropped at startup, the static client winning, so a name resolves
to exactly one client.

The store holds a **name and a one-way digest** per minted client and never the credential, so a
minted credential is displayable **exactly once** — on the response that mints it, or on the one
enrollment poll that collects it — and no later read of any surface returns it again. A name holds
at most one record: minting for a name that already holds one **replaces** it, and the displaced
credential stops working at that moment.

A recognized env principal on a non-whitelisted route or a different env's route → `403 forbidden`,
no action; an absent / unparseable / unknown / non-matching bearer → `401 unauthenticated`. The
self-action token is **distinct** from the per-env control token (surface ③); the per-hop-token rule
in [`README.md`](README.md) holds.

---

## Resource: `Environment`

The central object. One per running/stopped dev environment. The controller
reconstructs it from k8s objects labelled `homelab.local/env-id` — there is no database
(D019).

```jsonc
{
  "envId": "acme-widgets-a3efb1",              // <slug>-<6 hex>; slug = lower(namespace-project) (D027)
  "name": null,                                // optional display name (D112); null when unset → callers fall back to envId. Given at create, set/cleared via POST .../rename
  "managedBy": "pilot",                        // the client that manages the env, set once at create; ALWAYS PRESENT, null when no client does. See below
  "repo": "acme/Widgets",                      // the repo the manifest came from (the create reference)
  "ref": "develop",                            // branch from the manifest (D027) — NOT a create input
  "repos": [                                   // every repo the env declares, the primary FIRST — see "Declared repos" below. ALWAYS PRESENT, in every status
    { "url": "https://github.com/acme/Widgets.git", "dir": "/work/Widgets", "shared": false, "ref": "develop" },
    { "url": "https://github.com/jdoe/Thing.git", "dir": "/work/libs/thing", "shared": true, "ref": null }
  ],
  "profile": "claude-dev",                     // the profile the env is COMPOSED on, re-derived from the on-disk manifest: its `profile` when the catalog holds that name, else the deployment default. That fallback is the projection's alone — composition never substitutes a profile, it refuses one the catalog does not hold
  "status": "running",                         // see state machine
  "mode": "normal",                            // normal | recovery — which shape the pod was composed from (D205). `normal`: the env's own .kubecoder/config.yaml. `recovery`: the constant floor, because the controller refused that file (or could not read the secret catalog); the refusal itself rides `issues` as the one error entry, and such an env projects no `services`, no `ports`, `ref: null`, `repos` naming the primary alone and `capabilities.github: none` whatever the file on disk says. DURABLE state, written only by bring-up: it survives a stop and every op transition, and is left only by a bring-up that composes the env's own manifest. Consumers branch on THIS, never on issue prose
  "statusReason": null,                        // human string: the newest recorded error's `detail`, else a curated lifecycle phrase while coming up ("Downloading <image>", "Image pull failed: <image>", "Starting pod") — never the raw k8s reason token; an error whose detail is null (a title-only entry) rides no reason at all, so an `error` env may carry none

  "pod": {                                     // null iff no live pod — a stopped env; a deleting one keeps it until the pod is gone
    "phase": "Running",                        // mirrors k8s pod phase
    "ready": true,                             // k8s pod Ready = AND of all containers (worker + sidecars)
    "nodeName": "node-1",
    "startedAt": "2026-06-16T18:25:10Z",
    "restartCount": 0,                         // a plain count of involuntary restarts
    "restartReason": null,                     // the WHY of the last involuntary restart — the raw k8s token (OOMKilled/Error/CrashLoopBackOff/Evicted); null on a clean pod. A pod FACT beside the count, not an advisory: D165 binds the advisory surface to `issues`
    "restartExitCode": null                    // the exit code of the instance that died, where one was surfaced; null on a clean pod, on an involuntary termination that reports no code, AND on a container mid-backoff (a `CrashLoopBackOff` reason comes from the waiting state, which carries no code) — so a null here does not mean none was reported, and it is never assumed present alongside a reason
  },

  "setup": {                                   // advisory per-step setup status, forwarded from the worker; PRESENCE-derived, not status-suppressed — the controller emits whatever its worker-status cache holds and `null` when it holds nothing, so a stopped or unreachable env (cache entry evicted) shows no stale prior-run blob
    "overall": "succeeded",                    // running | succeeded | failed — never skipped at the overall level
    "steps": [                                 // status ∈ running | succeeded | failed | skipped; advisory only, does NOT gate readiness
      { "name": "apt-install", "command": "apt-get install -y openjdk-8-jdk",
        "status": "succeeded", "outputTail": "Setting up openjdk-8-jdk ..." },
      { "name": "setup-1", "command": "uv sync",   // names are derived: apt-update, apt-install, project-setup-<repoDir>, setup-<n>
        "status": "succeeded", "outputTail": "Resolved 42 packages" }
    ]
  },
  "setupRunning": false,                       // is that advisory sequence still RUNNING? The controller's projection of the worker's `setupFinal` claim (surface ③ `GET /status`), gated on worker-status-cache presence exactly like the blob above — an env the controller holds no status for answers `false`, never a stale `true`. ALWAYS PRESENT, never null: absence is how the blob answers "nothing to report", and a boolean cannot borrow that. NOT derivable from `setup.overall`, which reads `succeeded` in every gap between one step's outcome and the next step being appended; that gap is why the worker carries finality as a field of its own, and why a consumer showing setup progress reads THIS rather than the blob

  "issues": [                                  // the env's ONE error/warning channel (D165); ALWAYS PRESENT — [] when there are none, never null, never absent
    { "severity": "error",                     // error | warning — error ONLY when the environment can't start; everything else is a warning. There is no info level
      "title": "Bring-up failed",              // required one-line prose; producers own their own wording
      "detail": "image pull backoff",          // optional longer prose, operator-facing; null on a title-only entry, which a producer with nothing actionable to add files deliberately — as the bring-up/teardown catch-alls do, leaving their exception text in the controller's log
      "time": "2026-07-18T10:00:00Z" },        // when it happened, for an entry recorded at the time; null for one re-derived on every read
    { "severity": "warning", "title": "The environment runs an outdated worker",
      "detail": "The environment is still running a worker from a previous KubeCoder deployment. Stop it and then start it again to move it onto the current one.", "time": null }
  ],                                           // entries are PURE PROSE — no kind, no id, no discriminator to branch on, and no action payload
  "cleanupPending": false,                     // the actionability an entry does not carry: true when the env has dead weight POST .../repos/cleanup would remove

  "capabilities": {
    "capacityExempt": { "enabled": false },    // does this env stand outside its node's environment count? the
                                               // repository's `capabilities.capacityExempt` — see the note below
    "codeTunnel": { "enabled": true,           // is a code tunnel composed into env pods? DEPLOYMENT-WIDE like samba,
                                               // mirroring `controllerConfig.codeTunnel.enabled` — see the note below
                    "autoStart": false,        // that same block's `autoStart`, not a per-repo or per-profile setting
                    "state": "active",
                    "url": "https://kubecoder.example.com/environments/acme-widgets-a3efb1/tunnel/open" },
    "editor":     { "state": "running",        // none | starting | running | failed — VS Code's web server behind the
                                               // worker's gate, in EVERY env with no switch — see the note below
                    "address": "10.42.3.17:44558",  // the pod's IP and the gate's port; present iff `running`, else null
                    "basePath": "/code/acme-widgets-a3efb1",  // on every read, a stopped env's included
                    "opens": "/work/Widgets/Widgets.code-workspace" },  // present iff `running`, else null
    "fleetAdmin": { "enabled": false },        // may the Claude in this env act on the WHOLE fleet, through KubeCoder's
                                               // own north MCP adapter? RESOLVED, not the repository's ask — see the note below
    "github":     { "level": "rw" },           // none | rw
    "samba":      { "enabled": true },         // is the Samba /work sidecar composed into env pods? (D170; switch is D139)
                                               // DEPLOYMENT-WIDE: mirrors the presence of the controller's `samba`
                                               // config block, so identical on every env in a list. "Composed", not
                                               // "up" — not gated on status or sidecar readiness. The share is fixed
                                               // at /work on endpoints.host, so no host/share/port rides along.
    "sshd":       { "enabled": true,           // is an unprivileged sshd composed into env pods? DEPLOYMENT-WIDE like
                                               // samba, mirroring `controllerConfig.sshd.enabled` — see the note below
                    "state": "running",        // disabled | awaiting-identity | starting | running | failed
                    "url": "https://kubecoder.example.com/environments/acme-widgets-a3efb1/ssh/open" }
  },

  "services": [                                // native sidecars composed from controller-owned YAML (D029); re-derived from the on-disk manifest, then filtered to what the live POD holds — an entry the pod does not hold, or one naming no catalog service (pod or not), is absent here, not listed as failed
    { "name": "postgres", "state": "ready",    // state is the POD's readiness (ready | pending), the same on every entry
      "exposedPorts": [],                      // ports opted into the LB Service, if any
      "lastTermination": {                     // the most recent termination of the service's container, as the pod's container status reports it; ALWAYS present, null where the container has not terminated since its pod was created and for an env with no pod
        "reason": "OOMKilled",                 // the pod's own token (OOMKilled | Error | Completed | ...); null where the status carries none
        "exitCode": 137,                       // null where the status carries none
        "finishedAt": "2026-11-12T08:15:30Z"   // the instant that run ended; null where the status carries none
      } },
    { "name": "minio", "state": "ready",
      "exposedPorts": [ { "port": 9000, "type": "http",
                          "url": "http://acme-widgets-a3efb1.envs.example.com:9000" } ],
      "lastTermination": null }
  ],

  "ports": [                                   // application ports the repo exposes
    { "name": "web", "port": 5000, "type": "http",   // type ∈ http | https | tcp | udp | tcp/udp (D084); only http/https carry a url, the L4 types are addressed as host:port
      "url": "http://acme-widgets-a3efb1.envs.example.com:5000" }
  ],

  "endpoints": {
    "host": "acme-widgets-a3efb1.envs.example.com",   // the one host the env is reached at, null while there is none — see the note below
    "dnsName": "acme-widgets-a3efb1.envs.example.com",   // the env's DNS name, `<env-id>.<dnsSuffix>`; null where the deployment configures no suffix
    "loadBalancerIP": "192.0.2.37"             // the first address the env's load balancer gave it, IPv4 or IPv6; null while there is none. Held for the env's lifetime, even stopped
  },

  "logsUrl": "https://kubecoder.example.com/logs/acme-widgets-a3efb1",
                                               // the controller's OWN short redirect to the env pod's Headlamp
                                               // container logs (D171); DERIVED (KubeCoder's own address +
                                               // our route), never configured on a consumer. null iff
                                               // controllerConfig.headlampLogsUrl is unset or KubeCoder has no
                                               // address. NOT gated on status — see below.

  "memoryLimit": "8Gi",                        // read from the composed profile's main-container YAML (D030), so it follows the `profile` field above, its fallback included
  "storage": { "envFolder": "/tank/acme-widgets/envs/a3efb1" },  // <zfsHostPath>/<slug>/envs/<hash>

  "createdAt": "2026-06-16T18:24:55Z",
  "updatedAt": "2026-06-16T18:25:40Z",
  "lastEnvActivity": "2026-06-16T21:14:03Z"   // when the env was last used — the instant of this read while it is in use, else the newest use recorded; ALWAYS PRESENT, null when nothing is recorded yet. See below
}
```

The env **is** its manifest repo, so there is no `project` object — the other repos come from the
manifest (D027) — and no `capabilities.secrets`, because secrets are env vars the manifest names
(D031).

**Declared repos (`repos`):** one `{url, dir, shared, ref}` entry per repo the environment
declares. The primary repo comes **first**: `url` is the one the controller clones it from, on the
deployment's `github.cloneHost`; `shared` is `false`; `ref` is the manifest's top-level `ref`. Each
`.kubecoder/config.yaml` `repos:` extra follows in declared order, its `url`, `shared` and `ref` as
written. `dir` is the **absolute in-pod checkout directory** — `/work/<Name>` for the primary,
`/work/<path>` for an extra, which for a shared repo is where the pod mounts the project's clone —
never the manifest's relative `path`. The list is present in **every** status and is **read live**
off the on-disk manifest on every read, so an extra added to `config.yaml` is listed before the
restart that clones it, and after an edit the list can run ahead of the running pod. An env with no
readable manifest — `recovery` mode, no `config.yaml`
(D060), or an invalid one — lists its primary repo alone, with `ref: null`.

**Environment `mode` (D205):** every environment declares one of two modes, and the pair is closed —
a third is a decision, not an omission. `recovery` is what a config fault costs: the pod is a **constant**
floor (the dev container from deployment values, the env's own dataset, its tokens and the worker
daemon — no services, tools, ports, overlays or shared repos, and `github: none`), so a broken
`.kubecoder/config.yaml` never costs a working pod and never leaves an env without one. The mode is **durable
state written only by bring-up**, from that attempt's own outcome, so it survives a stop and every
op transition and a stopped env in `recovery` is still in `recovery`; a bring-up that composes the
env's own manifest successfully is the only way out. Consumers key their banners off this field and
never off issue prose. *Live migration:* none is performed and none is owed — an environment whose
`metadata.json` predates the field reads as `normal`, which is what it was, and the first metadata
write after the deploy rewrites the record with the field present.

**Port `type` (D084):** the enum on `ports[].type` and `services[].exposedPorts[].type` is `http |
https | tcp | udp | tcp/udp`. `http`/`https` carry an application `url`, the type's own scheme on
`endpoints.host` with the port's number, and `url: null` while that host is `null`; `https` is a
program that speaks HTTPS itself, so its link is `https` on a name and on an IP address alike.
`tcp`, `udp` and `tcp/udp` carry `url: null` and are addressed as a bare `host:port`. The composed
env LoadBalancer Service derives its k8s ports from the type: `http`/`https`/`tcp` → one port,
protocol `TCP`; `udp` → one port, protocol `UDP`; `tcp/udp` → **two** entries on the same port
number (`TCP` then `UDP`). Each leads to the same number in the pod, but for one: an `sslOffload` port
on a deployment without an HTTPS proxy leads to the worker, which ends its HTTPS there and passes plain
HTTP on to the program ([worker-api.md](worker-api.md#the-envs-https-ports)). That holds for a caller
inside the cluster as well. That Service also sets `externalTrafficPolicy: Local`, which preserves
the client source IP.

**What an env is reached at (`endpoints.host`):** the controller's own answer, and the one everything
that links to the env, or shows its share, goes by — no client works it out a second time. It is the
env's DNS name where the deployment configures a suffix (`exposure.dnsSuffix`), else the first
**IPv4** address among those the env's load balancer gave it, else `null`. An IPv6 address is never a
host, since Telegram refuses a whole message for one button that links to one, so an env that has no
other reads `null` beside its `loadBalancerIP`. Read at each projection, off what the controller
watches: an address that comes or changes is in the next frame, with no restart. `host` and
`dnsName` are both **always present**, and a client links to nothing where `host` is `null`: every
port's `url` and `capabilities.sshd.url` are then `null`, and there is no share to show. An env that
is `running` with a LoadBalancer Service and no host carries a warning on `issues` that says so, and
it goes once the address is there.

One env's links in both setups, for a port `web` on 5000 and an `https` port on 5443:

| | `exposure.dnsSuffix` is `envs.example.com` | no suffix |
|---|---|---|
| `endpoints.host` | `acme-widgets-a3efb1.envs.example.com` | `192.0.2.37` |
| `endpoints.dnsName` | `acme-widgets-a3efb1.envs.example.com` | `null` |
| `http` port | `http://acme-widgets-a3efb1.envs.example.com:5000` | `http://192.0.2.37:5000` |
| `https` port | `https://acme-widgets-a3efb1.envs.example.com:5443` | `https://192.0.2.37:5443` |
| `sslOffload` port, an HTTPS proxy set up | `https://web.acme-widgets-a3efb1.envs.example.com` | `https://192.0.2.37:5000` |
| `sslOffload` port, no HTTPS proxy | `https://acme-widgets-a3efb1.envs.example.com:5000` | `https://192.0.2.37:5000` |
| `ssh/open` redirects to | `…/ssh-remote+ubuntu@acme-widgets-a3efb1.envs.example.com/…` | `…/ssh-remote+ubuntu@192.0.2.37/…` |

**Offloaded-port `url` (D086):** an `http` port that opts into HTTPS edge offload (`sslOffload:
true` in the manifest) always has an `https` link. Where the deployment has an HTTPS proxy it is
`https://<port-name>.<dns-name>` (e.g. `https://web.acme-widgets-a3efb1.envs.example.com`) —
**forced `https`, no `:port`**: the edge proxy terminates TLS for that hostname and proxies to the
plain-HTTP upstream, and `http://<dns-name>:<port>` keeps working. What says that there is one is
`exposure.frontServiceAnnotations` holding anything, beside a suffix to name the host under.
Everywhere else the link is `https://<endpoints.host>:<port>`, and the env's worker answers there with
[a certificate that KubeCoder makes](#the-environments-certificates). The link opens without a warning
on a machine that has KubeCoder's root. It doesn't open where `endpoints.host` is an address outside the
root's private ranges, nor while the worker has no certificate: nothing of the program goes out on that
port then, in plain neither. A plain request to it never reaches the program there, and is led on to the
`https` link where there is a certificate. So `http://<dns-name>:<port>` keeps working with an HTTPS
proxy alone. The link is there in every case, and an env whose HTTPS is missing or about to end carries
a warning on `issues`. Derivation only — the `Port` field set is the same.

**Dead-weight repo copies:** the controller detects repo copies on disk that are no longer wired
into the env — a **shadowed** per-env checkout left behind after the repo became shared, or an
**orphaned** shared clone left behind after the repo became non-shared. They are **not** enumerated
on the wire: what a consumer sees is a warning `issues` entry whose prose names the copies, plus
`cleanupPending: true`, the actionability an entry deliberately does not carry. Both are
**re-derived on every read**, so a copy the operator has just removed stops being reported on the
next read rather than at the next bring-up. Removal is the bulk `POST .../repos/cleanup`, which
takes no body and deletes every copy the env currently reports; there is no per-copy selector.

**Headlamp logs link (`logsUrl`, D171):** the **controller's own** short route
`/logs/<envId>` under [KubeCoder's own address](#kubecoders-own-address) — the same shape as the
surfaced tunnel `url` — which `307`-redirects to the operator's real Headlamp container-logs deep
link. That deep link is **never** surfaced. The value is **derived**, never configured on a consumer:
the controller builds it from its own address plus a route it owns. It is `null` **iff**
`controllerConfig.headlampLogsUrl` is unset — exactly when the route would `404` — or KubeCoder has
no address, so a consumer renders the link iff it is present. Unlike the tunnel link it is **not** gated on env status or on a
live worker: a stopped, failed or provisioning env still carries it. It rides the shared projection
seam, so a read and a state frame carry it identically.

**Code tunnel (`capabilities.codeTunnel`):** `enabled` is **deployment-wide** — it mirrors
`controllerConfig.codeTunnel.enabled`, so it is identical on every env in a snapshot and says a
tunnel is *composed*, not that one is up. `autoStart` mirrors the same block's; neither a repository
nor a profile can ask for a tunnel. `state` and `url` are worker-derived, gated on
worker-status-cache presence: an env the controller holds no status for (stopped, unreachable) reads
`inactive` with no `url`, and so does every env once `enabled` is false — from the pod's next roll,
since an env keeps the input it was composed with until then.

**Fleet reach (`capabilities.fleetAdmin`):** `enabled` is the **resolved** answer to a two-half
switch, not the repository's ask: the env's `capabilities.fleetAdmin` and the MCP adapter reference
this controller was handed must **both** hold. An env that asks on a deployment that can hand it no
adapter reads `false` here and carries a warning on `issues` naming the deployment as the missing
half (D199) — the two are mutually exclusive by construction, and the env starts either way. A
manifest-less env (recovery, or a `config.yaml` deleted or gone invalid after compose) reads `false`
on `github.level`'s footing beside it: nothing records the grant its running pod was composed with
(D045). Per-env, unlike `samba` and `sshd` — two envs on one deployment differ. Resolved at read
time, not read back off the running pod: an ask turned on (or an adapter the deployment gains) after
a pod was composed reads `true` from the next read, and the pod carries the adapter from its next
roll — an env keeps the input it was composed with until then, as `codeTunnel` above; the mirror
case reads `false` over a pod still carrying one.

**Capacity exemption (`capabilities.capacityExempt`):** `enabled` is the env's own
`.kubecoder/config.yaml` `capabilities.capacityExempt` (default `false`), with no deployment half.
An exempt env holds no slot under its node's `maxEnvironments`: it is left out of the admission
gate's count whatever its status or pod, and its `start`, `restart` and `reset` are never refused on
that count — only on a target node with no cap at all, like any env's
(D140). Its pod's memory still counts in `GET /capacity`'s `committedMemory`. A **create** is held
to the count like any other: it is admitted before the checkout that carries the key exists.
Resolved at read time from the env's **current** manifest, so an edit to the key reads from the next
read with no restart, and the gate applies it from then on. A manifest-less env (recovery, or a
`config.yaml` absent or invalid) reads `false` and is counted: the file must be there for the env to
be exempt. Per-env, like `fleetAdmin`.

**SSH transport (`capabilities.sshd`):** `enabled` is **deployment-wide** — it mirrors
`controllerConfig.sshd.enabled`, so it is identical on every env in a snapshot and says the sshd is
*composed*, not that it is up. `state` and `url` are worker-derived, gated on worker-status-cache
presence exactly like `codeTunnel`'s: an env the controller holds no status for (stopped,
unreachable) reads `disabled`. `url` is the controller's own `/environments/{envId}/ssh/open`
redirect under [KubeCoder's own address](#kubecoders-own-address), present **iff** `state` is
`running`, `endpoints.host` is not `null` and KubeCoder has an address, never the raw
`vscode://vscode-remote/ssh-remote+…` deep link that route targets (D089). A `failed` sshd, one stuck `awaiting-identity`, and one running without a certificate while
`stepCa` is configured ride `issues` as warnings like any other advisory — they touch neither pod
readiness nor lifecycle, and carry no discriminator to branch on.

**Web editor (`capabilities.editor`):** VS Code's own web server, which the worker runs from the
pod's start in **every** environment of every deployment and publishes on the pod's address alone,
behind its gate ([worker-api.md](worker-api.md#capability-editor)). There is no `enabled`: no
deployment, repository or profile switches it, and nothing acts on it — there is no start, stop or
open route. `state` is the worker's `starting | running | failed`, `failed` alternating with
`starting` while the worker restarts an editor that keeps exiting, or `none` for an env whose worker
status the controller does not hold: a stopped or unreachable env, and one still on a worker from
before the editor, whose status the controller cannot parse until its next start. `address` is
`<pod IP>:<port>`, the port being the one the worker reports its gate on, and `opens` is the folder
a frame that names none opens — `/work/<cwd>`, or the one `.code-workspace` file at that folder's
top level. Both are present **iff** `state` is `running`, and both move with a new pod. `basePath`,
`/code/<envId>`, is on **every** read, a stopped env's included: it names the env by its id, so a
rename or a Reset leaves it. A change of state reaches both streams as soon as the controller pulls
the worker's `status-changed` poke. The editor's token is on no read and no frame: it has
[a route of its own](#get-environmentsenvideditortoken--the-editors-token). An editor that has not
answered for 2 minutes after the pod's start rides `issues` as one warning, which holds across the
restart loop and goes on the first read after the editor answers; like the transport's, it touches
neither pod readiness nor lifecycle.

**Last activity (`lastEnvActivity`):** when the environment was last used, the staleness a sweep
stops idle environments on. The env is **in use** while its worker reports it so (surface ③
`GET /status`'s `activity`, [worker-api.md](worker-api.md)): a VS Code window connected, an open
authenticated SSH or SFTP session — VS Code's own Remote-SSH connection included — or a Claude turn
running in any session, headless included. While the controller's live worker status says the env
is in use, the field is the **instant the projection was assembled**, so a read answers "now".
Otherwise it is the newest use the controller has **recorded** in the env's metadata record, which
is all a stopped env has. The record moves forward only, and in two ways: every `/status` pull folds
in the worker's newest instant of use, and when the controller lets go of a live status that said
the env was in use — a stop, a pod lost or restarted, a dropped stream, a failed pull, a controller
shutdown — it records that moment, because the use ran at least that long. Nothing else moves it: a
stop, a start, a pod restart or a session restore leaves it where real use put it, so a restart is
never read as use. `null` means nothing is recorded yet. It is **not** `updatedAt`, which moves on
every pod start.
- **On the state streams** (this resource's `/state` and the fleet stream) a frame carries the field
  like any other, but a frame moves only when the env goes in or out of use or its recorded value
  moves — **never** because time passed or a heartbeat arrived. An in-use env's frame therefore
  holds the instant *that frame* was assembled, and it ages in the client's hands; a consumer that
  needs the value as of now reads the env (`GET /environments/{envId}` or `GET /environments`).
- *Live migration:* none is performed and none is owed. A `metadata.json` that predates the field
  reads `null`, and the first write of an activity adds the key. After the rollout the Claude half
  fills in from the env's existing transcripts at its next `/status` pull; window and SSH use from
  before the rollout was never recorded and does not exist.

**Managing client (`managedBy`):** the name of the client that manages the environment, `null`
when none does. It is written at create, when the create asked for it (`managed: true`,
[`POST /environments`](#post-environments--create-an-environment)), and it is the client that call
authenticated as — never a value from the body. Nothing changes or clears it afterwards: a start,
stop, restart, rename or reset keeps it, and so does the repair of a corrupt record. It is the
client's name in the controller's one spelling of a client name (lowercase), with no check against
the [client registry](#clients--the-named-client-credential-lifecycle): revoking a client leaves
its name on the environments it managed, and a client later minted under the same name manages
them. Every caller behind the fleet MCP adapter is the one client `mcp`. The field grants nothing
and refuses nothing — any operator client may stop, reset or delete a managed environment. What
reads it: the [list filter](#get-environments--list), and the pick of a timer's or a prompt run's
environment, which never takes a managed one ([How a timer runs](#how-a-timer-runs)).
- *Live migration:* none is performed and none is owed. A `metadata.json` that predates the field
  reads `null`.

### `status` state machine (D012)

```
            create                          ┌── stop ──▶ stopping ──▶ stopped
(none) ─▶ provisioning ─▶ running ──────────┤                           │
            │   │            ▲              └◀── start ◀── starting ◀───┘
            │   │            └── (pod ready after start)
            │   └─▶ error (provision failed; env retained for inspection)
            │
            └─▶ (create refused synchronously: namespace not whitelisted → 403,
                 admission gate → 409; no env created. A missing config is defaulted in
                 (D060) and a refused one brings the env up in recovery mode —
                 neither refuses create.)

any state ─▶ deleting ─▶ (gone)

involuntary pod restart (eviction/OOMKilled/drain/container crash): no restart-specific status —
                 the controller fires an `environment.restarted` event and reports the reason on
                 `pod.restartReason`/`pod.restartExitCode`. A restart the DEV container comes back
                 from files NO `issues` entry: it is transient, and an entry would sit on the card
                 until the env was restarted. A TOOL container that restarted does file one — a
                 standing `warning` naming it, because what setup installed into it is gone until
                 the env gets a new pod. Restarts that pile up with NO READY IN BETWEEN are the crash
                 loop below — on a pod that has never been Ready and on one that served and is now
                 looping down alike — and that one does derive `error` and explain itself
```

`status` is a **pure function** of the recorded desired op, the recorded last-Ready restart
position and the live pod — never stored, so a controller restart or a duplicate watch event
re-derives the same value. Under `create`/`start` it is `error` iff a bring-up failure is recorded,
the pod phase is `Failed`, the pod is `Pending` and blocked on a reason that does not self-resolve
(unschedulable, or a terminal container-waiting reason), or the pod is `Running` with one container
restarting repeatedly and no Ready in between (a crash loop — the sidecars count, and the entry on
`issues` that explains it is re-derived per read and gone once the pod is Ready); `running` iff the
pod is Ready; else the pending status. The crash loop reaches a pod that has never been Ready,
whose own restart counter is that count, and equally one that WAS Ready and is now looping down,
whose count is the delta against the position the controller records each time it observes the pod
Ready — so an env that serves between crashes is never a loop, and a recovery clears the diagnosis
by moving that position. Sticky-running is not modelled: a pod not yet Ready again after an
involuntary restart reads `provisioning`/`starting` until it is.

A bring-up interrupted **before the pod is created** is not left stuck in `provisioning`/`starting`:
a periodic recovery backstop — plus a startup pass — records an error, so the env derives `error`
and is retained for the operator to Retry rather than orphaned. It fires for an env whose op is
`create`/`start` with no recorded error, no live pod, no bring-up in flight, and its op set more
than the grace window ago.

A pod wedged in a **transitional** state that a graceful Stop cannot clear (a stuck `stopping`, or a
never-ready `starting`/`provisioning`) is cleared by the operator-triggered **Kill**
(`POST …/kill`, D111): a zero-grace pod deletion that sets `op=stop`, so the env converges to
`stopped`. Unlike the recovery backstop, it is never automatic.

An environment counts against the admission gate when its status is `provisioning`, `starting` or
`running` **or** it holds a pod object — **either** term, not both — unless it is capacity-exempt
(`capabilities.capacityExempt`), which never counts. The pod term takes **any** pod, whatever its
phase: Running, Pending, Terminating, and a Failed corpse alike. A pod is what holds memory on the
node and its lifecycle is independent of the status, so an `error`/`stopping`/`deleting` env whose
pod is still scheduled keeps its slot until that pod is gone
(D140, the gate's fail-closed posture). The status term is what keeps a `provisioning` env that has
no pod yet counted against the node it is heading for, so concurrent creates still serialise. A
non-exempt env counts zero only when it is **both** pod-less and in a non-counting status — a
`stopped` env, or an `error` one whose pod is gone (D066).

---

## Environments

### The `wait` query — holding a call until the environment is there
Five routes take two optional query arguments — the four that schedule a bring-up (`POST
/environments`, `…/start`, `…/restart`, `…/reset`) and the single-env `GET`. They let a caller stop
watching pod readiness from outside the API; **absent `wait`, every one of them behaves exactly as
its own section describes**, answering the moment the op is recorded.

- `wait=none|ready|settled`, default `none`. **`ready`** is status `running` — the worker-proxied
  families are open and a session can start. **`settled`** is that *plus* `setup` present with
  `setupRunning` false: the worker has reported its advisory setup sequence and that sequence has
  finished, succeeded or failed. Both of those fields ride one presence gate, so a just-Ready env the
  controller holds no worker status for reads `setupRunning: false` with no `setup` at all — that is
  a sequence not yet heard from, and `settled` does not answer from it.
- `waitMs=N`, default `900000` (15 min), **capped at `3600000` (60 min)**. An ask above the cap is
  **clamped, never refused** — a wrong number costs a caller a snapshot, not a `422`.

What comes back is the `Environment` **after** the wait, under each route's own status-code rule
(only `/start`'s `200`/`202` discriminates, and it reads that post-wait snapshot). The wait ends on
the first of:

- the predicate holds — `200`/`202` with the env there;
- the env reads `error`, `stopped` or `deleting` — **at once**. None of them is coming without a new
  op (a `deleting` env is forgotten when its teardown ends, so no later state would ever answer), and
  parking the caller's whole budget to answer "not ready" is what the wait exists to remove;
- the budget expires — the current snapshot **with the predicate unmet**, under the same status
  code. An expiry is an answer, never an error and never a gateway timeout: the caller's move is
  another call, not a failure path.

On the four op routes the predicate is satisfied **only by state from the bring-up that call
scheduled**. This is not a nuance a caller can ignore on `restart`: that route answers `start`'s
pre-bring-up snapshot, which still reads `running` with `setupRunning` false while the old pod is
merely terminating — so an unanchored wait would return before the new pod existed and hand the
caller the `409 conflict` it waited to avoid. `GET` scheduled no bring-up and reads the predicate
directly.

**Whether the wait was answered.** A held call on the four op routes — `wait=ready|settled` — also
carries the response header **`KubeCoder-Wait`**, because the snapshot alone cannot say: a `restart`
whose budget runs out can read `running` (its pre-bring-up snapshot) or `stopped` (its stop → start
moment). The value is true of the snapshot the reply carries, however the hold ended:

- `answered` — under the anchor, that snapshot satisfies the wait: the predicate holds, or the env
  reads `error`, `stopped` or `deleting`;
- `not-answered` — the budget ran out first, or the env stopped projecting under the wait.

A call without a wait writes no such header, and neither does `GET`, whose wait is unanchored.

A held call is a **buffered** request — nothing on the wire until it answers — so every hop between
a client and the controller must outlast it; the deployment's own ladder is
[controller-ingress.md](../platform/controller-ingress.md).

### `POST /environments` — create an environment
An environment is created **from a GitHub reference**; its configuration (profile, branch,
services, ports, secrets, memory) comes from the repo's `.kubecoder/config.yaml` manifest, which the
controller reads from the on-disk checkout and which is never sent over this surface (D027, D038).
Validated synchronously, executed asynchronously.

Request:
```jsonc
{
  "repo": "acme/Widgets",               // "owner/Name" — required
  "managed": false,                     // optional, default false — true records the calling client as the env's manager
  "name": null                          // optional — the env's display name; absent, null or blank: none
}
```

- **`managed: true`** records, as the environment's
  [`managedBy`](#resource-environment), the named client this call authenticated as. The body
  names no client and has no field that could: an unknown field is refused `422 validation-error`,
  with no env created. `false` or omitted records none. The route is operator-only, so the caller
  is always a named client.
- **`name`** is the environment's display name from its first write, held to the
  [rename](#post-environmentsenvidrename--set-or-clear-the-display-name-d112)'s rules: stored
  **trimmed**, a blank one is no name, and the refusals are the rename's (validation steps 2 and 4
  below). The `202` already carries it, and the pod receives it at the first bring-up.

Query (optional): `wait`, `waitMs` — [the wait](#the-wait-query--holding-a-call-until-the-environment-is-there); the `Location`
header is written before it, so a client that gives up on the call still holds the env-id.

Synchronous validation, in order; each refuses with **no env created**:
1. **`422 validation-error`** iff `repo` is not `owner/Name` — empty owner, empty name, or a second
   `/`. This is the *request* check, not a manifest check.
2. **`422 validation-error`** iff the trimmed `name` is longer than **64 characters** or is not
   `str.isprintable()` (a newline, tab or other control character).
3. **`403 namespace-not-whitelisted`** iff the repo's owner is not a whitelisted namespace.
4. **`409 name-conflict`** iff the trimmed `name` casefold-matches another env's display label (its
   `name` if set, else its `envId`).
5. **`409 admission-blocked`** (D023), on either of two triggers. The target node's counted
   environments have reached its `maxEnvironments` — a per-node **count** cap, not a memory sum (env
   pods are composed with a 0 memory request, so the count is the only capacity governor — D124). It
   is the node's own entry in the controller config's `nodes` map, and
   `controllerConfig.defaultMaxEnvironments` for a node without one. The refusal's extensions are
   `node`, `runningEnvironments`, `maxEnvironments`, `overflowEnvironments`, `overflowSlots` and
   `exemptEnvironments`. `maxEnvironments` is the node's cap alone even when a scheduled timer run's
   start is refused past its overflow allowance ([How a timer runs](#how-a-timer-runs));
   `overflowEnvironments` is how many of the counted environments sit on a timer overflow slot —
   their pod carries the overflow lease; `overflowSlots` is the deployment's `timers.overflowSlots`;
   and `exemptEnvironments` is how many capacity-exempt environments (`capabilities.capacityExempt`)
   are on the node by the same status-or-pod rule, none of them in `runningEnvironments`. Or the target node
   has **no** cap at all, neither an entry of its own nor a `defaultMaxEnvironments`: the gate fails
   closed (D140) rather than admitting past a cap that is not configured, and that refusal carries
   the `node` extension alone; its `detail` names both keys.

   The target node is the one whose labels satisfy `controllerConfig.placement`. Under a placement
   with no labels it is the node the controller runs on, which needs no label, and the pod is bound
   to that node; a controller that was not told its node refuses with `500 internal`.

There is **no** synchronous *config* check, and none to make: the controller builds the env off a
**full working clone** taken during async bring-up (D045). A **missing** `.kubecoder/config.yaml` is
written with a default rather than rejected (D060); a **refused** one — unparseable, failing
validation, rejected by an admission guard or by composition — does not stop the environment either,
and neither does a secret catalog the controller cannot read. Bring-up composes the **constant
recovery floor** instead (D205): the pod runs with the checkout mounted and nothing else, `mode` is
`recovery`, and the env carries one `error`-severity entry on `issues` whose `detail` is the refusal
itself — so the dev can fix the file from inside the environment and apply it with a restart.
Nothing refused is realized (the floor declares no overlays, repos, services, tools or ports) and
the file on disk is left exactly as written. Such an env projects the same flattened shape a
manifest-less one does — no `services`, no `ports`, `ref: null` — because that is what its pod was
built from, and `capabilities.github` is `none` for the same reason: the floor is composed with no
grant at all, whatever the deployment default or the file says.

Every **catalog-backed name** the manifest uses must resolve, and one that does not **refuses the
transition** instead of being composed around. Eight names are checked: `profile`, each `services`
entry, each `tools[].use`, each `secrets` **value**, each `secretFiles` key, the catalog keys a selected service's *own*
catalog entry declares (the operator's file names none of those last, but a sidecar started without
one is healthy-looking and broken on every request, so it refuses alike), the catalog key the
`github` level itself needs — required of the env that **asks** for the level, never of the
deployment (D176) — and every `capabilities` grant name, checked against the grant names the
deployment's `controllerConfig.kubeconfigs` entries declare and refused with that declared set
listed. A single refusal names **every** miss, so a config with three dangling names is fixed in one
edit rather than one restart per name. Nothing is substituted, nothing is dropped, and no `warning`
is filed for an unresolved name: an environment in `normal` mode is composed from exactly its
config.

Where the refusal lands depends on the path, and both destinations already exist. A **running** env's
`POST …/restart` gets `422 validation-error` before it stops, pod untouched (below). Every **cold**
path — create, `start`, reset's re-bring-up, the boot upgrade roll, and restart's own start half —
brings the env up on the **recovery floor** with the refusal as its one `error` entry, exactly as
the paragraph above. A catalog **key the manifest names** is one of these names, not an upstream
failure: a catalog that does not hold it refuses as `422`/recovery like the rest, never as
`503 secret-catalog-unavailable` — that code answers for the keys the *deployment* declares for
itself (below).

`Environment` re-derives `profile`, the `memoryLimit` that follows it and `services` from the
manifest **as read at that moment** (D045), not from what the pod was composed with, so what it
reads can disagree with what the pod runs — the file edited since bring-up, the catalog entry
withdrawn under it, or both. The projection resolves that disagreement in the pod's favour and never
claims what the environment is not running: a `profile` the catalog does not hold reads as the
deployment default, a `services` entry it does not hold is absent, and `Environment.services` lists
a service only when the environment's **pod** declares the container composition builds for it. An
environment with **no pod** — stopped, or not yet created — is not filtered that way. A `recovery`
env is not this case at all: it projects no `services` and no `ports` whatever its file says,
because the floor declares none.

*Live migration:* this rule re-classifies the **running** fleet immediately. The deploy that ships
it boot-rolls every environment with a live pod through `stop` → `start`, and `start` is a cold
path — so a running environment whose on-disk `.kubecoder/config.yaml` names a dangling profile,
service, toolchain or secret key comes back on the recovery floor **at that deploy**. A stopped one
is not rolled and re-classifies at its next `start`. Those environments stay up, carry the refusal on
`issues`, and are fixed from inside the IDE and applied with a restart. No audit precedes the deploy
and there is nothing to version.

**Manifest keys are not this surface**; where one is named above, it is the input to a field this
doc derives. Their two authorities are the code repo's
`packages/kubecoder-contracts/src/kubecoder_contracts/manifest.py` (the models, defaults and
validators — the arbiter) and `manual/docs/reference/config-yaml.md` (the authoring reference for
every key).

On success: **`202 Accepted`**, body = `Environment` (`status: "provisioning"`),
`Location: /environments/{envId}`. The repo is appended to the recents MRU
(D028). Terminal outcome via `environment.ready` / `environment.error`. Multiple envs per repo are
allowed (the hex suffix distinguishes them).

### `GET /environments` — list
Query (optional): `status=<EnvStatus>`, `repo=<owner/name>`, `managedBy=<client>`. The filters
combine. `200` → `EnvironmentListResponse` —
`{ "items": [ Environment, … ], "unprojectable": [ "<envId>", … ] }`. The one list route that does
**not** answer the shared `ListResponse[T]` envelope: the fleet is the one list that must also
name what it could not project. Also how the bot reconciles after downtime
(D024).
- `unprojectable` holds the env-ids whose record is still on the share and whose projection
  faulted — the `metadata.json` could not be read or decoded. Those are **present** environments
  the controller could not describe on this call, **not** departed ones, and the condition is
  retryable: a later list may carry the same env under `items`. An env with **no** record on the
  share is in neither key — that one is genuinely gone.
- A client deriving departures by diffing what it holds against `items` — the bot's reconnect
  seed and the desktop panel's — **subtracts this set**. `gone` frames never replay, so a departure taken from a one-shot
  read fault is a deletion nothing afterwards corrects. An `unprojectable` env the client does not
  already hold is skipped rather than adopted: there is no projection to adopt.
- `managedBy` keeps the environments that client manages, matched exactly after the controller's
  spelling of a client name (surrounding whitespace stripped, lowercased). There is no filter for
  unmanaged environments, and an unfiltered list carries managed ones like any other.
- No filter narrows the set — an env that did not project carries no field a filter could
  read — so a filtered list can name an env that filter would have excluded had it projected.

### `GET /environments/{envId}` — get one
`200` → `Environment`. Query (optional): `wait`, `waitMs` — [the wait](#the-wait-query--holding-a-call-until-the-environment-is-there), read
directly here, since this call schedules nothing. Also reachable in-pod by the env's own self-action principal (`read` is on
the self-action whitelist — see Authentication): a token for a **different** env →
`403 forbidden`, an absent/garbage bearer → `401`.
- `404 not-found` iff the share holds **no record** under that env-id. That is its whole meaning
  here — "no such env" — and a caller may treat it as terminal.
- `503 environment-unreadable` iff the record **is** on the share and the controller could not read
  it: the same fault that puts an env-id in the list's `unprojectable`. The env is still there, so
  this is a retryable server fault rather than a departure — the read error is in the controller's
  log, and the caller's move is to retry.

### `GET /environments/{envId}/state` — the pushed environment state (SSE)
One connection that carries the env's **whole `Environment`**: a snapshot frame the moment the
stream opens, and the whole state again on every change the controller detects. `text/event-stream`;
each frame is one `data:` line holding the same JSON `GET /environments/{envId}` returns, and a
`: keepalive` comment line every 20s keeps an idle stream inside the ingress's read timeout. This is
the in-pod client's **only** state path — it replaces polling and re-reading, and the snapshot on
connect is the whole recovery path, since there is **no event store and no replay**
(D024): a reconnect re-reads the truth.
- Reachable in-pod by the env's own self-action principal (`read` — see Authentication): a token for
  a **different** env → `403 forbidden`, an absent/garbage bearer → `401`. Several clients in one
  pod may hold their own streams at once.
- Frames are **coalescing, not a log**: a client that stops draining is caught up to the latest state
  rather than backed up, which loses nothing because every frame is complete. Nothing is replayed
  and no frame is identified — there is no resume cursor and no `Last-Event-ID`.
- `404 not-found` before any byte is written, as problem+json, iff the share holds **no record**
  under that env-id; only a stream that will carry a snapshot answers `200`.
- `503 environment-unreadable`, likewise before any byte is written, iff the record **is** on the
  share and the controller could not read it — the same discrimination `GET /environments/{envId}`
  makes, and the same retryable fault rather than a departure.

### `GET /environments/{envId}/image-drift` — images older than their tag
`200` → `{stale: [{kind, name, image}], unchecked: [{kind, name, image}]}`. The env's live pod is
compared, image by image, with the registry as it stands at the call: each image the pod was
composed with at a digest (D274) is looked up by the tag its catalog entry wrote, and lands in
`stale` when that tag now resolves to another digest. The images compared are the dev container's,
which the two inits home-seed and policy-render run too, each service's, each toolchain's, the image
builder's, and the deployment's local-home image, which no container runs: the pod mounts it as an
image volume at `.local`.

Both lists hold the same row, which names what carries the image in the pod's spec. `kind` is
`container` or `image-volume`, and `name` is that container's or that volume's name there
(`home-local` for the local-home volume). `image` is the catalog reference, repository and tag,
never a digest. Each list is ordered by `kind`, then `name`.

An image whose tag got no answer is in `unchecked` — no answer is no verdict — and the lookups
share the bring-up's 5 s budget, so an unreachable registry costs a call about that much and leaves
every image unchecked. An image composed as written, or from a registry the controller does not
resolve on, is in neither list. Nothing is cached and nothing is restarted: the remedy is the
caller's `restart`. An env with no pod answers both lists empty.
- Reachable in-pod by the env's own self-action principal (`read` — see Authentication): a token for
  a **different** env → `403 forbidden`, an absent/garbage bearer → `401`.
- `404 not-found` / `503 environment-unreadable` exactly as `GET /environments/{envId}`.

### `POST /environments/{envId}/stop`
Tears the pod down, keeping the env folder, Service, LB IP, Secret and ConfigMap; a non-exempt
env's slot at the admission gate frees when its pod is **gone**, not when the op is recorded — a
`stopping` one whose pod is still terminating still counts. `~/.claude` lives in the shared ZFS
home, so there is nothing to archive (D061). No request body. Also reachable in-pod by the env's own
self-action principal (`stop` is on the self-action whitelist — see Authentication), so a dev can
shut their environment down without leaving it; the answer is written before the teardown reaps the
caller.
- **Drops the `error`-severity `issues`** (warnings survive), so an env the operator deliberately
  stopped carries neither the failure that preceded it nor its `statusReason` rider — the response
  itself already reads clean.
- `202` → `Environment` (`stopping`), or `200` unchanged once the env is already `stopped`
  (idempotent). Event `environment.stopped` when done.
- `409 conflict` iff the recorded op is `delete` (status `deleting`). `404 not-found` → unknown env.

### `POST /environments/{envId}/kill`
The recovery **escape hatch** for a pod wedged in a transitional state that a graceful Stop cannot
clear — a stuck `stopping`, or a never-ready `starting`/`provisioning`. Identical to Stop — same
`op=stop` (so the env converges to `stopped` and is **not** re-created), same kept objects
(D111), same drop of the `error`-severity `issues`, same responses and same `409`/`404` — **except**
that the pod is deleted **immediately, at zero grace**, from any state.

### `POST /environments/{envId}/start`
Recreates the pod against the existing folder, reusing the env's tokens; capabilities re-apply
(Claude `--resume` — D041). No request body. Query (optional): `wait`, `waitMs` — [the
wait](#the-wait-query--holding-a-call-until-the-environment-is-there); an already-`running` env is
the idempotent early return, so its wait reads the predicate directly.
- `202` → `Environment` (`starting`), or `200` unchanged when already `running` (idempotent) — with
  a `wait` that held, the same rule over the post-wait snapshot, so a satisfied `wait=ready` answers
  `200`.
  Event `environment.started` when ready again.
- `409 admission-blocked` at the per-node count cap, or on a target node with no cap at all — a
  capacity-exempt env (`capabilities.capacityExempt`) on the second trigger alone, never on the
  count; `409 conflict` iff `deleting`. `404 not-found`.

### `POST /environments/{envId}/restart` — apply the on-disk manifest by recreating the pod
The one verb that applies a `.kubecoder/config.yaml` edit: it **validates before it stops**, then
runs the existing `stop` → `start` composite (delete the pod → recompose against the freshly-read
manifest → recreate). No request body — there is no mode to choose, and no repo pass: bring-up
clones every missing repo itself. Query (optional): `wait`, `waitMs` —
[the wait](#the-wait-query--holding-a-call-until-the-environment-is-there), and this is the route it matters most on: an
unanchored one would answer from the pre-bring-up snapshot below. Also reachable in-pod by the env's
own self-action principal (`restart` is on the self-action whitelist — see Authentication), which is how a dev applies a
config fix from inside their own environment; the answer is written before the teardown reaps the
caller. That holds only without a `wait`: a held answer waits for the pod that replaces the caller's,
so an in-pod caller that passes one gets a dropped connection, not the answer.

The step order **is** the contract: steps 1-3 refuse **before any mutation**, leaving the pod, its
repos, its Services and its `issues` exactly as they were. Only step 4 can refuse after the pod is
gone:
1. the env's status is `running`, else `409 conflict`;
2. `.kubecoder/config.yaml` is re-read **fresh off disk** and a candidate composed from it —
   `422 validation-error` or `503 secret-catalog-unavailable`;
3. the per-node admission gate `start` applies, minus the restarting env's own slot
   (`409 admission-blocked`, on either D023 trigger — a capacity-exempt env on the no-cap
   trigger alone, never on the count), run **ahead of** the stop rather than inside the start, so a
   refusal here leaves the env up;
4. `stop` → `start`.

- `202` → `Environment` — **always**; a restart always schedules a bring-up, so it has no
  idempotent `200`. Without a `wait` the body is `start`'s **pre-bring-up snapshot**, whose `status`
  still reads `running`: the old pod is only *being* deleted, and a terminating pod is a present one.
  The transition is reported by the usual lifecycle events (②), not by this body — or, with a
  `wait`, by the post-wait snapshot, which that anchor keeps from being this one.
- `422 validation-error` → the on-disk manifest cannot be composed: **present but invalid** (a
  mid-flight edit, a catalog-backed name the catalog does not hold, or a fault only composition
  sees — a tool name shadowing a reserved container, a Service port-name collision), or **absent**,
  deleted from the checkout under the running env. The invalid arm carries the composition message
  as its `detail` — that full message reaching the dev beside a still-running pod is what refusing
  before the stop is *for*; the absent arm carries authored prose naming `.kubecoder/config.yaml`,
  never the controller's on-disk path. Absent **refuses** rather than falling back to
  D060's default: that default onboards a repo that never had a manifest, and composing a *running*
  env from it would strip the repos, services and tools it is running with.
- `503 secret-catalog-unavailable` → the **secret catalog** the controller admits manifest secret
  names against is unusable: the catalog Secret could not be read at all (absent,
  or the API read failed), or it read fine but omits a key **the deployment declares for itself** —
  exactly the catalog keys its `controllerConfig.kubeconfigs` entries name
  (D085) and the values of its deployment-wide `controllerConfig.secrets` map, the latter required
  even of an env whose manifest declares that variable itself. A deployment that declares neither
  requires no key, and this arm cannot fire for it at all. `github-rw` is not one of them: it is
  required of the env whose manifest **asks** for `github: rw`, and refused per name as `422` like
  every other manifest-named key. An **upstream dependency** failure, not unprocessable input —
  neither the request nor the operator's `.kubecoder/config.yaml` is at fault. Fleet-wide when it
  happens. A key the *manifest* names and the catalog does not hold is **not** this: the operator's
  file is at fault there, and it refuses as `422` with the other dangling names.
- `409 conflict` → the env's status is not `running`. `404 not-found` → unknown env.
  `403 forbidden` → a recognized self-action principal for a **different** env (cross-env);
  `401 unauthenticated` → absent / unparseable / unknown / non-matching bearer.
- **The residual race is recorded, never swallowed.** If `start`'s own re-check refuses after the
  pod is gone, the caller gets that refusal — `409 admission-blocked`, or `409 conflict` / `404` if
  a delete landed in between — and here it means the env is **down**, not untouched: it is left
  carrying an `error`-severity `issues` entry naming the cause and reads `error`, never a silent
  `stopped` indistinguishable from an operator Stop.

*Live migration:* this route **replaces `POST …/sync`**, which is gone with no alias. Every client
moves in the same change, but two of them lag the controller roll, and both windows close on their
own: `kc` and the VS Code extension ship **inside the env pod image**, so an environment already
running when the controller rolls keeps calling `/sync` until its pod is recreated (an unrouted
`404`, not a problem document); the bot and the MCP adapter are their own Deployments and roll
independently of the controller's.

### `POST /environments/{envId}/manifest-check` — would restart refuse this manifest?
Runs step 2 of [restart](#post-environmentsenvidrestart--apply-the-on-disk-manifest-by-recreating-the-pod)
on a manifest the caller sends, and nothing else: no status check, no admission gate, no stop and
no start. The text takes the place of the file restart re-reads off the env's disk and goes through
the same composition, so a manifest this route passes is one restart's step 2 passes and a refusal
here is the problem document restart would answer. Nothing is read off the env's checkout, nothing
is written and no registry is asked. The env need not be `running`.

Body: `{repo, manifest}`, both required.
- `repo` — `owner/Name`: the repository the manifest is checked as the primary repo of. It need not
  be the env's own, nor a repository any env was created from. It decides what the manifest's own
  repo would be at composition: the default `cwd`, and the checkout directory no `repos[].path` may
  claim.
- `manifest` — the `.kubecoder/config.yaml` text, as the file holds it.

The `{envId}` is the env the candidate is composed as; an env principal names its own. Reachable
in-pod by the env's own self-action principal (`check` is on the self-action whitelist — see
Authentication), which is how `kc env check` reaches it.

- `204` → the manifest composes. No body.
- `422 validation-error` → the manifest cannot be composed, with restart's title and the
  composition message as `detail`; or the request is malformed: a missing or unknown field, a
  `manifest` that is not a string, a `repo` not in `owner/Name` form. Restart's absent-file arm
  cannot fire: the text is in the request.
- `503 secret-catalog-unavailable` → as on restart.
- `404 not-found` → unknown env. `403 forbidden` → a recognized self-action principal for a
  **different** env; `401 unauthenticated` → absent / unparseable / unknown / non-matching bearer.

### `DELETE /environments/{envId}`
Removes everything: pod, env-tier Service (LB IP + DNS name), per-env
Secret/ConfigMap, and the env's storage folder (`rm -rf`). The shared ZFS home
(`/home/<user>`) is **untouched** — it is shared across all envs (D061).
- `202` → `Environment` (`deleting`). Event `environment.deleted` when gone.
- Already-gone → `404` (the bot treats 404-on-delete as success).

### `POST /environments/{envId}/reset`
Re-provisions the env under the **same env-id**: clears its storage folder down to `metadata.json` —
the checkout, the worker-private state, the per-env persistent home overlays and the service-data
subfolders all go — then re-runs the bring-up `/start` uses (same `start` op, no new status, ending
in a **running** pod through the existing `environment.starting`/`.started` events), re-cloning the
checkout from the on-disk manifest and re-provisioning, **empty**, only what that freshly-read
manifest declares. The env-id, Service, LB IP, DNS name, `metadata.json` and the shared ZFS home
(`/home/<user>`, a different tree) survive
(D061/D090), as does the project's shared-clone pool — a **sibling** of the env folder, never in
reach. The env's code-tunnel reservation is unregistered *before* the wipe removes the on-disk
identity that names it, so a reset never leaks the old slot: where the deployment enabled the tunnel
the re-provision takes a fresh registration, and where it did not it takes none. No request body.
Query (optional): `wait`, `waitMs` — [the
wait](#the-wait-query--holding-a-call-until-the-environment-is-there).
- `409 conflict` iff the env is not `stopped` — **every** other status, `error` included (an errored
  env is not resettable; recover it with `/start`).
- `409 admission-blocked` on either trigger (reset adds a running slot, so it applies the same gate
  `/start` does — a capacity-exempt env, which holds no slot, on the no-cap trigger alone).
- `202` → `Environment` (`starting`) — the pre-bring-up snapshot; the async bring-up runs against the
  cleared folder. `404 not-found`.

### `POST /environments/{envId}/rename` — set or clear the display name (D112)
Metadata only — never touches `envId`. Permitted in **any** state except `deleting`. Also reachable
in-pod by the env's own self-action principal (`rename` is on the self-action whitelist — see
Authentication). Request body:
```jsonc
{ "name": "my dev box" }   // the new name; "" or whitespace-only = clear
```
- The stored name is the input **trimmed**; a result that is empty/whitespace-only is a **clear**
  (the env reverts to `envId`), never stored as a name.
- **Uniqueness:** a set name must not casefold-match any **other** env's display label (its `name`
  if set, else its `envId`), so no two envs ever render the same label. A self-rename to the env's
  own current name is a no-op; a clear is always allowed.
- The persist is the source of truth. When the env is **running** the controller additionally pushes
  the name to that env's worker (surface ③ `POST /env-name`) so the live shell prompt updates without
  a restart; that push is best-effort — any failure is logged and swallowed, and the rename still
  succeeds.
- `200` → the updated `Environment` (its `name` is the trimmed value, or `null` when cleared).
- `422 validation-error` iff the trimmed name exceeds **64 characters** or is not
  `str.isprintable()` (a newline, tab or other control character; interior spaces are fine).
- `409 conflict` while `deleting`. `409 name-conflict` → the trimmed name collides with another
  env's display label; a **distinct problem type** from the generic `conflict` so the bot can show a
  specific "name already in use" message.
- `404 not-found` → unknown env.

### `POST /environments/{envId}/repos/cleanup` — remove the env's dead-weight repo copies
Re-detects the env's dead-weight repo copies (the same detection behind the dead-weight `issues`
entry and `cleanupPending`) and deletes **every** copy it currently reports. Operator-driven only.
**No request body** — there is nothing to select, and a body sent by an older client is ignored
rather than rejected. Event `environment.updated` whenever a copy was actually removed — on the
`409` arm too, which does not roll back — and none when the pass detected nothing to remove.
- `200` → the updated `Environment` (the cleaned copies no longer reported, so `cleanupPending` is
  back to `false`), plus one member, **`removedCopies`**: every copy this call removed, each
  `{kind, repo, location}` — `kind` is `shadowed` or `orphaned`, `repo` the display identity the
  dead-weight entry names, and `location` the path under the env's `work/` (shadowed) or the clone's
  name under the project's `repos/` (orphaned). Nothing detected is also a `200`, with the env
  unchanged and `removedCopies: []` — the action is idempotent, and "nothing to remove" is a
  success, not a refusal. A `200` never leaves a copy in place.
- `409 conflict` iff at least one reported copy was left in place: its on-disk location escapes the
  env's own tree (a symlink out of `work/`/`repos/`), or is one the controller refuses to address at
  all (empty, absolute, or `..`-traversing). The refusal is **per copy, not a rollback**: any copy
  that was not refused is already removed, and the problem's `detail` carries **both** counts, so a
  call in which every reported copy was refused says that nothing was removed rather than implying a
  partial success. Two extension members name the copies, each in the `200`'s element shape:
  `removedCopies` (possibly `[]`) and `leftInPlaceCopies`.
- `404 not-found` → unknown env.

A clone another env still marks shared, a live work tree, and (while a project's shared-repo union
is incomplete) any of that project's would-be-orphaned clones are **never reported** as dead weight,
so this action never reaches them.

---

## Files (per environment) — the env's `/work`, straight off the share

An environment's files are addressed by env id and the **absolute path a process in its dev
container would use**; only paths under `/work` exist for this family. The controller answers from
the env-storage share it mounts — never through the pod or its worker — so a running, stopped or
errored env answers alike, and so does one with no pod at all. Operator-only: every named client is
admitted, and the self-action token is refused (`403 forbidden`, on its own env too). There is no
content search: the path glob below is the only search.

**The view.** A path names what the dev container sees at it.

- `/work` is the env's own `work/` folder. A shared repo
  (D122) overmounted at `/work/<path>` replaces everything beneath that path with the project's
  shared clone; where shared paths nest, the deepest mount wins, and per-env content a mount shadows
  is invisible. A directory that exists only to be mounted over is there, holding its mount point.
- The shared-repo set is read from the env's on-disk `.kubecoder/config.yaml` the way the
  `Environment` projection reads it: none in `recovery` mode, none when the file is absent. A file
  that is present but invalid — unparseable, or declaring a shared repo the pod could never mount —
  leaves the layout unknown, and every call on the env is a `409 conflict` naming the manifest. An
  edit to a running env's shared repos is followed as edited, before the env restarts onto it.
- Symbolic links resolve in pod-path space: an absolute target is a pod path, a relative one
  resolves against the link's own directory, and a link may cross into or out of a shared mount. A
  path or a link resolution that leaves `/work` — `..`, a link elsewhere, a relative path — is
  `403 path-outside-work`; the shared home, the env's `state/`, `sidecars/` and `metadata.json`, and
  other environments are unreachable however the path is spelled. More than 40 links in one
  resolution is a `409 conflict`.
- The check holds when the file is used: every component is opened without following links, so a
  directory or file the pod swaps for a link during the call fails it with a `409 conflict` (retry
  it) rather than carrying it outside.

**Writes and deletes stay out of the controller's own work on the tree.** While a bring-up — a
create, start, reset or restart — is pending or under way, or once a delete has been accepted (the
env reads `deleting` until it is gone), a write or a delete is a `409 conflict` saying so: retry
once the env has settled. A bring-up or teardown scheduled while a write or delete is under way
does not touch the tree until that call has finished. Reads are unaffected.

Every route below also answers `404 not-found` for an unknown env or for nothing at the path,
`503 environment-unreadable` exactly as `GET /environments/{envId}`, `403 path-outside-work` and
those `409 conflict`s.

### `GET /environments/{envId}/file?path=<path>` — read a file
`200` → the file's raw bytes as `application/octet-stream`, with the header
**`KubeCoder-Content-Sha256`**: the lowercase hex SHA-256 of exactly those bytes. A link is followed.
- `409 not-a-file` — the path is a directory, or not a regular file (a FIFO, a socket).
- `413 file-too-large` — the file is over 16 MiB (16,777,216 bytes), when opened or while being read;
  the extension member `maxBytes` carries the cap.
- `422 validation-error` — `path` missing.

### `PUT /environments/{envId}/file?path=<path>&expectedSha256=<hash>` — write a file
The body is the file's whole new content as raw bytes, whatever its content type. Overwrites the
file, or creates it with any missing parent directories. `204`, with the header
**`KubeCoder-Content-Sha256`**: the lowercase hex SHA-256 of the bytes written. The replace is a
same-directory rename, so a reader — the pod, another call — sees the old bytes or the new, never a
partial file. A link is written through to its resolved target and stays in place. An overwrite
keeps the file's mode; a created file is `0644` and every directory the write creates `0755`. The
file and those directories are owned by the env's home uid, as the pod runs.

`expectedSha256` is optional: the hash a read returned. With it, the file must exist and hold
exactly those bytes, or nothing is written. That holds against the controller's other calls, which
write or delete one file one at a time; against the pod, which writes the same files, it is
best-effort. A refusal leaves no temporary file, and every refusal but a `409 conflict` from the pod
changing the tree during the call lands before any directory is created.
- `409 not-a-file` — the path is a directory, or not a regular file.
- `409 not-a-directory` — a component the path needs as a directory is something else.
- `409 conflict` — the file does not match `expectedSha256`, or there is no file to match. Also
  a write that would create the checkout folder of a repo the env declares — its own repo, a
  per-env or a shared repo — before it is cloned: the env's next bring-up clones into that folder,
  and the clone fails on one that is not empty.
- `413 file-too-large` — the body is over 16 MiB (16,777,216 bytes); `maxBytes` carries the cap.
- `422 validation-error` — `path` missing, or `expectedSha256` not 64 lowercase hex digits.

### `DELETE /environments/{envId}/file?path=<path>` — delete a file
`204`. Removes one file; a link is removed itself, never its target.
- `409 not-a-file` — the path is a directory, a shared mount point and `/work` itself included:
  nothing is ever removed recursively.
- `422 validation-error` — `path` missing.

### `GET /environments/{envId}/files?path=<path>&offset=0&limit=100` — list a directory
gitblit's `list_files` shape; `path` defaults to `/work`. `200` →
`{files: [{path, isDirectory}], totalCount, limitHit}`: directories first, then everything else,
each group in case-insensitive name order. Every `path` is the entry's absolute pod path under the
directory's resolved path, a directory's ending in `/`, so it can be passed straight to the other
routes. A link lists as a directory when it resolves to one and as a file otherwise — dangling,
looping or leaving `/work` included. A shared mount point lists as a directory. `totalCount` counts
every entry, `limitHit` is whether entries remain past this page. `offset` ≥ 0 and `limit` 1–1000
(default 100); out of range is a `422 validation-error`.
- `409 not-a-directory` — the path is not a directory.

### `GET /environments/{envId}/files/find?pattern=<glob>&offset=0&limit=50` — find files by path
gitblit's `find_files` shape. The glob is matched against the absolute pod paths of the files — not
the directories — under `/work`: `*` is any characters but `/`, `**` any characters including `/`
(`**/` zero or more whole directories, so `**/README.md` finds every one), `?` one character but `/`,
and `{a,b}` either alternative, with globs and `/` allowed inside and no nesting. `200` →
`{pattern, files: [path], totalCount, limitHit, skipped, truncated}`, `files` in path order. The walk
sees the pod view, shared mounts included, enters only the directories a match can lie under, and
never follows a link to a directory: `skipped` counts those and any directory it could not read. It
examines at most 100,000 directory entries; `truncated: true` says it stopped there, `totalCount`
then counts only what it reached, and the directories it left unentered count in `skipped`.
`offset` ≥ 0 and `limit` 1–200 (default 50).
- `422 validation-error` — any other glob syntax (a `[...]` class, a `\` escape, a nested or
  unbalanced brace), its `detail` naming the construct and its index — never zero results.
- `403 path-outside-work` — a pattern that can match no path under `/work` (`/etc/*`, `*.md`).

---

## `GET /stream` — the fleet state stream (SSE)

One connection carrying the controller's projection of **every** environment: the whole
`Environment` as a frame whenever that env's projection changes, a frame saying so when an env is
gone, and — each on its own policy — the agent notifications no fetch of that state could hand a
client back, the client-enrollment requests waiting for an operator's answer, each env's whole
Claude Code session set whenever it changes, every timer whenever it changes, and the Claude
subscription's usage reading after every poll. `text/event-stream`; a `: keepalive` comment line every
20s keeps an idle stream inside the ingress's read timeout. This is how a fleet-wide client — the bot, a dashboard — holds the fleet
without polling: it keeps the state it was last pushed and re-reads nothing.

Fleet-wide, so it is the **client principal's**: a named client's credential authorizes it, an
env-scoped self-action principal does not (`403 forbidden`, before any byte). The per-env
`GET /environments/{envId}/state` above is the in-pod shape of the same idea, carries the `read`
self-action, and is untouched by this route — an env-scoped principal has no business reading the
whole fleet, and a fleet client needs no per-env connection.

Each frame's kind is its SSE `event:` field; its `data:` is one line of compact JSON.

| `event:` | `data:` | Means |
|---|---|---|
| `state` | `Environment` — the same JSON `GET /environments/{envId}` returns | this env's projection, whole |
| `gone`  | `{ "envId": "…" }` | the env no longer exists |
| `notification` | `{ "envId": "…", "message": "…" }` | the agent in that env addressed a message to a human |
| `enrollment` | `PendingClientEnrollment` — `{ "requestId": "…", "name": "…", "verificationCode": "…", "replacesExisting": false }` | a machine holding no credential asked to be enrolled under `name`, and the request is parked for an operator's answer |
| `sessions` | `EnvironmentSessions` — `{ "envId": "…", "sessions": [ <session view>, … ] }` | this env's whole Claude Code session set, both kinds |
| `timer` | `Timer` — the same JSON `GET /timers/{timerId}` returns | this timer, whole |
| `timer-gone` | `TimerGone` — `{ "timerId": "…" }` | the timer no longer exists |
| `usage` | `UsageReading` — the same JSON `GET /usage` returns | the subscription's usage reading, whole |

`state` and `gone` are the **state channel**, under the policy below. `notification` is the
**notification channel**, under the opposite one — [The notification channel](#the-notification-channel).
`enrollment` is the **enrollment channel**, under a third — [The enrollment channel](#the-enrollment-channel).
`sessions` is the **session channel**, under a fourth — [The session channel](#the-session-channel).
`timer` and `timer-gone` are the **timer channel**, under a fifth — [The timer channel](#the-timer-channel).
`usage` is the **usage channel**, under a sixth — [The usage channel](#the-usage-channel).

- **Nothing on connect.** The **state channel** opens carrying no snapshot (the enrollment, session,
  timer and usage channels do not share this — each is seeded); the client's own `GET /environments`
  is its reconcile.
  **Subscribe first, then fetch** — a change landing between the two is not lost, because a `state`
  frame carries full state and is idempotent, so that frame and the fetch converge in either order.
  A `gone` frame does **not** have that symmetry: it carries no state to re-apply, so a fetch
  returning after it re-adds an env that no longer exists, and no second frame is coming. The order
  a client owes is therefore: apply the fetch first, then the frames that arrived while it was in
  flight.
- **Coalescing per env, latest-wins.** A client that stops draining holds one pending value per env,
  not a queue: it is caught up rather than backed up, which loses nothing because every frame is
  complete. A projection the controller re-derives unchanged rides no frame at all.
- **Unidentified and never replayed.** No `id:` field on a state-channel frame, no cursor, no
  resume. A client that missed frames recovers from the last state it holds plus its own fetch —
  there is no event store (D024).
- **A `gone` frame carries the env-id and nothing else** — no name, no repo, no last state, because a
  client holding last-known state already has them. It is what keeps a departed env from standing as
  a tombstone in that client forever, and it rides the wire **once** per departure.
- **The controller ships state, not display decisions.** No header words, no severity, no
  alert-worthiness: what a human is told is the client's call, derived from the state it watched the
  env arrive at.
- `200` always — nothing is looked up, so this route has no `404` arm. `401`/`403` per
  Authentication above.

### The notification channel

The one fact no later fetch recovers: an agent's message to a human, forwarded from the env's worker.
It rides the same subscription as the state frames and nothing else rides it — an **involuntary
restart does not**, because `pod.restartCount`, `pod.restartReason` and `pod.restartExitCode` are
`Environment` fields, so every `state` frame and every fetch already carries the restart and a client
holding the env derives it for itself. A `gone` frame needs no name for the same reason.

- **Identified and ordered.** A `notification` frame is the only kind carrying an `id:` — its
  position in the controller's log, monotonic within the controller's process. A client applies them
  in the order given.
- **Held in a bounded in-memory log**, so a client that reconnects can be handed what it missed while
  it was away. The bound is the controller's; the log is not an event store and is not durable — a
  **controller** restart loses entries no client had been sent yet, and its ids restart with it.
- **The cursor is the controller's, keyed by the client principal.** The position each named client
  has been delivered to is held by the controller and persisted on its ZFS share, not by the client:
  a request carries nothing that claims a position, and `Last-Event-ID` is **ignored**. A
  notification emitted while a client is restarting is delivered when it comes back, once.
- **The position advances as the frames go out**, so a client that dies mid-flight loses that entry
  rather than being handed it twice.
- **A connect is never refused over the cursor**, whatever the share holds. A client with no cursor
  (a first-ever connect), a cursor ahead of the log (the normal state after a controller restart) and
  a cursor that has fallen off the bounded log's back all connect and are handed what is still
  there — nothing already logged in the first two cases, whatever the bound left in the third.
- **The payload carries the fact and nothing else** — no `Environment` and no display name: the
  client holds the env, so it renders the message against state it already has.

### The enrollment channel

A parked client-enrollment request ([Enrollment](#enrollment--a-machine-holding-no-credential-asks-for-one)),
announced to whoever can put it in front of an operator. It names no environment, so it holds no
slot in the state channel's per-env map.

- **Every subscriber sees every announcement**, and only a client that renders the operator's prompt
  acts on one. No per-client filtering is built, and flat authorization is what makes that
  acceptable: a subscriber is already an unrestricted named client, so nothing on the frame grants
  it authority it lacks. It is not nothing, though — the frame carries `requestId`, the one secret
  guarding the enrolling machine's unauthenticated handoff, so a subscriber that does not render the
  prompt **ignores the frame and never logs it**.
- **Unidentified, and coalesced per request id.** No `id:` field and no cursor — this channel has no
  log to resume from — and a subscriber holds one slot per request id rather than a queue.
- **Seeded on connect, not replayed.** A subscriber attaching is sent every request **still parked**:
  pending only, the expired pruned off and the answered omitted, so nothing already settled raises a
  second prompt. That is what keeps a client's reconnect inside a request's TTL from stranding it.
  The seed and a concurrent announcement of the same request are **one** frame, not two.
- **The payload carries everything the prompt renders**, so answering needs no follow-up fetch: the
  id the answer is addressed by, the name asked for, the code to compare against the asking
  machine's screen, and `replacesExisting` — true iff that name already holds a record, which
  approving drops.
- **No credential rides this frame.** The mint happens on approval and its result reaches the asking
  machine's own poll, once.

### The session channel

An environment's **whole** Claude Code session set, both kinds, carrying the same session views
`GET /environments/{envId}/sessions` serves and no field beyond them. It is pushed whenever the set
changes — which includes a Claude **turn boundary**, since a session's `title`, `lastActivityAt` and
`working` move with one, and a headless session's send and interrupt. A frame's `working` is the
worker's verdict as of the `/status` pull behind it, not a live read. The set is **not** a field on
`Environment` (D233), and no field on `Environment` reports a session's liveness — the boot `claude`
session's own state rides this channel like every other session's — so a turn boundary moves no
`state` frame.

- **Whole-set, never a delta, coalescing per env, latest-wins.** A frame replaces what a subscriber
  holds for that env, and a client that stops draining holds one pending set per env rather than a
  queue.
- **Unidentified and never replayed.** No `id:` field, no cursor, no resume — the state channel's
  rule, for the same reason (D024).
- **Seeded on connect.** A subscriber attaching is sent one frame per environment the controller
  holds a set for, before any further change. There is no fleet-wide session fetch to reconcile
  against, so the seed is what lets a subscriber tell "no sessions" from "not told yet". The seed
  and a set published concurrently are **one** frame, not two.
- **An empty set rides the wire.** `{"sessions": []}` is what an env with none carries — the key is
  always present here (D083) — so "no sessions" is stated rather than left to silence.
- **An environment whose worker cannot answer reports the set its next boot restores.** The live
  set comes off the worker-status cache entry, and while that entry exists it is the only source.
  With no entry — a stopped environment, and a **running** one whose worker is unreachable — the
  controller reads the worker's own session registry off the share instead
  (D099). That set is **interactive rows only**: a headless session is an in-memory reservation the
  worker never persists, so a list carrying one would promise a session the next boot does not bring
  back. Every row of it carries `state: running` — the field is live liveness, the registry's own
  status is the restore disambiguator, and a row that ran when the pod went down is exactly what
  comes back — so a consumer tints those rows by the **environment's** status, never by the row's.
  Every row carries `working: false`: no live worker stands behind it. Starting the environment is
  what replaces the set, and ending a session is what takes a row off it.
- **The `gone` frame is that env's last word on this channel too.** A departure drops the env's set,
  and no session frame follows it.

### The timer channel

Every [timer](#timers--per-project-scheduled-prompts) of every project, pushed whenever the
controller commits a change to it — its creation, its deletion, and any later write to it — as the
same `Timer` a read answers, `nextRunAt` included. A write the controller refuses changes nothing
and pushes nothing.

- **Whole, never a delta, coalescing per timer id, latest-wins.** A frame replaces what a subscriber
  holds for that timer, and a client that stops draining holds one pending value per timer rather
  than a queue. A write that leaves a timer as it was pushes no frame for it.
- **Unidentified and never replayed.** No `id:` field, no cursor, no resume — the state channel's
  rule (D024).
- **Seeded on connect.** A subscriber attaching is sent one `timer` frame per timer the controller
  holds, before any further change — every project's, in no promised order. The seed and a change
  published concurrently are **one** frame, not two.
- **A `timer-gone` frame carries the timer id and nothing else**, and rides the wire **once** per
  deletion; a deleted timer is left out of every later seed. A timer created and deleted before a
  subscriber drained reaches it as the `timer-gone` alone, so a client treats a `timer-gone` for a
  timer it does not hold as nothing to do.
- **A run's end is a change of `lastSuccess` or `lastFailure`.** A frame that leaves both as the
  client holds them ended no run, whatever else it moved: a run starting, its `running` record
  filling in, or an occurrence consumed while a run is in flight
  ([How a timer runs](#how-a-timer-runs)). A client that announces outcomes announces on that change
  alone. The frame that carries a one-off's new `lastFailure` carries its retries as that failure
  left them, never a later frame.
- **A forced stop is a change of `lastForcedStop`**, pushed in a frame of its own ahead of the frame
  recording the run's end, which a slow drain can coalesce it into.

### The usage channel

The Claude subscription's [usage reading](#usage--the-claude-subscriptions-limits-read-only), pushed
after every poll the controller makes, as the same `UsageReading` `GET /usage` answers at that
moment. A poll pushes its reading whether or not it got an answer and whether or not anything in the
reading moved: one that moves only `takenAt`, one that fails as the poll before it did and one that
makes no call each push one frame. A client that wants changes alone compares the readings itself.

- **One value, latest-wins.** A subscriber holds one pending reading rather than a queue: one that
  stops draining is handed the newest reading, not each one it missed.
- **Unidentified and never replayed.** No `id:` field, no cursor, no resume — the state channel's
  rule (D024).
- **Seeded on connect.** A subscriber attaching is sent the reading as the route answers it then,
  `no-reading-yet` too, before any poll's frame. The seed and a reading published concurrently are
  **one** frame, not two.

---

## Worker-proxied families — the shared gate

The code-tunnel, web-editor, sessions (incl. headless) and projects sections are **stateless** proxies to
surface ③: the pod IP and the per-env control token are re-resolved per call and the controller keeps
no state of its own. Every route in them runs the same env gate, in this order — `404 not-found` if
the env is unknown, then `409 conflict` if its status is not `running`, then `502 worker-unreachable`
if the pod has no IP yet, the control token is unreadable, or the proxied call fails at the
transport. Past the gate a route answers on its own terms, stated at the route or at its family.
Three routes are outside the gate: `GET …/tunnel/open`, which is unauthenticated and collapses every
non-redirect outcome to a bare `404`; and `GET …/projects` and `GET …/sessions/cwds`, which the
controller answers itself, in every env status, without calling the worker.

---

## Code-tunnel (per environment)
The editor attach, offered **iff the deployment enabled it**
(`controllerConfig.codeTunnel.enabled`, default off, surfaced as
`capabilities.codeTunnel.enabled`): where it did not, no env is composed with a `codeTunnel` block,
so every route below answers `409 capability-unavailable` and `tunnel/open` its bare `404` — from
each env's next roll, since a pod keeps the input it was composed with (`worker-api.md`'s rule for
every value in that file). There is **one shared tunnel identity** across all envs — the operator
does a device login at most once, ever (D042); a per-env login is never required. The surfaced `url`
is always the controller-built redirect link, `/environments/{envId}/tunnel/open` under
[KubeCoder's own address](#kubecoders-own-address), never the worker's raw
`vscode://vscode-remote/tunnel+<name>/<path>?windowId=_blank` deep link, which stays **internal** as
that redirect's target: custom-scheme links are not tappable in clients like Telegram (D089; the
deep link itself is D088). Tapping the link opens the project in the operator's **local** VS Code
over the tunnel — not a web/browser editor.

Past the gate every route in this family maps a worker-origin failure the same way: `409` →
`409 capability-unavailable` — the one error the worker's three tunnel routes raise (the env's input
contract carries no `codeTunnel` block, `worker-api.md`), kept as a slug **distinct** from the
gate's env-not-`running` `409 conflict` since both are `409`s here and only the slug tells "this env
has no tunnel" from "start the env first"; everything else, a worker `404` or `500` included, →
`500 internal`. The mapping is also what keeps `tunnel/open`'s collapse total: that route answers a
bare `404` on every non-redirect outcome (below), so a worker-origin failure has to reach it as this
surface's own problem+json rather than as a raw `500`.

### `POST /environments/{envId}/tunnel` — start
No request body. `200` → a **tunnel status**, one of:
```jsonc
{ "state": "active", "url": "https://kubecoder.example.com/environments/acme-widgets-a3efb1/tunnel/open" }
{ "state": "starting" }
{ "state": "login_required",                       // only on the FIRST login across all envs, ever
  "verificationUri": "https://github.com/login/device", "userCode": "ABCD-1234",
  "expiresAt": "2026-06-16T18:40:00Z" }
```

### `GET /environments/{envId}/tunnel` — status
`200` → the same shape, `state` ∈ `{ inactive, starting, login_required, active }`. `url` is present
(as the redirect link) iff the worker reports a deep link and KubeCoder has an address.

### `GET /environments/{envId}/tunnel/open` — redirect to the deep link
**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set); every other route here stays bearer-token-protected. This is the path the surfaced
tunnel `url` points to.
No request body and no response body — the target is in the `Location` header. **307** to the worker's raw
`vscode://vscode-remote/tunnel+<name>/<path>?windowId=_blank` deep link iff the env has an
**active** tunnel (D089); every other outcome — inactive / `login_required` / unknown / stopped /
unreachable env — is a bare **404** with no body, so an unauthenticated caller cannot tell them
apart.

### `DELETE /environments/{envId}/tunnel` — stop
No request body. `204`. Idempotent. The operator's tmux/Claude session is unaffected.

---

## SSH transport (per environment)
The env's second way in: an unprivileged `sshd` in the dev container, exposed on the env's own
LoadBalancer at `<endpoints.host>:22`. **Deployment-wide** (`controllerConfig.sshd`) — no start,
no stop, no per-env toggle — so the family holds exactly one route: the redirect the surfaced
`capabilities.sshd.url` points at. It is **not** worker-proxied and runs no part of the shared gate;
it builds the raw deep link, which the projection itself never carries, from the env's host and the
path in the worker-status entry, the two that field is derived from.

### `GET /environments/{envId}/ssh/open` — redirect to the Remote-SSH deep link
**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set); every other route here stays bearer-token-protected. No request body and no response
body — the target is in the
`Location` header. **307** to the raw
`vscode://vscode-remote/ssh-remote+ubuntu@<host>/<path>?windowId=_blank` deep link **iff** the
env's `capabilities.sshd.state` is `running` and its `endpoints.host` is not `null` (D089's shape);
every other outcome — unknown / stopped / unreachable env, sshd disabled, any other state, or an env
that is reached at nothing — is a bare **404** with no body, so an unauthenticated caller cannot tell
them apart. `<host>` is `endpoints.host` as it stands when the link is followed, and `<path>` what
the worker reports as `opens` ([worker-api.md](worker-api.md#get-capabilitiessshd)). `ubuntu` is the
one login the env's sshd accepts, and naming it means that the link needs no client-side `Host`
stanza.

---

## Web editor (per environment)
The env's web editor ([`capabilities.editor`](#resource-environment)) has no start, no stop and no
switch, so the family holds exactly one route: the one that gives the token the editor's gate
checks. It runs the [shared gate](#worker-proxied-families--the-shared-gate).

### `GET /environments/{envId}/editor/token` — the editor's token
No request body. `200` → the env's editor token, in the body alone:
```jsonc
{ "token": "9f2c4e7a1b3d5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4" }
```
The controller reads it from the env's worker on every call
([worker-api.md](worker-api.md#get-capabilitieseditortoken)), keeps no copy and logs nothing of it.
There is one token per environment, changed only by a Reset, so the route gives the same token across
the env's stops, starts and restarts until its next Reset.

- **Who may call it.** Any named client. The env's own self-action token is refused it with `403
  forbidden`: the route is not on the whitelist. No surface of KubeCoder's calls it — no MCP tool,
  `kc` command, bot reply or extension.
- **Refusals.** The shared gate's: `404 not-found`, `409 conflict` for an env that is not `running`,
  and `502 worker-unreachable`. Past it, an editor that holds no token — its start still ahead, or a
  token the worker could not write — is `409 capability-unavailable`, and any other worker failure
  is `500 internal`.
- **Getting in through the gate.** The gate listens on `capabilities.editor.address`, the pod's IP,
  which is reachable inside the cluster alone, and serves the editor under
  `capabilities.editor.basePath`. Every request, and every WebSocket's upgrade, carries the token in
  `X-Editor-Token`; the gate takes the header off before the editor sees it and passes the rest as
  sent. Without the right token a request is refused with `401` `application/problem+json` of type
  `editor-token-refused`, which no answer of the editor's is, so a caller that meets it reads the
  token here again; an editor that does not answer is `502` of type `editor-unreachable` while the
  gate is bound, and a refused connection while the editor waits to restart. The gate's
  whole contract is [worker-api.md's](worker-api.md#the-editors-gate).

---

## Sessions (per environment)
The controller proxies the per-env Claude **session** operations to the worker (surface ③) —
proxy-gated as above — save the launch-cwd list, which it answers itself. KubeCoder tracks **many**
sessions per env, of two kinds; the list and the
status snapshot are unified across both. Every shape here is the surface-③ shape and carries the
same fields `worker-api.md` states — but not byte-for-byte: a proxied read the controller
re-serializes through its own models carries an unset optional present-but-`null` and an empty list
with its key present, where the worker omits both (D083). That two-surface rule lives in
[`worker-api.md`](worker-api.md#status-snapshot-shape-both-kinds); the two list routes below state
their own empty-case shape on **this** surface.

Past the gate every route in this family (headless included) maps a worker-origin
failure the same way: `404` → `404 not-found`; `409` → `409 session-busy` (the busy signal
— only the headless send yields one, never conflated with the env-not-running `409 conflict`);
everything else → `500 internal`. The headless create alone relays its refusals instead, as its
entry below states.

### `GET /environments/{envId}/sessions` — list sessions
`200` → a list of session views. The list is **unified across both session kinds**; each view
carries its `mode` ∈ `{ interactive, headless }` discriminator and its worker-derived `title`
display label, forwarded verbatim:
```jsonc
{ "sessions": [
    { "name": "claude",   "title": "Reviewing the deploy chart",  "state": "running",
      "mode": "interactive", "cwd": "/work/Widgets",
      "lastActivityAt": "2026-06-16T18:40:11Z", "working": true, "sessionId": null },
    { "name": "claude-2", "title": "Porting the title algorithm", "state": "stopped",
      "mode": "headless",    "cwd": "/work/Widgets",
      "lastActivityAt": "2026-06-16T18:10:02Z", "working": false, "sessionId": "8c1f…" }
  ] }
```
`state` ∈ `{ running, stopped }` — the worker's derived liveness. `working` is whether the session is
working right now — mid-turn or, interactive only, with a background shell still running — which
the worker computes when it serves this read; its rule is
[`worker-api.md`](worker-api.md#sessions-surface-③)'s. `sessionId` is the Claude
conversation the session is bound to — headless-only, and the meaning
[`worker-api.md`](worker-api.md#status-snapshot-shape-both-kinds) states. An env with no sessions answers
`{"sessions": []}`: the key is **always present** here, where the worker's own surface drops it from
the empty body altogether.

### `GET /environments/{envId}/sessions/cwds` — list launch-cwd candidates
Answered by the controller from the ZFS share, in **every** env status — no pod and no worker call
is involved, and it is outside the shared proxy gate. `404 not-found` → unknown env. `200` → the
candidate launch directories the picker offers, plus `configuredCwd` — the folder a cwd-less start
launches in — each a **`/work`-relative** display path (the D087 form):
```jsonc
{ "cwds": ["Widgets", "Widgets/docs"], "configuredCwd": "Widgets" }
```
A candidate is every folder holding a **tracked `CLAUDE.md`** — a file `git ls-files` lists under
that exact name — in a git repo the env can see; a repo with no commit offers none. Ordered
configured repo dirs first (primary repo, then each extra in configured order), then every *other*
git repo one level under `/work` by directory name — compared **case-insensitively**, with runs of
ASCII digits read as **numbers** (`aRepo` before `Zed`, `env2` before `env10`) and ties broken on
bytes so the order is total — and within a repo in `git ls-files` order. It is the rule the
worker's in-pod picker applies, read live on every call: a commit, or a `CLAUDE.md` only staged,
shows on the next read with no restart.

Which repos are read, and which folder is `configuredCwd`, follows the status. A `running` env
answers for its pod as composed: the repos and launch folder it started with. Any other env answers
for its next start: `config.yaml` as it stands, its `cwd` defaulting to the primary repo's folder,
or the primary repo alone in recovery mode or when the file is absent or invalid. Only what the pod
sees under `/work` is read, so a checkout whose git directory lies outside `/work` offers nothing.

`configuredCwd` is **required** and need not be among the candidates. An env with no checkout yet,
or an empty discovery, answers `{"cwds": [], "configuredCwd": "…"}` — the `cwds` key is present
here too, where the worker's own surface drops it.

### `POST /environments/{envId}/sessions` — start a session
**Optional** request body carrying the operator's chosen launch `cwd`
(D104) and the session's first instruction; absent ⇒ the bare behaviour (the worker auto-assigns the
name and launches in the env's configured cwd with no first turn). `cwd` is a **`/work`-relative or
absolute** path the controller forwards verbatim for the worker to resolve through its single rule
(D091) and record as the session's cwd (D081).

`initialPrompt` is the launched session's **first user turn**, forwarded verbatim and validated
nowhere in the controller — the worker hands it to `claude` at spawn, so the session comes up
already working on it. It is **one-shot at launch**: nothing records it, so a later resume or boot
restore of that session carries none, and it is **not** a channel to a running session (surface ①
has none for interactive sessions). It changes no `cwd` semantics.
```jsonc
// request body (optional) — absent ⇒ launch in the env's configured cwd with no first turn
{ "cwd": "Widgets/docs", "initialPrompt": "Run the slice's test phase." }
```
`200` → a **session op result**, proxied verbatim from the worker. The worker's create path is
**optimistic** (D157) — it answers as soon as tmux has spawned Claude, before Claude's `SessionStart`
hook has reported its id — so `sessionId` is **typically empty** here and converges to the real id
moments later (the next `GET …/sessions` carries it). The usable handle is `name`. A session that
spawns and then dies still answers `200` and drops out of the list once the worker reaps it.
```jsonc
{ "name": "claude-2", "state": "running", "sessionId": "" }
```

### `GET /environments/{envId}/sessions/{name}` — status snapshot
Kind-agnostic (both kinds); proxies `GET /sessions/{name}`. Query (optional) `waitMs=N`, a
wake-on-idle the worker caps at 10 s. `200` → a **status snapshot**, `mode` forwarded.

### `DELETE /environments/{envId}/sessions/{name}` — end a session
Kind-agnostic (both kinds); proxies `DELETE /sessions/{name}`. Targets the session by path name; no
request body. `204`. Idempotent.

### Headless sessions (per environment)
The controller proxies the worker's **headless** drive surface (surface ③), one delegate per op —
stateless, proxy-gated and worker-origin-mapped as above. Headless-only ops live under
`/environments/{envId}/sessions/headless/…`; the kind-agnostic **status/end/list** are the unified
`/environments/{envId}/sessions/…` routes above.

- **`POST /environments/{envId}/sessions/headless`** — create; proxies `POST /sessions/headless`.
  Optional `HeadlessCreateRequest` body (`cwd`, `resume`, `agent`, `model`, `reasoningEffort`,
  `env` — an ordered list of `NAME=VALUE` pass-through vars — plus the four `claude` flag knobs
  the worker carries into the spawned argv: `disableSlashCommands` and `strictMcpConfig`, both
  `false`-defaulted; `mcpConfig`, an ordered list of path-or-inline-JSON values; and
  `enableCrossSessionMessaging`, `false`-defaulted with the polarity **inverted** — absent leaves
  the protection on, and the worker refuses inbound peer messages and denies peer discovery on
  every turn of the session; `sandbox`, `sandboxWritableDirs` — an ordered list of absolute
  directory paths — and `sandboxReadOnlyCwd`, which box the session in a kernel-enforced write
  scope, the last two implying `sandbox`; and `disableFleetAdmin`, which spawns every turn without
  the environment's fleet tools or their credential — all four `false`/`[]`-defaulted, each
  forwarded verbatim, their meaning [`worker-api.md`](worker-api.md#create-a-headless-session)'s);
  `200` → a **status snapshot** (`mode: "headless"`, `status` `starting` → `idle`, `sessionId` the
  `resume` id when the body carried one, else empty until the first turn mints one). The worker's
  create refusals are **relayed**, not mapped: its title — the cause, naming the path or the missing
  configuration — reaches the caller unchanged, and nothing is created. A worker `400
  validation-error` (an `env` NAME beginning with `KUBECODER_`; a `sandboxWritableDirs` entry that
  is not an absolute path to an existing directory, a cwd that does not exist, or a read-only cwd
  that is itself a writable root) answers `422 validation-error`; a worker `409
  capability-unavailable` (a boxed create on a pod composed without
  `controllerConfig.sandboxAppArmorProfile`) answers `409 capability-unavailable`. Every other
  worker status maps as above.
- **`POST /environments/{envId}/sessions/headless/{name}/messages`** — send a turn; proxies
  `POST /sessions/headless/{name}/messages`. `{ "message": "…", "midTurn": true }`, `midTurn`
  optional and `false` when absent, both forwarded to the worker; `202` passthrough, **no body**.
  A plain send is `409 session-busy` iff a turn is already in flight (never enqueued). An opted-in
  one joins the turn in flight, and is `409 session-busy` only while that turn is ending or being
  interrupted ([`worker-api.md`](worker-api.md#send-a-turn) states when).
- **`GET /environments/{envId}/sessions/headless/{name}/response?waitMs=N&offset=M&format=F`** — the
  response stream; proxies `GET /sessions/headless/{name}/response`, **streaming the worker SSE
  through** (a FastAPI `StreamingResponse` over the upstream `text/event-stream`, forwarding
  `waitMs`, `offset` and `format`, on a dedicated streaming client whose read timeout exceeds the
  worker heartbeat interval). `format` is `condensed` or `raw`; absent or empty, the worker is sent
  none and streams its default, the condensed frames; any other value is a `422 validation-error`
  before the worker is called. Every frame passes through unchanged — `log`, `message` (one assistant
  message whole, with its `final` flag), `raw` (one line of `claude`'s stdout, its `id:` line and,
  where the worker tags the line, its `tag:` line included), `result` and `incomplete`, as
  [`worker-api.md`](worker-api.md#response-stream-sse) defines them. The upstream status is read at
  stream-open: a non-200 is mapped as above and returned as problem+json with **no** SSE body; only
  a `200` upstream starts the stream.
- **`GET /environments/{envId}/sessions/headless/{name}/log?head=N&tail=N`** — read the condensed
  log; proxies `GET /sessions/headless/{name}/log`. `200` → a **session log response**
  `{ "lines": [ … ] }`.
- **`POST /environments/{envId}/sessions/headless/{name}/interrupt`** — interrupt the in-flight
  turn; proxies `POST /sessions/headless/{name}/interrupt`. `204` passthrough.

---

## Projects (per environment)

An env's projects: list them, and run its curated `kc project` build/test/lint/setup automation.
This is the surface the north **MCP adapter** (a controller ① client, the bot's twin) drives for
its project tools. The **list** is the controller's own, read from the files on the share. The
**run** proxies the worker's project-command surface (surface ③), proxy-gated as above. `kc
project` is single-repo and cwd-bound, so the **worker owns the multi-repo fan-out** and the
controller forwards one-for-one. The run's shapes are the surface-③ shapes stated identically in
`worker-api.md`. A worker-origin failure maps `404` → `404 not-found` and everything else →
`500 internal`.

### `GET /environments/{envId}/projects` — list the env's projects
Answered by the controller from the ZFS share, in **every** env status — no pod and no worker call
is involved, and it is outside the shared proxy gate. `404 not-found` → unknown env. `200` → the
env-wide **project list**: for each repo the listing walks, in repo order, one row per component in
that repo's `.kubecoder/project.yaml`, in `projects:` file order:
```jsonc
{ "projects": [
    { "project": "root",   "description": "the KubeCoder monorepo", "cwd": "KubeCoder",        "repo": "KubeCoder" },
    { "project": "worker", "description": "in-pod Go agent",        "cwd": "KubeCoder/worker", "repo": "KubeCoder" },
    { "project": "root",   "cwd": "lib/vendor",                     "repo": "lib/vendor" }
  ] }
```
- `project` is the component name: the `projects:` map key, where `root` is the repo itself and
  any other key a folder name.
- `description` is the component's summary, `null` when the manifest omits it or leaves it empty.
- `cwd` is the effective working dir the verbs run in, rendered **`/work`-relative**: a path under
  `/work/` shows the part after it, and any other path shows absolute. An explicit `cwd` is used
  verbatim when absolute and joined under the repo's checkout otherwise, the join cleaned
  (`./src/../app` → `app`). Without one it is the component key's folder, and `root`'s is the
  checkout itself.
- `repo` is the repo's whole `/work`-relative dir (`lib/vendor`, never `vendor`). It tells
  same-named components across the env's repos apart.

**Which repos it walks** depends on the status:
- **`running`** — the repos the env's pod was composed with, in composed order: the primary, then
  each `repos:` extra. This is the set `POST …/projects/{verb}` runs in. It is read back from the
  pod's own composition, so a repo added to, removed from or broken in `.kubecoder/config.yaml`
  since the pod started leaves it unchanged until the restart that applies the file.
- **Every other status** — the env's [declared repos](#resource-environment) (`repos` on the
  `Environment`). For a stopped env that is `.kubecoder/config.yaml` as it stands now. When that
  file is invalid, and for a `recovery` env, it is the primary repo alone.

A shared repo is read from the project's clone of it, which is what the pod mounts at its `dir`. A
repo whose checkout is missing, or that has no `.kubecoder/project.yaml`, contributes no rows, and
an empty file is a manifest with no components. None of these is an error. The listing reads each
component's key, `description` and `cwd`, and ignores every other key — the verbs, `jenkins`,
`autopatch` and an unknown key are checked by the worker when a verb runs, not here. A
`.kubecoder/project.yaml` that is not valid YAML, or whose `projects:` map, `description` or `cwd`
is not the shape the worker reads, fails the **whole** listing with `500 internal`. Its `detail` names the file
and what is wrong with it (`lib/vendor/.kubecoder/project.yaml: …`).

### `POST /environments/{envId}/projects/{verb}` — run a project command
Proxies the worker's `POST /projects/{verb}` with `{verb}` ∈ `setup | build | test | lint`.
**Optional** request body carrying the component selector; **absent ⇒ all** components in all of the
env's repos. A body-less POST is accepted (no `422`); a **present** body is validated strictly by the
usual wire-model rules (an unknown field is a `422 validation-error`) and forwarded verbatim to the
worker's own forgiving `POST /projects/{verb}` decode:
```jsonc
// request body (optional) — absent ⇒ every component in every repo
{ "project": "worker" }
```
`200` → a **project-command result**:
```jsonc
{ "ok": false, "exitCode": 1, "output": "worker: go test ./...    [FAILED]\n<failed command output>\n", "nothingRan": false }
```
- `ok` = `exitCode == 0`; `output` is the terse init.d-style status text (plus the failed command's
  combined output on failure). A command that **runs but fails** (e.g. a failing test) is a normal
  **`200` `ok=false`** result — **not** an HTTP error; the controller does not translate a nonzero
  `exitCode` into a 4xx/5xx.
- `nothingRan` is `true` when no statement ran in any of the env's repos for a `build`, `test` or
  `lint` — every repo lacked a manifest, the selected component, or a statement for the verb. The
  result is then `exitCode` `3` and `ok=false`, still a normal `200`: neither a pass nor a failure.
  With some repo having run, the code comes from the repos that ran. A `setup` result never sets it.
- The `{verb}` is proxied one-for-one and is **not** validated here: an **unknown `{verb}`** (∉ the
  four literals) or a `project` selector naming **no** component is the worker's `404`, surfacing as
  `404 not-found`. A **malformed** `.kubecoder/project.yaml` is the worker's `500`, surfacing as
  `500 internal`.

---

## Repos (discovery — replaces the old `/projects`)

### `GET /repos` — repos in the whitelisted namespaces
Every repo whose owner is a whitelisted namespace, read live from the GitHub API per request and
**never cached** (D047). Query: `sort` ∈ `name` (default) | `last-activity`; `page` ≥ 1 (default 1);
`perPage` 1–200 (default 50). An out-of-range or unknown value is a `422 validation-error`.
```jsonc
{ "items": [ { "repo": "acme/Widgets", "namespace": "acme",
               "name": "Widgets", "description": "…",
               "lastActivityAt": "2026-06-16T18:40:00Z" } ] }   // pushed_at; the last-activity sort key
```
`502 github-unreachable` iff enumeration fails for **every** whitelisted namespace — a distinct slug
from the tunnel/session `worker-unreachable` 502, so the bot can tell a GitHub outage from a worker
outage. A partial failure (some namespaces unreachable) is logged and skipped, and the reachable
repos are still returned.

### `GET /repos?q=<text>` — fuzzy search
Token-based, prefix-anchored, typo-tolerant matches over each repo's **namespace + name only**
(D076): query and data are normalized (NFD, diacritics stripped, lowercased) and the query is
tokenized on whitespace; a repo matches iff **every** query token prefix-matches the namespace **or**
the name by Damerau-Levenshtein within a length-scaled budget `min(floor(len/4), 3)`. A blank query
→ empty. `200` → `{ "items": [ { …repo…, "distance": 2 } ] }`, `distance` being the sum of each
query token's best distance, ranked best-first.

### `GET /repos/recent` — recently used
The last 10 repos an env was created for (controller-owned MRU). `200` → the same `RepoItem` shape,
carrying `repo`/`namespace`/`name` only (`description` and `lastActivityAt` are `null`).

There is **no** `hasConfig` field — discovering it needs a clone, so the controller
doesn't pretend to know. A repo without a `.kubecoder/config.yaml` is **not** rejected:
`POST /environments` clones it and drops in a default manifest (D060).

---

## Profiles & capacity (read-only)

### `GET /profiles`
```jsonc
{ "items": [ { "name": "claude-dev",
               "defaultMemoryLimit": "8Gi" } ] }    // from the profile's main-container YAML (D030)
```

### `GET /capacity` — node capacity view
```jsonc
{ "node": "node-1", "allocatableMemory": "60Gi",
  "usedMemory": "21Gi",          // whole-node usage (NodeMetrics); null when metrics are unavailable
  "committedMemory": "9Gi",      // summed container limits of every env's live pod, capacity-exempt envs' included
  "runningEnvironments": 1,      // the admission gate's slot count on this node — NOT environments.length, and no exempt env
  "maxEnvironments": 5,          // the node's cap: its own entry, else defaultMaxEnvironments; null when neither is set (D140)
  "overflowEnvironments": 0,     // how many of runningEnvironments sit on a timer overflow slot
  "overflowSlots": 2,            // the deployment's timers.overflowSlots: slots above the cap for scheduled timer runs
  "exemptEnvironments": 0,       // capacity-exempt envs on this node, none of them in runningEnvironments
  "environments": [
    { "envId": "acme-widgets-a3efb1", "status": "running",
      "committedMemory": "9Gi",  // every container's limit in the live pod spec (dev + sidecars)
      "usedMemory": "1200Mi" },  // the pod's usage (PodMetrics); null with no pod or no sample
    { "envId": "acme-gadgets-77c0aa", "status": "stopped",
      "committedMemory": "8Gi",  // no pod → the profile's memory limit (prospective size)
      "usedMemory": null }
  ] }
```

**The memory figures gate nothing.** Admission is a per-node _count_ cap
(D066), not a memory sum: env pods are composed with a **0 memory request** (D124), so the scheduler
does not bound them by memory and the gate is `runningEnvironments` vs the node's `maxEnvironments`
— the pair the `409 admission-blocked` extensions carry on a refusal (above), reported here before
one. `runningEnvironments` is the gate's own slot count on `node` (a status that counts against
admission **or** a live pod, on an env that is not capacity-exempt), so it is not
`environments.length`: a stopped, pod-less env is a row that holds no slot, and so is a
capacity-exempt env whatever its status or pod. `maxEnvironments` is that node's own entry in the
controller config's `nodes` map, and `controllerConfig.defaultMaxEnvironments` for a node without
one. It is `null` when neither is set — not "no limit" but the misconfiguration the gate refuses
everything in (D140); the count still answers. `overflowEnvironments` counts the environments among
`runningEnvironments` whose pod carries the overflow lease — started by a scheduled timer run on one
of the deployment's `overflowSlots` above the cap ([How a timer runs](#how-a-timer-runs)) — so
`runningEnvironments` may exceed `maxEnvironments` by up to `overflowSlots`. `exemptEnvironments`
counts the capacity-exempt environments on `node` — a status
that counts against admission **or** a live pod, as the slot count has it — which
`runningEnvironments` leaves out; no cap bounds it. The overflow pair and `exemptEnvironments` are
on the `409 admission-blocked` extensions too. The usage figures are **measured**, via the
aggregated `metrics.k8s.io` API (D190): the header `usedMemory` is the **whole node's** — system
pods included — so it may exceed the sum of the env rows. `committedMemory` sums **every**
container's memory limit (dev container plus sidecars) in the live pod spec of every env on the node
— a status that counts against admission **or** a live pod, the slot's own union with the exemption
left out — so an env holding a pod contributes its committed memory whatever its status says, and a
capacity-exempt env's pod contributes though it holds no slot; an env with no pod contributes
nothing to the header total and its row falls back to the profile's memory limit. The count cap
deliberately overcommits, so `committedMemory` may exceed `allocatableMemory`. A metrics read
failure is non-fatal: `200` with the allocatable and committed figures and `null` usage fields — "no
reading", never a measured zero.

---

## Usage — the Claude subscription's limits (read-only)

### `GET /usage` — the five-hour and weekly usage, as the controller last read it
```jsonc
{ "takenAt": "2026-10-26T19:51:20Z",  // when the endpoint answered the figures in windows; null while this controller process has had no answer it can read
  "stale": false,                     // false only when the latest poll got an answer the controller can read
  "staleReason": null,                // why the latest poll got none (below); null exactly when stale is false
  "windows": [
    { "window": "five_hour", "share": 0.08, "resetsAt": "2026-10-26T21:00:00Z" },
    { "window": "seven_day", "share": 0.77, "resetsAt": "2026-10-29T10:00:00Z" } ],
  "answer": { "five_hour": { "utilization": 8.0, "resets_at": "2026-10-26T21:00:00.492967+00:00", … }, … } }  // the endpoint's whole answer, as it came; null until there is one
```

The figures are the Claude subscription's, from its OAuth usage endpoint
(`GET https://api.anthropic.com/api/oauth/usage`), and **only the controller's poll calls it**: once
when the controller starts, then every 10 minutes. The route never calls the endpoint — it answers
what the latest poll left, always `200` — and the reading lives in memory only, so a controller
restart starts again at `no-reading-yet`. Any named client may read it; an env principal is refused
with `403 forbidden`. A client holding [`GET /stream`](#get-stream--the-fleet-state-stream-sse) is
pushed the reading after every poll instead ([The usage channel](#the-usage-channel)).

`windows` holds one entry per window the endpoint answered with an object, `five_hour` then
`seven_day`; a window it answered `null` for, or with a numeric `utilization` but a `null`
`resets_at`, is left out, so either may be missing. `window` is the endpoint's own key. `share` is
the window's use as a fraction — the endpoint's percent ÷ 100, unclamped, so it may pass `1`.
`resetsAt` is UTC, to the whole second.
`windows` carries no status or severity and no per-model window. A **stale** reading keeps the
`takenAt` and `windows` of the last answer the controller could read; with none yet, `takenAt` is
`null` and `windows` is empty.

`answer` is the endpoint's whole answer: the JSON object of its latest `200`, with the endpoint's own
keys, values and `null` entries, none of them interpreted. It is always present.

- **An answer the controller cannot read is still sent on.** A `200` whose JSON object does not give
  the two windows makes the reading stale with `endpoint-error`, and `answer` is that new object
  beside the older `windows`.
- **Without an answer it repeats the last one.** An error status, a body that is not a JSON object,
  an unreachable endpoint and a poll that makes no call all leave it as it was. It is `null` only
  until the first answer since the controller started that can be sent on.
- **Text and numbers JSON cannot carry are replaced in place.** U+FFFD replacement characters stand
  for an unpaired surrogate escape (`"\ud800"`) in a key or a value, and `null` for a number JSON has
  no form for (`NaN`, `1e999`).
- **An answer that cannot be sent on even so**, such as one nested too deep, leaves `answer` as it
  was. The other fields still follow the new answer, so a fresh reading can hold an older `answer`.
- **`takenAt` dates `windows`, never `answer`.** `answer` can be newer, after one the controller could
  not read its windows from, or older, after one it could not send on.

`staleReason` is one of a closed set:

| `staleReason` | The latest poll |
|---|---|
| `no-reading-yet` | has not finished: the first poll since the controller started |
| `no-credential` | found the credential file missing or unreadable, or holding no access token, and made no call |
| `token-expired` | found the access token past its `expiresAt` and made no call |
| `token-rejected` | was refused by the endpoint: `401` or `403` |
| `rate-limited` | was answered `429` |
| `endpoint-error` | failed any other way: unreachable, timed out, any other status, or a `200` whose body the controller cannot read |

The access token is the shared home's `.claude/.credentials.json`'s, read afresh on every poll: the
controller never writes that file and never refreshes the token, so a token past its `expiresAt`
stays `token-expired` until a running `claude` refreshes the file, and the next poll picks that up.
Nothing of the credential appears in any response. A **failed call** — `token-rejected`,
`rate-limited`, `endpoint-error` — backs the next one off: the interval doubles from 10 minutes up to
an hour, a `Retry-After` asking for longer is waited out, and the first answer the controller can
read brings it back to 10 minutes. A poll that makes no call is no failure and keeps the 10-minute cadence.

---

## Timers — per-project scheduled prompts

A **timer** is a prompt the controller runs on a schedule. It belongs to a **project**, not to an
environment: `repo` (`owner/Name`) names it, and projects compare by slug — the lowercased
`owner-name` an env-id is built from (D027) — so a case-different reference to the same repository
names the same project. No environment of the project needs to exist for a timer to be created.

Two route families serve one set of timers. **`/timers`** is operator-only and names any project.
**`/environments/{envId}/timers…`** also admits that environment's own self-action token (`timers`,
Authentication above): it names no repo, resolves the project from the environment's own record,
and serves that project's timers only — a timer of any other project answers `404` there, never
`403`.

Timers live in one deployment-wide file on the share, `system/timers.json`, which the controller
reads **once, at startup**, so every timer survives a controller restart. Each timer's two run logs
are kept beside that file, in `system/timer-logs/`, never inside it
([`GET /timers/{timerId}/log`](#get-timerstimeridlog--a-runs-log)). An absent file is no
timers. A file that is present and produced no timer list is logged as an error and never refuses
startup: every list reads empty, and every create, delete and run now answers `409 conflict` titled
`the timer store is unreadable` rather than being written over the timers still on the share, until
the file is readable **and** the controller has been restarted.

Every change to a timer is pushed on the fleet stream's [timer channel](#the-timer-channel).

### Resource: `Timer`

```jsonc
{
  "timerId": "3f9a1c2e",                  // opaque, assigned on create
  "repo": "KubeCoderApp/KubeCoder",       // owner/Name — the project
  "title": "Nightly triage",
  "prompt": "…",
  "at": null,                             // a one-off's instant, in UTC …
  "cron": "0 3 * * *",                    // … or a five-field cron expression; exactly one of the two is set
  "timezone": "Europe/Amsterdam",         // the zone `cron` is read in: the deployment's, never per timer
  "model": null,                          // null: the engine's default
  "reasoningEffort": null,                // null: the engine's default
  "createdAt": "2026-09-18T08:00:00Z",
  "nextRunAt": "2026-09-19T01:00:00Z",    // computed on every read, never stored
  "lastScheduledFor": null,               // the last occurrence consumed
  "running": null,                        // { scheduledFor, startedAt, envId, sessionName, startedEnvironment, queuedUntil }
  "lastSuccess": null,                    // { scheduledFor, startedAt, endedAt, envId, sessionName, result, conversationId }
  "lastFailure": null,                    // { scheduledFor, startedAt, endedAt, outcome, reason, envId, sessionName, result, judged, conversationId }
  "lastForcedStop": null,                 // { stoppedAt, envId, sessionsEnded }
  "failedRuns": null,                     // a one-off's scheduled runs failed in a row, 1 to 4; null when none
  "retryAt": null,                        // when a one-off's pending retry is due; null when none is pending
  "inError": false                        // a one-off whose retries are used up
}
```

`nextRunAt` is the next occurrence after `lastScheduledFor`, else after `createdAt`. A one-off's
first occurrence is its `at`: `nextRunAt` is `at` until that occurrence is consumed. From then on it
is `retryAt`: the time of a pending retry, and `null` when none is pending — while the `at` run
or a retry's own run is in flight, once a run has succeeded, and in the error state. `cron`
is read in `controllerConfig.timezone`. A value the controller cannot resolve as a zone falls back to
UTC with an error log and no startup refusal, and `timezone` then reads `UTC`: it is always the zone
in effect.

Across a DST change a cron timer's occurrences follow Vixie cron. A **fixed-time** cron is one whose
minute and hour fields are both free of wildcards: a field starting with `*`, `*/N` included, is a
wildcard, and a range or list such as `1-3` or `0,30` is not. A fixed-time match in the interval the
clock skips runs once, at the first minute after that interval, and matches that land on the same
minute share one run. A fixed-time match in the interval the clock repeats runs in the first pass
only. In Europe/Amsterdam, `30 2 * * *` runs at 03:00 on the spring night and once, at 02:30 CEST,
on the autumn night, and `0 1-3 * * *` runs at 01:00 and 03:00 on the spring night. A **wildcard**
cron follows the wall clock: it runs in both passes of a repeated interval and not at all in a
skipped one, so `*/10 2 * * *` does not run on the spring night. `nextRunAt`, due-ness and the
catch-up after downtime count these same occurrences. A cron whose every match in the next 50 years
falls where the clock skips has no occurrence: its `nextRunAt` is `null` and it never runs.
`* 2 * 3 L0`, a wildcard cron on the last Sunday of March, is one such cron in Europe/Amsterdam.

`running`, `lastSuccess` and `lastFailure` are `null` on a timer that has never run. In
`lastFailure`, `outcome` ∈ `{ skipped, failed }`, `reason` ∈ `{ in-use, no-environment,
no-capacity, start, worker-unreachable, timeout, controller-restarted, turn-error,
controller-error }`, and `judged` lists the environments a run considered and could not use, each
`{ envId, detail }`. In both records, `conversationId` is the conversation the run's session was
bound to, the id a session resumes it by. A session is bound to one only once its turn begins. It
is `null` when the run created no session or its turn never began, when a controller restart lost
the run, when it could not be read, and on a record written before the field existed.

In `running`, `queuedUntil` is set while a scheduled run waits for an environment slot
([Starting one](#how-a-timer-runs)): the moment its wait runs out. It is `null` otherwise, cleared
in the write that fills `envId`, and absent from a record written before the field existed, which
reads as `null`.

`lastForcedStop` is the last stop of an environment whose pod carried this timer's overflow lease,
made as a run there ended ([Stopping it afterwards](#how-a-timer-runs)). `envId` is the environment
stopped and `stoppedAt` when. `sessionsEnded` names every session other than the stopping run's own
that a live read found just before the stop, working or idle — the sessions the stop ended — and is
`[]` when there were none and `null` when they could not be listed. It is `null` until such a stop
lands, and is always present.

`failedRuns`, `retryAt` and `inError` are a one-off's retries
([A one-off's failed run is retried](#how-a-timer-runs)), and are always present. `failedRuns`
counts the one-off's scheduled runs — its `at` run, then each retry — that failed or were skipped
in a row, `1` to `4`. It is `null` until one does, and again once a run of the timer succeeds.
`retryAt` is when the pending retry is due, and `null` when none is pending; while it is set,
`failedRuns` is that retry's number, `1` for the first. `inError` is `true` exactly when
`failedRuns` is `4`: the retries are used up. On a cron timer the three are `null`, `null` and
`false`.

### How a timer runs

The controller checks every timer once a minute; after a controller start, its first check waits
for the start's upgrade roll of running environments to finish. A timer is **due** when its next
occurrence is at or before now. The pass **consumes** the occurrence: `lastScheduledFor` moves to the latest
occurrence at or before now, never a pass the DST rule above suppresses, so after controller
downtime at most one missed occurrence runs, and a run's `scheduledFor` beside its `startedAt` shows
how late it started. A one-off's occurrences are its `at` and, after a failed run, its pending
retry (`retryAt`, below).

- **The run starts.** The controller sets `running` — `scheduledFor`, `startedAt`,
  `startedEnvironment: false` — in the same write that consumes the occurrence, or in the write that
  accepts a [run now](#post-timerstimeridrun--run-now). It fills `envId` once it has picked an
  environment (setting `startedEnvironment` when the run starts it) and `sessionName` once the run's
  session exists. A run that waits for a slot sets `queuedUntil` as its wait begins, and the write
  that fills `envId` clears it. Nothing else sets `running`, and the write recording the run's outcome clears it.
- **An occurrence due while `running` is set is not scheduled.** It is consumed — `lastScheduledFor`
  moves and the timer's frame is pushed, so `nextRunAt` stays right — and nothing is written to
  `lastSuccess` or `lastFailure`. A one-off's pending retry is the exception: it is not consumed.
  Only a run now can be in flight when it falls due. The retry stays pending, `nextRunAt` still its
  `retryAt`, and the first check after that run ends starts it, unless that run succeeded and so
  cancelled it.
- **The environment.** Candidates are the project's environments that no client manages
  ([`managedBy`](#resource-environment) `null`), matched by slug, in natural, case-insensitive order
  of their visible name (the display name, else the env id). The run takes
  the first **available** one: `running`, in `normal` mode, with no lifecycle job in flight, its
  setup finished, taken by no other run, and with no session `working` on a live read of its
  worker's session list, made when the run picks. Two runs never share an environment: a run holds
  the one it picked until it is done with it.
- **Starting one.** When none is available, the run starts the first environment, in the same
  order, that is `stopped`, in `normal` mode, with no recorded error and held by no other run — an
  environment another run is starting is held by that run. The start is
  `POST /environments/{envId}/start`'s own, admission check included, with one allowance: a run
  started for a due occurrence may take one of the deployment's `timers.overflowSlots` above the
  node's `maxEnvironments`, and is admitted while the node's environment count is below the two
  summed. A start admitted with the count already at or above `maxEnvironments` is an **overflow
  start**: its environment's pod carries a lease naming the timer, and no pod that later replaces it
  does. A run asked for with run now and a prompt run never take an overflow slot. A
  capacity-exempt environment (`capabilities.capacityExempt`) wants no slot: its start is admitted
  on any count and is never an overflow start, so its pod carries no lease. The run then
  waits for the environment to settle (`wait=settled` on the wait's default budget, 15 minutes)
  and reads it live again, as above; an environment taken meanwhile is not used. With no
  environment to start, the run is skipped `in-use`.
- **Waiting for a slot.** A run started for a due occurrence whose start is refused admission —
  no normal slot and no overflow slot — waits up to `controllerConfig.timers.queueMinutes`
  (default 0: no wait) before it is skipped `no-capacity`. While it waits it holds no environment,
  and about every 30 seconds it takes the pick and the start above afresh: an environment of its
  project that has come available serves it at once, with no slot. Waiting runs claim a freed slot
  first in, first out — a run does not start an environment while a run that has waited longer has
  one to start too — and a run started for a due occurrence that would start one while such a run
  waits joins the back of the queue instead. A run whose environment to start is capacity-exempt
  takes no slot, so it neither waits behind a waiting run nor holds one back: it starts that
  environment at once. The wait counts as the run in flight: an occurrence
  due during it is consumed as above, and a controller restart during it loses the run like any
  other. A run asked for with run now and a prompt run never wait.
- **Stopping it afterwards.** An environment the run started is stopped once the run is done with
  it, whatever the run's outcome and even when its timer was deleted mid-run. The stop first waits,
  up to 15 minutes, until no lifecycle job on it is pending and it has come up or come to rest, then
  leaves it if it is `stopped`, `error` or `deleting` or something else is using it: another run
  holds it, or a live read of its sessions finds one `working` other than the run's own. An
  environment that read cannot reach is left as it is, one still in transition when the wait runs
  out is stopped, and one the run did not start is never stopped — unless its pod carries a lease.

  **An environment whose pod carries an overflow lease** when a run there ends — alive or dead —
  is stopped instead whatever its sessions, after the same wait, in `error` too. This holds for
  every run that reaches it, picked or started, and for a run asked for with run now and a prompt
  run as well: the lease belongs to the pod. It is left only when it is already `stopped`,
  `stopping` or `deleting`, or another run holds it, whose own end stops it. Just before the stop a
  live read lists its sessions; a read that fails does not hold the stop back. The stop lands as
  `lastForcedStop` on the timer the lease names, whichever run made it, and on no timer when that
  timer has been deleted. A stop that fails is logged and records nothing; the lease stays on the
  pod, so the next run that ends there, or the next controller start, stops it. A pod rebuilt by an explicit restart, or one
  replacing a pod lost to eviction, carries no lease. Nothing warns before the stop.
- **The turn** is a standard headless session: created with the timer's `model` and
  `reasoningEffort` (no agent, no environment variables, `strictMcpConfig` false), the prompt sent,
  and read to the turn's result. `controllerConfig.timers.runTimeoutMinutes` (default 60) bounds the
  turn from the send, so a run's wait for a slot is never counted against it. The run ends its session in every outcome that created one, first reading
  the session's conversation id and its whole condensed log. Each read is best effort: one that
  fails leaves `conversationId` `null` or the run with no log, and changes neither the outcome nor
  its reason.
- **The record.** A turn that completes lands in `lastSuccess`, its `result` the turn's text clamped
  to 4096 bytes of UTF-8 (a longer text keeps its tail, behind `…`), and its `conversationId` the
  session's conversation. Every other ending lands in `lastFailure`:

  | `outcome` / `reason` | When | `envId` / `sessionName` / `judged` / `conversationId` |
  | --- | --- | --- |
  | `skipped` / `no-environment` | the project has no candidate: no environment, or only managed ones | null / null / `[]` / null |
  | `skipped` / `in-use` | none of its environments is available and none can be started, or the environment it started was taken meanwhile | null, or the started environment / null / each environment and why / null |
  | `skipped` / `no-capacity` | none of its environments is available, and admission refused starting a stopped one — for a run that waits, through its whole wait | null / null / each environment and why / null |
  | `failed` / `start` | the start was refused otherwise, or the started environment did not settle: it came up `error` or `stopped`, or was not settled within 15 minutes | the environment / null / that environment and why / null |
  | `failed` / `worker-unreachable` | the worker did not answer, or the environment stopped under the run | the environment / the session, if created / `[]` / the conversation, if the turn began |
  | `failed` / `timeout` | the turn outran the run timeout; the run interrupted it | the environment / the session / `[]` / the conversation, if the turn began |
  | `failed` / `turn-error` | the turn ended in an error or was interrupted by someone else (its text in `result`), or the worker refused one of the run's session calls | the environment / the session, if created / `[]` / the conversation, if the turn began |
  | `failed` / `controller-restarted` | the controller restarted while the run was in flight | the environment / the session, as `running` had them / `[]` / null: the id is read only as a run ends its session |
  | `failed` / `controller-error` | the controller hit an error it does not handle; the traceback is in its log | the environment, if the run reached one / the session, if created / `[]` / the conversation, if the turn began |

  A skip consumes its occurrence like any run, and a run's wait for a slot comes before its skip,
  never after it. A cron timer's skipped or failed run is not retried: its next occurrence is its
  next chance.
- **A one-off's failed run is retried, hourly, three times.** When a run started for a one-off's
  due occurrence ends in `lastFailure` — skipped or failed, whatever the reason, a run a controller
  restart lost included — the write recording it raises `failedRuns` by one and sets `retryAt` an
  hour after the run's `endedAt`. That retry is the one-off's next occurrence. The check that finds
  it due consumes it — `retryAt` goes `null` and `lastScheduledFor` moves to it — and starts a run
  for it as for the `at` occurrence, scheduled for the retry's time, the overflow slot and the wait
  for a slot included. While that run is in flight `failedRuns` stays and `nextRunAt` is `null`.
  When the fourth such run fails, `failedRuns` is `4`, no retry is set and `inError` is `true`: the
  **error state**, from which only a [run now](#post-timerstimeridrun--run-now) runs the one-off.
  A run that succeeds, scheduled or run now, ends the retries: `failedRuns` and `retryAt` go
  `null` and `inError` `false`. A run now that fails changes none of the three, and begins no
  retries. A run's outcome and what it does to the retries land in one write. The retries are kept
  with the timer on the share, so they survive a controller restart, and a retry that fell due
  while the controller was down runs at its first check.
- **The run's log** lands beside its record as the record is written: the timer keeps the
  condensed log of the run behind `lastSuccess` and of the one behind `lastFailure`, each replaced
  when the next record of its kind lands, so a failure's log survives the next success. A record
  whose run left no log — a skip, a start that failed, a run a controller restart lost, a log that
  could not be read — has none, never an earlier run's.
  [`GET /timers/{timerId}/log`](#get-timerstimeridlog--a-runs-log) reads it.
- **Deleting a timer whose run is in flight** stops its later occurrences. A run started for a due
  occurrence that has not yet picked or started an environment — one waiting for a slot, or one not
  yet at its first attempt — ends at its next attempt, before the pick: it starts no environment
  and sends no prompt, and no waiting run gives way to it meanwhile. A run that has picked or
  started one finishes and ends its session. Either way its outcome and log are discarded: no read
  or frame shows the timer again.
- **A controller restart loses a run in flight**, and nothing re-attaches to it. Every overflow
  lease has therefore lost its run: at start, before its upgrade roll of running environments, the
  controller stops every environment whose pod carries a lease, alive or dead, whatever its
  sessions. That stop lists no sessions and records nothing, so no `lastForcedStop` lands for it;
  the lost run's own outcome is recorded below. The upgrade roll never restarts an environment
  whose pod carries a lease: one it reaches is stopped instead, and that stop records nothing
  either. Neither stops an environment whose record was found corrupt and replaced by the
  controller's repair, since a stop would clear the error that repair recorded: the controller
  logs a warning and leaves it running, holding its overflow slot until the operator stops it. Once the restart's upgrade roll has finished, and before the first check, the controller records every
  timer whose `running` is set `failed` / `controller-restarted` and clears `running`. It then ends
  the run's session if that survived the restart, and gives an environment the run had started the
  same guarded stop, holding it from every run until that is done. The same pass cleans up after
  the [prompt runs](#post-prompt-runs--run-a-prompt) the restart lost. A run now or a prompt run
  asked for before then waits for it.
- **A one-off is kept a week after its last run.** Once its occurrence is consumed, a one-off stays
  readable, its outcome included, until seven days after its last run ended — a run now restarts the
  week. The next check after that deletes it, its logs with it, which pushes `timer-gone`. A cron
  timer, a one-off whose `at` is still ahead, a one-off with a retry pending, a one-off in the
  error state and a timer whose run is in flight are never deleted. The error state holds until a
  run now succeeds, and the week then counts from that run's end, or until the timer is deleted.

### `GET /timers` — list
`200` → `{ "items": [ <Timer>, … ] }`: every timer of every project, in creation order. An optional
`?repo=owner/Name` narrows the list to that repository's project, compared by slug.

### `POST /timers` — create
```jsonc
{ "repo": "KubeCoderApp/KubeCoder", "title": "Nightly triage", "prompt": "…",
  "cron": "0 3 * * *",                          // or "at": "2026-09-20T09:00:00+02:00" — exactly one
  "model": "opus", "reasoningEffort": "high" }  // optional; absent, null or empty → the engine's default
```
`200` → the `Timer`, with its `title` trimmed and its `cron` normalised to single spaces.

- `422 validation-error` iff `repo` is not in `owner/Name` form; the body does not carry exactly one
  of `at` and `cron`; `at` is not an RFC 3339 date-time with an offset (a unix timestamp is refused);
  `cron` is not five fields — minute, hour, day of month, month, day of week, with no seconds field,
  no `@` alias and no random (`R`) or hashed (`H`) field — or croniter refuses it, or it never fires; `title` is empty after trimming, over
  64 characters or carries a control character (the display-name rule of `rename`, except that an
  empty title is refused rather than a clear); `prompt` is empty or blank, or over 65,536
  characters; or the body carries a field not shown here.
- `409 conflict` iff the timer store is unreadable (above).

### `GET /timers/{timerId}` — get one
`200` → the `Timer`; `404 not-found` for an unknown id.

### `DELETE /timers/{timerId}` — delete
No body. `204`: the timer is gone, its run logs with it, and none of its later occurrences runs, a
one-off's pending retry included. A
run of a due occurrence that has not yet picked or started an environment ends without starting
one ([How a timer runs](#how-a-timer-runs)); a run that has goes on to its end.

- `404 not-found` for an unknown id.
- `409 conflict` iff the timer store is unreadable — ahead of the `404`, which would deny a timer out
  of a set this process never read.

### `POST /timers/{timerId}/run` — run now
No body. An extra run of the timer, started at once through the same pick, start and turn as a due
occurrence ([How a timer runs](#how-a-timer-runs)), except that its start takes no overflow slot;
there is no environment-scoped twin. `202` → the
`Timer`, its `running` set and scheduled for the moment the run was asked for.

- It leaves the schedule alone: `lastScheduledFor` does not move, and a one-off whose `at` is still
  ahead still runs then. `nextRunAt` moves in one case: a run now that succeeds on a one-off with a
  retry pending cancels that retry. An occurrence that falls due while this run is in flight is
  consumed by the overlap rule, as for any run, except a one-off's pending retry, which waits for
  this run to end.
- It stands outside a one-off's retries ([How a timer runs](#how-a-timer-runs)). One that fails is
  no failed run of them: it begins none, and leaves `failedRuns`, `retryAt` and `inError` as they
  were. One that succeeds ends them: a pending retry is cancelled, the error state is left, and the
  one-off is deleted a week after that run. A one-off in the error state runs by this route alone.
- Its outcome lands in `lastSuccess` or `lastFailure` like any run's.
- `404 not-found` for an unknown id.
- `409 conflict` while the timer's run is in flight (`running` is set) — a run a controller restart
  lost included, until the restart's check has recorded it — and iff the timer store is unreadable,
  ahead of the `404`.

### `GET /timers/{timerId}/log` — a run's log
The condensed log of the run behind one of the timer's records, whole, as the worker answered it
when the run ended its session; there is no environment-scoped twin. `?record=success` names the
run behind `lastSuccess` and `?record=failure` the one behind `lastFailure`; without it, the later
of the two, the timer's last run.

`200` →
```jsonc
{
  "record": "failure",                  // success | failure: whose run this is
  "startedAt": "2026-09-19T01:00:02Z",  // that record's startedAt / endedAt
  "endedAt": "2026-09-19T01:14:40Z",
  "lines": [ "…" ]                      // the condensed log lines; null when the run left none
}
```

- `lines` is `null` for a record whose run left no log ([How a timer runs](#how-a-timer-runs)).
- `404 not-found` for an unknown id, for a timer that has never run, and for a named record the
  timer does not have.
- `422 validation-error` for any other `record`.

### `GET /environments/{envId}/timers` — the environment's project's timers
`200` → `{ "items": [ <Timer>, … ] }`: the timers of the project the environment's record names, in
creation order. `404 not-found` when the share holds no record of the environment.

### `POST /environments/{envId}/timers` — create one for the environment's project
The `POST /timers` body without `repo`; a body naming one is a `422`. `200` → the `Timer`, whose
`repo` is the environment's own. The rules, the `422`s and the `409` are `POST /timers`'s, and
`404 not-found` answers an environment with no record.

### `DELETE /environments/{envId}/timers/{timerId}` — delete one of the environment's project's timers
No body. `204` as `DELETE /timers/{timerId}`. `404 not-found` alike for an environment with no
record, an unknown timer id, and a timer of another project. `409 conflict` iff the timer store is
unreadable, ahead of the timer's `404`.

---

## Prompt runs — a timer's run, on demand

A **prompt run** is one prompt the controller runs once, at once, as it runs a timer's
([How a timer runs](#how-a-timer-runs)), with no timer around it. The route is operator-only, like
`/timers`, and has no environment-scoped twin.

### `POST /prompt-runs` — run a prompt
```jsonc
{ "repo": "KubeCoderApp/KubeCoder", "prompt": "…",
  "model": "opus", "reasoningEffort": "high",          // optional; absent, null or empty → the engine's default
  "webhookUrl": "https://hooks.example/prompt-runs" }  // optional; absent or null → no delivery
```
`202` → `{ "runId": "8c1f4e2a9b7d3c60" }`, at once, while the run carries on. `runId` is opaque and
random, so it never repeats across controller restarts. No route reads or lists a run afterwards:
its outcome reaches the caller only through [its webhook](#the-webhook--a-prompt-runs-outcome),
and the controller logs it. A run asked for without `webhookUrl` delivers nothing.

- **The run is a timer's run**, step for step: the pick among the project's environments, matched
  by slug; the claims every run honours, whatever its kind, so a prompt run and a timer run never
  share an environment; the start when none is available; the turn under
  `controllerConfig.timers.runTimeoutMinutes`; the session ended in every outcome, its conversation
  id and condensed log read first; the guarded stop of an environment the run started, or the
  forced stop of one whose pod carries an overflow lease, recorded on the lease's timer; and the
  outcomes of the reason table. The one step a timer's run has and a prompt run lacks is the write
  of the timer's record.
- **A project with no environment**, or only managed ones, is accepted. Its run is skipped
  `no-environment` at once and is never held until an environment exists.
- **A controller restart loses a run in flight**, as it loses a timer's. How far the run got — the
  environment it picked or started, and its session — is kept on the share, one file per run in
  `system/prompt-runs/`, until the run has ended. The restart's pass over lost runs
  ([How a timer runs](#how-a-timer-runs)) ends a lost run's session if that survived the restart,
  and gives an environment the run had started the guarded stop, holding it from every run until
  that is done. Nothing is delivered for a lost run.
- `422 validation-error` iff `repo` is not in `owner/Name` form; `prompt` is empty or blank, or over
  65,536 characters; `webhookUrl` is not an absolute `http` or `https` URL; or the body carries a
  field not shown here, such as an environment or a session.

### The webhook — a prompt run's outcome
A run asked for with a `webhookUrl` has its outcome delivered there once it has fully ended: after
the stop of the environment it reached, the point where a timer's run writes its record.

```jsonc
// POST <webhookUrl>, Content-Type: application/json — no signature, secret or authorization header
{
  "runId": "8c1f4e2a9b7d3c60",               // the id the 202 answered
  "repo": "KubeCoderApp/KubeCoder",
  "success": null,                           // exactly one of success / failure is set
  "failure": {
    "scheduledFor": "2026-09-30T09:00:00Z",  // scheduledFor and startedAt: the moment the run was asked for
    "startedAt": "2026-09-30T09:00:00Z",
    "endedAt": "2026-09-30T09:14:40Z",
    "outcome": "failed", "reason": "turn-error",
    "envId": "kubecoderapp-kubecoder-000002", "sessionName": "claude-3",
    "result": "…", "judged": [], "conversationId": "0f5c2a9e-…"
  },
  "log": [ "…" ]                             // the condensed log lines; null when the run reached no session or the read failed
}
```

- `success` / `failure` is the record a timer's `lastSuccess` / `lastFailure` holds for the same
  run ([Resource: `Timer`](#resource-timer)), field for field; which of the two is set is how a
  receiver tells a success from a skip or a failure. `log` is sent whole, as the worker answered it.
- **Delivery is best effort.** A `2xx` answer ends it. Any other answer, a redirect included, a
  connection error or an attempt past its own 10-second timeout is a failure, and the next attempt
  follows: 1 s after the first failure, the delay doubling after each further one up to 5 minutes.
  No attempt starts more than an hour after the first, about twenty attempts in all; when the last
  fails, the delivery is dropped with a log line naming the run. The figures are fixed, not
  configuration.
- **A delivery lives in the controller's memory only.** A controller restart or shutdown drops every
  delivery still pending, and nothing sends it again.
- A delivery holds no environment and no claim, and never delays a run.

---

## Clients — the named-client credential lifecycle

Surface ①'s named clients, both halves as Authentication above states them: the chart-provisioned
`static` ones and the `minted` records in the controller's durable store. Every route here is
**operator-only** — callable by any named client, never by an env principal — except the two
enrollment routes marked open. No route on this surface ever returns a credential the store already
holds: minting and the enrollment poll are the two moments one is on the wire, each of them once.

### `GET /clients` — list the named clients
```jsonc
{ "items": [
    { "name": "bot", "source": "static" },        // chart-provisioned; revoked through the chart
    { "name": "macbook", "source": "minted" }     // a store record; DELETE below revokes it
  ] }
```
`200`. Both halves in one list, sorted by `name`; no credential and no digest. While the minted
store's file is present and unreadable — the fault the three write routes below answer `409` on — the
minted half lists as empty for the life of the process, and nothing in this answer says so: the
records are still on the share, and only a write attempt reports it. `source` ∈
`{ static, minted }` is what says whether `DELETE /clients/{name}` applies — a caller never infers
it from the name. A name appears at most once (Authentication above).

### `POST /clients` — mint a credential
```jsonc
{ "name": "macbook" }
```
`200` → `{ "name": "macbook", "credential": "…", "replaced": false }`. The credential is on the wire
**here and nowhere else, ever**: the store keeps its digest, so no later read returns it and nothing
logs it. The controller normalises the name (trimmed, lowercased) and stores the record under that
spelling, which the response echoes — it may differ from the request. `replaced` is true iff the
name already held a record, which this call dropped; that credential stopped working as this one was
minted.

- `422 validation-error` iff the normalised name is blank, over 40 characters, or does not match
  `[a-z0-9][a-z0-9._-]*`.
- `409 conflict` iff the name is a static client's: a chart-provisioned credential is not minted
  here. The comparison is the normalised name, so `Bot` collides with the static `bot`.
- `409 conflict` iff the store's file is **present and produced no record set** — it could not be
  opened or decoded, or it holds no `clients` list. The set in memory is then not the set on disk,
  so minting is refused rather than written over records still there. It is told apart from the
  chart-provisioned refusal above — same status, same slug — by its title, `the minted client store
  is unreadable`: that one is about the name and is answered by choosing another, this one is about
  the file and no name gets past it. The file is read **once, at startup**, so the refusal stands —
  and no minted credential resolves — until it is readable *and* the controller has been restarted.
  An **absent** file is a legitimately empty store and mints as normal.

### `DELETE /clients/{name}` — revoke a minted credential
No request body. `204`. The record leaves the set the guard resolves against before this returns, so
the revoked credential fails the very next request — no controller restart.

- `404 not-found` iff the store holds no record under that name.
- `409 conflict` iff the name is a static client's: revoked by dropping the chart entry and
  redeploying, never here.
- `409 conflict` iff the store is unreadable, on the condition and with the title `POST /clients`
  states — and **ahead of** the `404` above, which would deny a record out of a set this process
  never read.
- `422 validation-error` on a name the rule above refuses.

### Enrollment — a machine holding no credential asks for one

A client with no bearer cannot call `POST /clients`. It posts an **open** request naming itself, the
controller parks it and announces it on the fleet stream, and an operator answers in Telegram —
comparing a verification code the asking machine displays against the one the prompt carries, so
approving binds the credential to the machine actually in front of them. The two open routes mint
nothing: the mint is on the operator-guarded approval, and a human stands between every request and
every credential. The controller Service is published LAN-only (`isPublic: false`,
D171).

Parked requests are **process state**, bounded both ways: a **300s TTL**, after which a request is
no longer answerable however it is reached, and a cap of **16** parked at once, which refuses the
**newest arrival** rather than evicting one the operator may be mid-approval on. A controller
restart loses them; a client polling across one is told `gone` and asks again.

#### `POST /clients/enrollments` — park a request
**Unauthenticated** — one of the ten open routes this surface declares (Authentication above holds
the set).
```jsonc
{ "name": "macbook" }
```
`200` → `{ "requestId": "…", "verificationCode": "418306", "name": "macbook" }`. `requestId` is
opaque and unguessable — 128 bits of randomness, rendered as 22 url-safe characters — because it is
the **only** secret protecting the one-time handoff below, and it is short enough to ride a Telegram
`callback_data` alongside a verb (64 bytes for the whole string). `verificationCode` is six digits,
displayed by the asking machine and compared by the operator; it is not a secret and guards nothing
on its own — the approval it rides is already operator-guarded. `name` is the normalised spelling the
request is parked under.

The response says **nothing** about the client set: whether the name already holds a record rides
the operator's prompt only, because answering it here would publish to an unauthenticated caller
what `GET /clients` keeps behind the guard.

- `422 validation-error` iff the name fails the rule `POST /clients` states.
- `409 conflict` iff the name is a static client's — refused at **request** time, not at approval,
  so a name that keys durable per-client state never reaches the operator's prompt at all.
- `409 conflict` iff the parked set is full — sixteen requests still inside their TTL, the
  answered-but-uncollected ones counted too, since an answer holds its slot until the poll collects
  it or the TTL prunes it. Nothing parked is displaced.

#### `GET /clients/enrollments/{requestId}` — the poll
**Unauthenticated** — the other of the two. `200` always: no request id is looked up as a
resource, so this route has no `404` arm and cannot be used to probe which ids exist.
```jsonc
{ "state": "pending",  "name": "macbook", "credential": null }
{ "state": "approved", "name": "macbook", "credential": "…" }   // this response only, once
{ "state": "denied",   "name": "macbook", "credential": null }
{ "state": "gone",     "name": null,      "credential": null }
```
`state` ∈ `{ pending, approved, denied, gone }` — the four a client tells apart, so a denial, an
expiry and a lost poll each have their own recovery. The read that answers `approved` carries the
credential and **burns** the request in the same breath, so the next poll answers `gone`. `gone` is
one answer for three histories — expired, already collected, never held — so an id that never
existed is indistinguishable from one that has been spent. All three keys are always present
(D083): `credential` carries a value on that one `approved` response and is `null` on every other,
and `name` is `null` only on `gone`.

#### `POST /clients/enrollments/{requestId}/approve` — mint against a parked request, and `…/deny` — refuse it
No request body. `204`. Operator-only, and the answer carries no body in either direction: the
credential an approval mints goes to the asking machine's own poll and never back to the answering
client, so nothing this pair returns or logs could carry it into Telegram. Approving **replaces**
any record the name already held, per Authentication above, so a re-enrolment kills the old
credential as it lands — which is why `replacesExisting` rides the announcement the prompt is
rendered from. A denial keeps the request until its TTL, so the poll is told `denied` rather than
`gone`.

- `404 not-found`, both routes, iff the request is not pending — expired, already answered, or never
  held. That is a terminal outcome of the flow rather than a refusal: the request is settled and no
  further answer applies.
- `409 conflict`, **approve only** — it is the route that mints — iff the store is unreadable, on
  the condition and with the title `POST /clients` states. The refusal lands before the request is
  marked answered, so it is left **pending** and answerable rather than settled: a retry, a denial
  and the poll's `pending` all still apply to it. No retry mints before the restart the refusal
  names, and that restart loses the parked set (above), so the asking machine enrols again once the
  controller is back.

---

## Catalog (read-only)

### `GET /catalog` — the deploy-time catalog (services / toolchains / secret names / deployment-wide secrets / profiles)
The names an operator needs to author `.kubecoder/config.yaml`, which live only in the deployment's
chart values and in no repo. "Catalog" is overloaded here: this is the **services/toolchains**
catalog the controller config declares, distinct from the **secret catalog** whose *key names*
this route also lists.

```jsonc
{
  "services": [
    { "name": "postgres",                                  // config `services:` map key (D029)
      "description": "Postgres 16 relational database.",   // operator-facing blurb (D183); "" until the chart sets it
      "ports": [ { "port": 5432, "type": "tcp/udp" } ],    // L4 type ∈ http|https|tcp|udp|tcp/udp (D084)
      "memoryLimit": "1Gi",                                // the sidecar's resources.limits.memory; always present
      "mountWork": false }                                 // its sidecar mounts the env's /work; always present
  ],
  "toolchains": [
    { "name": "esp-idf",                                   // config `toolchains:` map key (D115)
      "description": "ESP-IDF firmware toolchain.",        // a service's name, description, ports and memoryLimit, plus one
      "ports": [ { "port": 8080, "type": "tcp" } ],
      "memoryLimit": "2Gi",                                // the sidecar's resources.limits.memory; always present
      "homeOverlays": [ ".espressif" ] }                   // env-wide persistent home paths it provides (D115)
  ],
  "secrets": [ "github-rw", "jenkins-token", "openai-api-key" ],  // LIVE catalog Secret keys — names only (D031)
  "deploymentSecrets": {                                   // catalog key → every variable EVERY env's dev container receives it as
    "jenkins-token": [ "JENKINS_API_TOKEN", "JENKINS_TOKEN" ] },
  "profiles": [ "claude-dev" ]                             // profile names, config order
}
```

**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set); it carries **no** auth dependency, so it answers `200` with no bearer and with an
invalid one. The in-pod `kc catalog` reads it token-less to author `config.yaml`. Nothing in the
payload is a credential — names (catalog keys and env-var names among them), one-line descriptions,
ports, each entry's memory ceiling, whether a service mounts `/work`, and a toolchain's home paths
(D182); the controller Service is published LAN-only (`isPublic: false`).

- **Services / toolchains / profiles** are a **pure read of the mounted controller config**
  (D058), emitted in config-file order. Per service: `name`, `description`, `ports`, `memoryLimit`
  and `mountWork` — `memoryLimit` the catalog container's `resources.limits.memory`, the ceiling its
  sidecar runs under unless a `services:` `use:` entry sets its own `resources`; `mountWork` the
  entry's own, `false` where it is unset: whether the service's sidecar mounts the environment's
  `/work` read-write, each shared repo's overmount inside it. A toolchain carries the first four
  plus `homeOverlays` — the home paths it already provides — so a repo author can tell from the
  catalog what selecting it supplies. **Nothing else** (no image, container env / dev credentials,
  or persistence subfolder). `description` is the one-line catalog blurb (D183), **distinct** from
  the `instructions` blurb `kc env describe` surfaces (D147).
- **Secrets are names only, read live** — the sorted **keys** of the catalog
  Secret at request time (keys-only per D031), **not** a config field. Unreadable or incomplete ⇒
  the list is **empty and the response is still `200`**: `/catalog` never returns an error status.
  So the pure-infallible-config-read property holds for services/toolchains/profiles but **not** for
  the secrets section.
- **`deploymentSecrets` marks the secrets every environment already receives** — the deployment's
  `controllerConfig.secrets` map inverted: each catalog key it names, mapped to **every** env-var
  name each env's dev container receives it as (one key mapped under several variables lists them
  all). Keys and each variable list are sorted; `{}` when the deployment declares none. It is a read
  of the config, **emitted only beside a usable catalog**: when `secrets` degrades to empty, so does
  `deploymentSecrets` — an environment composed against that catalog comes up on the recovery floor,
  which carries no deployment-wide secret. Every key it holds is therefore also in `secrets` (each is
  a key the deployment declares for itself, so a usable catalog holds it). It states the deployment's
  default: a repo whose own `config.yaml` `secrets:` or `env:` declares the same variable gets its own
  entry instead.
- **`/catalog`'s `profiles` are a names-only subset of `GET /profiles` under different auth** —
  `GET /profiles` is operator-only and carries each profile's default memory limit. Neither
  subsumes the other.

---

## KubeCoder's own address

What KubeCoder is reached at from outside the cluster, and what every link it gives out to itself
starts with: the three redirects (`capabilities.codeTunnel.url`, `capabilities.sshd.url`, `logsUrl`)
and the operator manual's address, which an environment gets as `KUBECODER_MANUAL_URL`
([worker-api.md](worker-api.md)). The controller alone works it out:

| `controllerConfig.externalBaseUrl` | The address |
|---|---|
| an http(s) origin with a host (D058), e.g. `https://kubecoder.example.com` | that one, whatever address the Service has |
| missing or empty, which are the same | `http://<address>`, the first **IPv4** address the load balancer gave KubeCoder's own Service — the one the deployment names in the controller pod's `KUBECODER_EXTERNAL_SERVICE` |
| missing or empty, and that Service has no IPv4 address, or none is named | `null` |

An IPv6 address counts as none, as for an environment's `endpoints.host`. The Service's address is
**followed**, not read once: one that comes late or changes is in the next answer here and in a frame
of each environment whose links it moves, with no restart of KubeCoder or of an environment. While
there is no address every one of those links is `null`, and KubeCoder runs as it otherwise does; the
redirect routes themselves answer as ever. What a pod holds is as old as the pod: an environment's
`KUBECODER_MANUAL_URL` is the address as it stood when its pod was composed.

### `GET /address` — what KubeCoder is reached at
```jsonc
{ "baseUrl": "http://192.0.2.10",            // the origin, never with a trailing slash; null while KubeCoder has no address
  "manualUrl": "http://192.0.2.10/help/" }   // the operator manual under it; null exactly when `baseUrl` is
```

**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set). The `manual` container beside the controller asks it, and holds no credential.
Whoever can call it has reached KubeCoder already, so the address tells them nothing. `200` always,
with both fields present.

---

## KubeCoder's root certificate

A deployment without an HTTPS proxy is its own CA. It has an HTTPS proxy **iff**
`controllerConfig.exposure.dnsSuffix` is set and `exposure.frontServiceAnnotations` holds anything,
the condition that an offloaded port's `url` goes by.

- **The root** lasts ten years and is what people install, once per machine. It signs one other
  certificate, which signs in its place and ends when it does. KubeCoder keeps the key of that one;
  the root's own is never written down.
- **Both carry the same limit**: an address in `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`,
  and the DNS suffix with every name under it. Without a suffix the one name allowed is `invalid`,
  which nobody can have.
- **There is one root per suffix** that the deployment has had, and one for having none. All are
  kept with KubeCoder's files, so a suffix that is set back brings its own root back. One is made
  when it is first asked for, and only where there is none.

### `GET /ca.crt` — the root, to install
**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set). Whoever installs it fetches it in a browser, which carries no token, and a
certificate is no secret. It needs no environment.

- `200` → the root for the suffix that is set now, as PEM, and nothing beside it.
  `Content-Type: application/x-x509-ca-cert`, under the file name `KubeCoder-root.crt`.
- Bare **404**, no problem+json body, iff the deployment has an HTTPS proxy.
- Bare **503**, no problem+json body, iff the root could not be made or read. The controller's log
  says why, and KubeCoder runs on without it.

### The environments' certificates
An env with a port that asks for HTTPS (`sslOffload`) has one certificate for all of them, signed by the
second one. The controller makes it with a key of its own, hands both to the worker
([worker-api.md](worker-api.md#put-capabilitieshttpscertificate)) and keeps no copy. No route here gives
one out.

- **It is for `endpoints.host`**, the env's DNS name or its IPv4 address, and for nothing else. An env
  that is reached at an address outside the three ranges gets none, and neither does one that is reached
  at nothing.
- **It runs for seven days.** The controller sends one as soon as a worker says that it waits. Within a
  minute or so it sends another where `endpoints.host` came or changed, where the one that the worker
  holds is from another root, and where that one ends within two days. None of this restarts the env.
- **What is wrong is on `issues`**, as at most one warning, which goes once it is no longer so:
  - the env is reached at an address outside the three ranges. The warning names the two ways to have
    HTTPS, such a range for the load balancer and a DNS suffix;
  - the worker holds no certificate for `endpoints.host`, or one that has ended, two minutes or more after
    the pod's start. The controller's log says why;
  - the certificate ends within a day, so that replacing it has been failing.

  The first two also say that such a port opens in plain once `sslOffload` is off it and the env has
  restarted. An env that is reached at nothing carries the warning on that instead. None of them touches
  pod readiness or lifecycle.

---

## Health
Both are **unauthenticated** — kubelet probes, two of the ten open routes.
- `GET /healthz` → `200 { "status": "ok" }`.
- `GET /readyz` → `{ "status": "ok" | "not-ready", "checks": { … } }`; `200` iff every check passes,
  `503` otherwise, and the `503` body is this same document, **not** problem+json. The checks are
  `config` (loaded — the process would not have started otherwise, incl. the
  D030 memory-limit assertion), `k8s` (the API answers a ping), `cacheSynced` (the watch's initial
  list completed) and `watchAlive`. There is **no** repo-cache check — `/repos` is fetched per
  request and never cached (D047).

---

## `GET /logs/{envId}` — redirect to the env's Headlamp container logs
**Unauthenticated** — one of the ten open routes this surface declares (Authentication above
holds the set); every other route here stays bearer-token-protected. The operator follows this link
from a Telegram message, in a browser,
which carries no token; the controller Service is published LAN-only (`isPublic: false`) and the target is
the operator's own Headlamp (D171). No request body and no response body — the target is in the
`Location` header. The path sits at the root, deliberately **not** under `/environments/{envId}/…`:
it is a redirect *utility*, like the health probes, not a REST operation on the `Environment`
resource.

- `307` → the resolved Headlamp deep link, iff the controller-side template is configured.
- Bare **404**, no problem+json body, iff it is not — the route's **only** failure mode; the
  bodyless form keeps the controller's problem vocabulary out of an open route.

**The route performs no env lookup** — a design property, not an omission; a future reader must not
"fix" it. The target is a substitution into a fixed, operator-owned template, so an **unknown**
`envId` still `307`s (Headlamp renders an empty view for a bogus pod name), and so does a
**stopped / failed / provisioning** env — the link exists *precisely* for an env that is not healthy
(the bot renders it on the setup-failed block), so it is never gated on status. A lookup would also
turn an open route into an env-existence oracle (`307` = exists, `404` = does not).

**This route is the target of the env snapshot's `logsUrl`.** Consumers do not construct that URL:
the controller derives it on every `Environment` (see the field note above) and nulls it wherever this
route `404`s, so the link a consumer renders and the route it hits cannot drift apart.

The target resolves from a controller-owned config field, authoring key `headlampLogsUrl` (python
`headlamp_logs_url`), **OPTIONAL** (default unset): an opaque operator-owned deep-link template
carrying a literal `{env_id}` token, which the controller substitutes with the env id and never
validates — a template carrying no token is redirected to verbatim. Unset ⇒ this route `404`s.

---

## Status-code summary

| Code | When |
|---|---|
| `200` | read; idempotent no-op; a file read, a directory listing and a file find; tunnel state; the editor token; session list/snapshot/op result; project list + command result (a command that runs and fails is `ok=false`, still `200`); KubeCoder's own address; its root certificate; catalog read (the only `/catalog` status — empty `secrets` and `deploymentSecrets` on catalog-unavailable, never an error); client list; a minted credential, on the one response that carries it; a timer list, read or create; an enrollment ticket; the enrollment poll — its four states are all `200`, so an unknown request id is not a `404` |
| `202` | async mutation accepted (create/stop/kill/start/restart/delete/reset); a timer's run now; a headless turn send, passed through with no body. A `wait=ready\|settled` call answers under the same rule, over the snapshot the wait ended on — so a satisfied wait on `/start` is the `200`, and an **expired** one is still the route's own code carrying the current state, never a timeout status |
| `204` | tunnel stopped; session ended; headless turn interrupted; a minted client credential revoked; an enrollment request approved or denied; a timer deleted; a file written or deleted; a manifest check that passed |
| `307` | the three open redirects: `tunnel/open` and `ssh/open` → the raw `vscode://` deep links (tunnel and Remote-SSH); `/logs/{envId}` → the resolved Headlamp link |
| `422` | `validation-error` — the only malformed-request code this surface uses (there is no `400`): a request model that fails validation (unknown field, wrong type, missing required, out-of-range query), `repo` not in `owner/Name` form, a rename over 64 chars or carrying a control character, a client name that is blank, over 40 chars or outside `[a-z0-9][a-z0-9._-]*` after normalisation, a timer create that breaks a rule of [`POST /timers`](#post-timers--create), a find pattern using glob syntax the find does not support, a headless create the worker refuses as invalid (relayed with the worker's title), or a manifest on restart that is present-but-invalid **or absent from the checkout**, or one sent to the manifest check that is invalid (present-but-invalid includes a `profile`, `services` entry, `tools[].use`, `secrets` value, `secretFiles` key or catalog-declared service key the catalog does not hold, the `github` level's own catalog key when the manifest asks for that level, and a `capabilities` grant name the deployment's `kubeconfigs` do not declare). A bad/missing *manifest* on create is not one (default dropped in, or the env brought up in `recovery` mode with an `error` entry on `issues`) |
| `401`/`403` | bad/wrong-surface token; a self-action token for another env; `namespace-not-whitelisted`; on the file routes, `path-outside-work` — a path, a link or a find pattern that leaves `/work` |
| `404` | unknown env (`not-found`) — the worker-proxied gate's first term, restart's and the manifest check's. On the env resource's three `read` routes — `GET /environments/{envId}`, its `/state` stream and its `/image-drift` — that means **no record on the share** and nothing else: a record that is present and could not be read is the distinct `environment-unreadable` `503`. The session and project families also map a **worker-origin** `404` through as `not-found`: a session name the route's own worker handler does not know, an unknown project `{verb}`, a selector naming no component. **Exception — the three open redirects answer with a BARE 404, no problem+json body**, so none leaks the controller's error vocabulary: `tunnel/open` on any non-redirect outcome (unknown / stopped / unreachable / tunnel-less, the family's own mapped problems included, deliberately indistinguishable), `ssh/open` likewise on any non-redirect outcome (unknown / stopped / unreachable env, an env that is reached at nothing, or an sshd not `running`), `/logs/{envId}` only when `headlampLogsUrl` is unconfigured. `/ca.crt` answers the same bare `404` where the deployment has an HTTPS proxy. The file routes answer `404` for an unknown env under the same rule as `GET /environments/{envId}`, and for nothing at the path. Also: a revoke naming no store record, an approve/deny of an enrollment request that is no longer pending, an unknown timer, and on the env-scoped timer routes an environment with no record or a timer of another project |
| `409` | admission blocked, or operation conflicts with current state (incl. the proxied families' and restart's env-not-`running` gate); a rename or a named create to a name already in use is the distinct `name-conflict` slug; a headless send the session refuses — a plain one while a turn is in flight, an opted-in one while that turn is ending or being interrupted — is the distinct `session-busy` slug, passed through from the worker; a tunnel op on an env whose input contract leaves the code-tunnel capability off is the distinct `capability-unavailable` slug, mapped from the worker's own `409`, and so are a boxed headless create on a pod composed without the sandbox profile, relayed with the worker's title, and an editor-token read while the editor holds no token; a mint, revoke or enrollment request naming a chart-provisioned client; a mint, revoke or enrollment approval refused because the minted client store's file is present and this process read no record set from it; an enrollment request arriving with the pending set full; a timer create, delete or run now while the timer store's file is present and this process read no timer list from it; a timer run now while its run is in flight; on the file routes, the distinct `not-a-file` (a directory or a non-regular file where a file is read, written or deleted) and `not-a-directory` (a listing of a non-directory, or a write through a component that is not a directory) slugs, and `conflict` for an env whose manifest is present but invalid, a link loop, a path the pod changed during the call, a write whose expected hash does not match, a write that would create a declared repo's checkout before it is cloned, or a write or delete while a bring-up or teardown of the env is outstanding or the env is being deleted |
| `413` | `file-too-large` — a file read or a written body over 16 MiB |
| `502` | `worker-unreachable` — every route under the shared proxy gate (tunnel, the editor token, sessions incl. headless, the project run): no pod IP, an unreadable control token, or a transport failure. A total GitHub enumeration outage on `/repos` is the distinct `github-unreachable` slug |
| `503` | an upstream dependency the controller needs is not usable: on `restart` and the manifest check, the secret catalog cannot be read (or omits a catalog key the deployment declares for itself: a `controllerConfig.kubeconfigs` entry's, or a value of the deployment-wide `controllerConfig.secrets` map) — the distinct `secret-catalog-unavailable` slug. Distinct from `422` because neither the request nor the operator's manifest is at fault; a key the *manifest* names and the catalog does not hold is the `422`, not this. `GET /environments/{envId}`, its `/state` stream, its `/image-drift` and the file routes answer the distinct `environment-unreadable` slug when the env's record is present on the share and this read of it faulted — retryable, and the answer that keeps `404` meaning "no such env". `GET /readyz` also answers `503` on a failing check, with the readiness document as its body, not problem+json, and `GET /ca.crt` a **bare** `503` when KubeCoder's root certificate could not be made or read |
| `500` | `internal` — including any worker-origin failure the session, project, code-tunnel and editor-token families do not map to a code above, and a malformed `.kubecoder/project.yaml` in a repo the project list walks |
