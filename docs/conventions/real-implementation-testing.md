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

- **Binaries we invoke** — tmux (a throwaway server per test, `tmux -L <socket>`), git (scratch repos
  in `t.TempDir()` / `tmp_path`), shells, the `code` CLI's local behaviour.
- **Our own components** — the controller app (in-process ASGI for a consumer's tests), the worker's
  handlers, the MCP server, the contracts package.
- **Infrastructure we run** — the Kubernetes cluster, filesystems, anything that can be stood up in a
  container.

## External — fake the wire, as thin as possible

Telegram's Bot API, GitHub's API, Microsoft's dev-tunnel relay, Anthropic's API. Fake the **wire**,
not the client library, and shape recorded payloads from real interactions where they exist. Two
suites show the intended shape: the bot stubs `telegram.request.BaseRequest` and runs the real
python-telegram-bot pipeline above it; the MCP adapter stubs only `httpx`'s transport and runs the
real `ControllerClient` under the real MCP protocol.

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
a prd-cluster rollout, an image build the sandbox cannot run — does the deploy-owed path apply
instead: named at acceptance time and proved against a live instance
([live-verification.md](../operations/live-verification.md),
[slice-test-plan.md](../operations/slice-test-plan.md)).

## Where each suite stands

Four scopes meet the rule as written, and their docs are the pattern to copy:
[contracts](../../packages/kubecoder-contracts/docs/testing.md) fakes nothing at all;
[mcp-server](../../mcp-server/docs/testing.md) fakes only the network beneath a real client and a real
MCP server; [vscode-extension](../../vscode-extension/docs/testing.md) drives a real
`http.createServer()` on an ephemeral port and real temp directories;
[bot](../../bot/docs/testing.md) stubs Telegram's transport alone.

Three **standing exceptions** remain, each stated in its own scope's testing doc, each deliberate and
tracked:

- **controller** ([testing.md](../../controller/docs/testing.md)) — the in-memory k8s fakes
  (`FakeCoreV1` / `FakeRbacV1` / `FakeMetricsV1`) back the unit suite, which therefore needs no
  cluster and no network. The compensation is explicit: the
  real cluster is available to agents and is where the behaviour a fake cannot prove — scheduling,
  deletion timing, admission — is verified. This is a settled operator ruling; do not stall
  controller work on it or re-litigate it per slice.
- **worker** ([testing.md](../../worker/docs/testing.md)) — the subprocess, tmux and git seams are
  faked while CI's `golang:1.24-bookworm` stage still lacks tmux. Until that lands the interim floor
  holds: any change that composes or parses a real tool's CLI must probe the real binary ad hoc and
  shape its fixtures from captured output.
- **bot** ([testing.md](../../bot/docs/testing.md)) — `FakeController` fakes a component we own. The
  cross-app suite already drives the bot's real `ControllerClient` against the real controller app
  over `httpx.ASGITransport`, which is where that gap closes.

Extending an existing fake is fine. **Introducing a new fake of a component we control is not** —
that is a divergence to raise, not to widen quietly. Silently extending a legacy fake to new surface
area is how the defect class persists.
