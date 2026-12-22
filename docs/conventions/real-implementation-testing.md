# Real-implementation testing — fake only what we don't control

The operator's standing rule for every test suite in this project:

> **The only thing we mock is external third-party services. Everything under our control — the
> binaries we invoke, the services we own, the infrastructure we run — is exercised for real in
> tests, with fully scripted setup and teardown.**

A fake encodes the author's *imagination* of a component, so a suite of fakes can only prove the code
agrees with itself. This project's own escaped defects clustered exactly there: four tmux-class
defects reached production through faked tmux seams whose fixtures were imagined rather than captured
from the real binary ([worker/docs/testing.md](../../worker/docs/testing.md)).

## Controlled — test against the real thing

With throwaway instances and scripted setup/teardown:

- **Binaries we invoke** — tmux (a private throwaway server per test), git (scratch repos and scratch
  config homes in `t.TempDir()` / `tmp_path`), shells, the `code` CLI's local behaviour.
- **Our own components** — the controller app (in-process ASGI for a consumer's tests), the worker's
  handlers, the MCP server, the contracts package.
- **Infrastructure we run** — the Kubernetes cluster, filesystems, anything that can be stood up in a
  container.

The isolation has to reach **the code under test**, not just the test. A socket or config flag does
that only where production takes one; where it does not — every worker tmux call is socket-less — the
test redirects the tool through the environment instead, and proves the redirection landed before it
runs anything destructive. Getting this wrong is not a flaky test: an unisolated `kill-server` in a
container that shares `/tmp` with a dev container destroys the operator's live session on every gate
run.

## External — fake the wire, as thin as possible

Telegram's Bot API, GitHub's API, Microsoft's dev-tunnel relay, Anthropic's API. Fake the **wire**,
not the client library, and shape recorded payloads from real interactions where they exist. Two
suites show the intended shape: the bot stubs `telegram.request.BaseRequest` and runs the real
python-telegram-bot pipeline above it; the MCP adapter stubs only `httpx`'s transport and runs the
real `ControllerClient` under the real MCP protocol.

Anthropic's `claude` is the same seam one step out. The worker **spawns** that client rather than
calling an API, so what stands in for it is a binary rather than a transport stub:
`worker/cmd/claude-shim`, whose emitted stream, transcript, status and hook bodies are templated
from goldens captured off a real Claude Code by a committed, re-runnable capture script
([worker/docs/claude-shim/contract.md](../../worker/docs/claude-shim/contract.md),
[goldens.md](../../worker/docs/claude-shim/goldens.md)). `claude` is not a component we control, so
the shim widens no fake of one.

## The availability rule — make it available, don't work around it

A change that cannot be tested against the real controlled component is **not implementable as
briefed**. The implementing agent's duty, in order:

1. **Self-serve where the sandbox permits.** Inside a KubeCoder env pod, `kube-coder-dev-base` grants
   `ubuntu` passwordless sudo for exactly `apt`, `apt-get` and `dpkg` — precisely so an agent installs
   a missing tool instead of faking around it. (The KubeCoder dev host itself has no `sudo` binary at
   all; there, step 2 applies.)
2. **Demand availability.** If self-serve is impossible — no grant, a daemon, a cluster, a CI image
   missing the binary — **stop and require the orchestrator or operator to make it available**, in
   the sandbox *and* in CI. Getting a tool installed is cheap; an escaped defect re-triggers the
   whole machine (re-brief → plan → review → live re-test → hotfix → new cards).
3. **Refuse the fake.** A brief or test plan that forces a fake of a controlled component is a policy
   conflict to raise in the questions round, not to comply with.

Only when the real interaction is *genuinely* unobservable before deploy — a human-visible rendering,
a prd-cluster rollout, a rebuilt image reaching a running pod — does the deploy-owed path apply
instead: named at acceptance time and proved against a live instance
([live-verification.md](../operations/live-verification.md),
[slice-test-plan.md](../operations/slice-test-plan.md)).

## Where each suite stands

Five scopes meet the rule as written, and their docs are the pattern to copy:
[contracts](../../packages/kubecoder-contracts/docs/testing.md) fakes nothing at all;
[mcp-server](../../mcp-server/docs/testing.md) fakes only the network beneath a real client and a real
MCP server; [vscode-extension](../../vscode-extension/docs/testing.md) and
[vscode-desktop](../../vscode-desktop/docs/testing.md) each drive a real `http.createServer()` on an
ephemeral port, real temp directories, and the real `activate()` against a recording fake host;
[bot](../../bot/docs/testing.md) stubs Telegram's transport alone.

Three **standing exceptions** remain, each stated in its own scope's testing doc, each deliberate and
tracked:

- **controller** ([testing.md](../../controller/docs/testing.md)) — the in-memory k8s fakes
  (`FakeCoreV1` / `FakeMetricsV1`) back the unit suite, which therefore needs no
  cluster and no network. The compensation is explicit: the real cluster is available to agents and
  is where the behaviour a fake cannot prove — scheduling, deletion timing, admission — is verified.
  This is a settled operator ruling; do not stall controller work on it or re-litigate it per slice.
- **worker** ([testing.md](../../worker/docs/testing.md)) — the seams that spawn tmux and git drive
  the real binaries, in both of the suite's homes, which are one image: CI's Go stage runs the
  container the local `go` toolchain sidecar runs, and it must carry both. A missing tmux fails the
  suite rather than skipping it — the real-git tests skip themselves. The `claude` the launcher and
  the headless engine spawn is the shim above, which the module builds from its own source and puts
  on the test process's `PATH`, so that stage's container gains no third binary requirement and no
  test skips itself for a missing `claude`
  ([in-the-suite.md](../../worker/docs/claude-shim/in-the-suite.md)). That the shim is a
  reimplementation is an **accepted risk**: a Claude Code release that moves a shape it encodes
  leaves the suite green, which the operator ruled accepted but undesirable, bounded by the captured
  goldens and by `kubecoder@dev` continuing to roll the real binary on every push (D243). What is
  still faked sits above these: the advisory steps' subprocess runner and the `code` CLI behind the
  tunnel and the web editor — the editor's a stand-in process for its supervision and a stand-in
  server behind its gate, with the real `serve-web` checked live. For those the interim floor holds — a change that composes or
  parses one of their CLIs must probe the real binary ad hoc and shape its fixtures from captured
  output.
- **bot** ([testing.md](../../bot/docs/testing.md)) — `FakeController` fakes a component we own, and
  stays: this exception is settled, not a migration waiting for a slot. Two things bound what it can
  cost. The fake is built from the same `kubecoder-contracts` models the real controller returns and
  `ControllerClient` validates, so a contract change breaks it where it is constructed rather than in
  production; and the cross-app suite drives the bot's real `ControllerClient` against the real
  controller app over `httpx.ASGITransport`, which is where the answers the fake invents are checked
  against the actual handler.

Extending an existing fake is fine. **Introducing a new fake of a component we control is not** —
that is a divergence to raise, not to widen quietly. Silently extending a legacy fake to new surface
area is how the defect class persists.
