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
  `EnvWaitOutcome`, the `KubeCoder-Wait` header's answer on a held one, the repo cleanup's
  `RepoCleanupResult`, repo discovery (`RepoItem` and its fuzzy-scored `ScoredRepoItem`), profiles,
  node capacity, the `/catalog` view, the generic `ListResponse[T]` envelope and the fleet's own
  `EnvironmentListResponse`, the named-client credential lifecycle (the client list, the mint pair,
  and the enrollment request / ticket / status trio), the timers (the `Timer` resource with its
  `running` (a wait for a slot included), success, failure and forced-stop records, the two create
  requests, and the `TimerLog` read of a record's run log), the prompt runs
  (`CreatePromptRunRequest`, the `PromptRunAccepted` answer, and the `PromptRunOutcome` body a run's
  webhook is delivered), the env file routes (`FileEntry`, the `FileListing` page and the
  `FileFindResult` page, and `CONTENT_SHA256_HEADER`, the name of the header a read's and a write's
  content hash rides), the subscription's usage (`UsageReading`, `GET /usage`'s body and the `usage`
  frame's payload, with its `UsageWindow` entries, the closed `UsageWindowName` and
  `UsageStaleReason` vocabularies and the usage endpoint's own `answer`, an opaque object), and the
  fleet stream's five non-`Environment` frame payloads — `EnvironmentGone` (`{envId}`),
  `EnvironmentSessions` (`{envId, sessions}`), `AgentNotification` (`{envId, message}`),
  `PendingClientEnrollment` and `TimerGone` (`{timerId}`), each carrying the fact and nothing a
  client already holds.

## Surface ③ — worker REST

- **`worker_api.py`** — `/readyz` and `/status`, plus the tunnel, sshd, web editor and HTTPS status
  blocks, the env's use (`EnvActivity`) and the env's whole session set, which `/status` carries
  beside them as a plain `list[SessionView]` rather than as a status block of its own. It also carries
  the editor token's body, `EditorToken`, which the controller's own token route answers unchanged,
  and the two **request bodies** of the controller's pushes, `SshdHostIdentity` and
  `HttpsCertificate`: the module is where the shapes of their capabilities already live, and splitting
  a write body out would put two halves of one capability in two files.
- **`session.py`** — the session shapes, spanning surface ③, the surface-① proxy of it, and the
  worker-owned persisted registry (`runtime-state.json`). It carries both session kinds: the
  tmux-backed **interactive** sessions and the queue-less **headless** drive surface (create / send /
  response stream / log / status), unified by the required `SessionMode` discriminator on
  `SessionView` and `StatusSnapshot`. The SSE response stream frames three **flat** payloads —
  `LogEvent`, `MessageEvent` (one assistant message whole, with its `final` flag) and the terminal
  `ResultEvent` — named by the SSE `event:` field rather than by a union
  tag, the same reason `notifications.py` is flat. The stream's raw format has no model here: its
  `raw` frame's `data:` is a line of `claude`'s own stdout.
- **`project_command.py`** — the env's project list, which the controller answers on ① itself, and
  the remote project-command pair (D152) that runs `kc project <verb>` in the env pod, proxied on ①.
  All four are flat, but only the run pair joins the worker Go closure: the worker serves no list.
- **`setup_status.py`** — the advisory setup progress the worker publishes, surfaced verbatim on
  `WorkerStatus.setup` and on `Environment.setup`.

## Non-HTTP contracts

- **`worker_input.py`** — `WorkerEnvConfig` and its capability blocks (`WorkerCodeTunnel`,
  `WorkerSshd`, `WorkerHttpsPort`, …), the per-env ConfigMap the controller authors and the worker
  reads at startup. The worker never fetches it (D003).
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
