# Module → surface map

One module per contract. The two HTTP surfaces are specified in
`../../../docs/api/*.md`; this page says which module realizes which, and names the several
non-HTTP contracts the package also owns. A model that spans more than one surface gets its own
module rather than being filed under whichever surface came first.

## Surface ① — controller REST

- **`environment.py`** — the central `Environment` resource, used for reads *and* as the payload of
  the `state` frames the surface's two SSE routes push, plus the capability, port, endpoint and issue
  shapes hanging off it. One schema for both, so a fetch and a frame are byte-identical.
- **`controller_api.py`** — everything on ① that is not the `Environment`: the create and rename
  requests, `EnvWait` — the `none|ready|settled` levels a lifecycle call may be held to — and
  `EnvWaitOutcome`, the `KubeCoder-Wait` header's answer on a held one, the headless send and
  response routes' caller-identity header names (`CALLER_ENV_HEADER`, `CALLER_SESSION_HEADER`) and
  their `KubeCoder-Nudge: pending` answer (`NUDGE_HEADER`, `NUDGE_PENDING`), the repo cleanup's
  `RepoCleanupResult`, repo discovery (`RepoItem` and its fuzzy-scored `ScoredRepoItem`), profiles, node capacity, the
  `/catalog` view, the generic `ListResponse[T]` envelope and the fleet's own
  `EnvironmentListResponse`, the named-client credential lifecycle (the client list, the mint pair,
  and the enrollment request / ticket / status trio), the timers (the `Timer` resource with its
  `running`, success and failure records, and the two create requests), and the fleet stream's five
  non-`Environment` frame payloads — `EnvironmentGone` (`{envId}`), `EnvironmentSessions`
  (`{envId, sessions}`), `AgentNotification` (`{envId, message}`), `PendingClientEnrollment` and
  `TimerGone` (`{timerId}`), each carrying the fact and nothing a client already holds.

## Surface ③ — worker REST

- **`worker_api.py`** — `/readyz` and `/status`, plus the tunnel and sshd status blocks and the env's
  whole session set, which `/status` carries beside them as a plain `list[SessionView]` rather than
  as a status block of its own. It also carries the one **request body** on this surface,
  `SshdHostIdentity`: the module is where the sshd shapes already live, and splitting one write body
  out would put two halves of one capability in two files.
- **`session.py`** — the session shapes, spanning surface ③, the surface-① proxy of it, and the
  worker-owned persisted registry (`runtime-state.json`). It carries both session kinds: the
  tmux-backed **interactive** sessions and the queue-less **headless** drive surface (create / send /
  response stream / log / status), unified by the required `SessionMode` discriminator on
  `SessionView` and `StatusSnapshot`. The SSE response stream frames two **flat** payloads —
  `LogEvent` and the terminal `ResultEvent` — named by the SSE `event:` field rather than by a union
  tag, the same reason `notifications.py` is flat.
- **`project_command.py`** — the remote project-command pair (D152): listing an env's build units and
  running `kc project <verb>` in the env pod, proxied on ①. Deliberately flat, so unlike
  `project.py` these shapes join the worker Go closure.
- **`setup_status.py`** — the advisory setup progress the worker publishes, surfaced verbatim on
  `WorkerStatus.setup` and on `Environment.setup`.

## Non-HTTP contracts

- **`worker_input.py`** — `WorkerEnvConfig` and its capability blocks (`WorkerCodeTunnel`,
  `WorkerSshd`, …), the per-env ConfigMap the controller authors and the worker reads at startup.
  The worker never fetches it (D003).
- **`notifications.py`** — the worker→controller SSE forward. Modelled **flat**, with a closed `kind`
  discriminator field and a per-kind optional field rather than a discriminated union, because it must
  project cleanly to Go and keep the drift gate green.
- **`mcp.py`** — the MCP tool definitions the worker serves to the in-pod Claude. Each tool's
  argument schema is *derived* from its pydantic arg model, so no consumer re-lists a name,
  description, or schema; a tool that takes no argument gets an **empty arg model** rather than a
  hand-written `{}`, so the derivation has no exception. An arg model's **docstring is
  Claude-facing** — pydantic renders it as the schema's `description`, which lands in the tool list
  the calling model reads — so a note about why the model looks the way it does goes in a comment
  above the class, never in its docstring. The codegen emits the definitions as the Go-embeddable
  `tooldefs.json` artifact.
- **`manifest.py`** — parsed `.kubecoder/config.yaml`; see
  [manifest-validation.md](manifest-validation.md).
- **`project.py`** — parsed `.kubecoder/project.yaml`; see [project-manifest.md](project-manifest.md).

## Everywhere

- **`problem.py`** — the RFC 9457 problem+json body and the closed `ProblemType` slug set, the error
  shape for every non-2xx on both surfaces.
- **`_base.py`** — `CamelModel`, and nothing else; see [base-classes.md](base-classes.md).
