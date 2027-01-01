package claudemd

import (
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// update, when set via `go test -update`, rewrites the golden files from the current
// render instead of comparing against them. Never hand-edit a golden — regenerate it.
var update = flag.Bool("update", false, "rewrite golden files instead of comparing")

func render(t *testing.T, ctx Context) string {
	t.Helper()
	out, err := Render(ctx)
	if err != nil {
		t.Fatalf("Render: %v", err)
	}
	return out
}

// testManualURL is deliberately NOT the homelab's address: TestTrimmedReferenceMaterialAbsent bans
// that literal, so a pointer hard-coded in the template instead of fed from the pod's stamped
// KUBECODER_MANUAL_URL fails the ban list rather than passing on a render that happens to match.
const testManualURL = "https://kubecoder.example/help/"

func baseCtx() Context {
	return Context{
		EnvId:       "pvginkel-designassistant-a3efb1",
		Cwd:         "DesignAssistant",
		GithubLevel: "rw",
		Kubeconfigs: homelabKubeconfigs(),
		ManualURL:   testManualURL,
	}
}

// homelabKubeconfigs is the entry set the homelab deployment declares (the chart's three
// `controllerConfig.kubeconfigs` entries), an env holding both write grants. The descriptions are
// the deployment's prose, rendered verbatim — nothing here is knowledge the worker has.
func homelabKubeconfigs() []Kubeconfig {
	return []Kubeconfig{
		{File: "config", Description: "has contexts `dev` and `prd` (current context `prd`), granting **read-only** access on both the `dev` and `prd` clusters **plus** read-write access in the `prd` cluster's `development` namespace."},
		{File: "config-dev-write", Description: "an **elevated** dev-write kubeconfig (context `dev`)."},
		{File: "config-prd-write", Description: "an **elevated** prd-write kubeconfig (context `prd`)."},
	}
}

// kubeSection returns the `## Kubernetes access` section of a render, header included.
func kubeSection(t *testing.T, out string) string {
	t.Helper()
	start := strings.Index(out, "## Kubernetes access")
	if start < 0 {
		t.Fatalf("Kubernetes access header missing")
	}
	section := out[start:]
	if next := strings.Index(section[1:], "\n## "); next >= 0 {
		section = section[:next+1]
	}
	return section
}

func TestRendersEnvIdAndCwd(t *testing.T) {
	out := render(t, baseCtx())
	if !strings.Contains(out, "pvginkel-designassistant-a3efb1") {
		t.Errorf("env id missing")
	}
	if !strings.Contains(out, "/work/DesignAssistant") {
		t.Errorf("/work/cwd missing")
	}
}

func TestGithubLevelConditionals(t *testing.T) {
	rw := baseCtx()
	rw.GithubLevel = "rw"
	rwOut := render(t, rw)
	if !strings.Contains(rwOut, "**read-write** GitHub access") {
		t.Errorf("rw block missing")
	}
	if strings.Contains(rwOut, "no** GitHub") {
		t.Errorf("rw should not contain none-block prose")
	}
	none := baseCtx()
	none.GithubLevel = "none"
	out := render(t, none)
	if !strings.Contains(out, "no** GitHub") {
		t.Errorf("none block missing")
	}
	if strings.Contains(out, "**read-write** GitHub access") {
		t.Errorf("none should not contain rw-block prose")
	}
}

// TestToolingSection covers the static ## Tooling pointer block (D187), which replaced the removed
// "what this environment can do" region: it renders unconditionally in every env pod and names the
// commands that wrap the environment. The instruction fields the old region rendered now feed
// `kc env describe` (D186), not the preamble. The pointer that closes the block is conditional and
// has its own test (TestManualPointerReplacesSkillPointer).
func TestToolingSection(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		for _, want := range []string{
			"## Tooling",
			"the KubeCoder CLI for introspection and configuration.",
			"`kc project info` lists what's configured",
			"a full rundown of",
			"- **`kc timer`** — this project's timers",
			"the prompt from `--prompt-file`",
			"run a command in a sibling tool container, in your",
			"Arguments are passed\n  exactly as given, like `kubectl exec`",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("Tooling block missing %q (ctx %+v)", want, ctx)
			}
		}
		// `command grep` and the hang clause's `timeout(1)`, followed together, exit 127 — a
		// false negative under `2>/dev/null` (KC-217) — so the grep paragraph names the form
		// that works under timeout.
		for _, want := range []string{
			"`timeout N command grep …` fails with exit 127",
			"reads as no matches under `2>/dev/null`",
			"Under timeout, plain `grep` already runs the image's own grep",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("grep-under-timeout clause missing %q (ctx %+v)", want, ctx)
			}
		}
	}
}

// TestManualPointerReplacesSkillPointer covers both branches of the pointer that closes ## Tooling.
// The address is the one the controller stamped on this pod, so a pod carrying none gets no pointer
// at all rather than one without a target — the absence behaviour `kc` help's footer already has.
//
// What it replaced named the /kubecoder:kubecoder-env skill, which lives outside the product
// (docs/platform/operator-skills.md): the agent harness lists every installed skill with its
// description regardless of what the preamble says, so the pointer added nothing where the skill is
// installed and dangled where it is not. Nothing rendered into an environment names a plugin
// KubeCoder does not ship — the goldens cannot say that: `-update` would bless its return.
func TestManualPointerReplacesSkillPointer(t *testing.T) {
	out := render(t, baseCtx())
	if !strings.Contains(out, "read the operator manual at "+testManualURL) {
		t.Errorf("manual pointer missing or not fed from the stamped address:\n%s", out)
	}

	off := baseCtx()
	off.ManualURL = ""
	unstamped := render(t, off)
	for _, banned := range []string{"operator manual", "For anything past this"} {
		if strings.Contains(unstamped, banned) {
			t.Errorf("pointer rendered without a target (%q) for a pod carrying no manual address", banned)
		}
	}
	// The omission is byte-clean: no trailing blank lines left where the paragraph was.
	if !strings.HasSuffix(unstamped, "and never sees the shell function.\n") {
		t.Errorf("## Tooling does not end cleanly with the pointer omitted:\n%q", unstamped)
	}

	for _, ctx := range matrixCases() {
		if strings.Contains(render(t, ctx), "kubecoder:kubecoder-env") {
			t.Errorf("the preamble names an operator skill KubeCoder does not ship (ctx %+v)", ctx)
		}
	}
}

// TestTrimmedReferenceMaterialAbsent states the intent of slice 096's trim: the preamble is EAGER —
// every line costs tokens in every session on every pod, read or not — so reference material an
// agent needs rarely lives in a lazily-loaded operator skill instead, and must not creep back here.
// The goldens cannot say this: `-update` would silently bless a return.
//
// This is also the sole guard on the tunnel prose once the golden matrix drops the autostart axis
// (every golden then carries CodeTunnelAutoStart's false zero value, so a block restored behind
// `{{ if .CodeTunnelAutoStart }}` renders nothing in every golden and the golden test stays green).
// It only bites because matrixCases() includes an autostart-TRUE context — that case must survive.
//
// `kc project` is deliberately NOT banned: the ## Tooling pointer (D187) names it, and `kc project`
// guidance now earns an eager slot as a pointer to lazily-loaded detail — the carve-out to the
// omission policy. Only the bulk reference material below (tunnel narration, the manual dump, the
// Trello boards) stays out.
func TestTrimmedReferenceMaterialAbsent(t *testing.T) {
	// Each entry: what moved out of the eager preamble, and the literals that would mark its return.
	banned := []struct {
		what     string
		literals []string
	}{
		// The tunnel: how the OPERATOR attaches steers the agent not at all. Gated on the retained
		// CodeTunnelAutoStart field, so both branches' prose is banned, not just the false one.
		{"tunnel narration (## Connectivity)", []string{
			"## Connectivity", "started automatically", "on demand", "VS Code tunnel",
		}},
		// The manual section slice 096 removed: its eager line aimed the agent at the 124 KB
		// llms-full.txt dump. The pointer is back as one line under ## Tooling
		// (TestManualPointerReplacesSkillPointer), aimed at the manual's own front page — so the
		// dump stays banned, and so does the homelab literal, which is what keeps the address fed
		// from the pod's KUBECODER_MANUAL_URL rather than hard-coded in the template.
		{"the eagerly-loaded manual dump", []string{
			"## The KubeCoder manual", "llms-full.txt", "llms.txt", "https://kubecoder.home/help/",
		}},
		// The two boards, their ids and card conventions -> the /trello-usage skill.
		{"Trello reference material", []string{
			"https://trello.com/b/ETTRJ8iW/triage", "https://trello.com/b/QNGUAXri/kanban",
			"6a3d835931a74096c886fdc7", // Triage board id
			"6a3d8360cc19c8b9736ae580", // Triage / Inbox list id
			"6a3d83955c77073033aeceb5", // Kanban board id
			"6a50a059aa1654aa56ba8399", // Kanban / Ready list id
			"6a3d994eff4dfbda3a8310a3", // green KubeCoder label (Triage)
			"6a3d994f49cec2c4b9b10a38", // green KubeCoder label (Kanban)
			"bare GitHub repo name", "Kanban ≤ 60 words", "Triage ≤ 200 words",
		}},
		// What one fleet call means -> that tool's own description, read before the call is made.
		{"fleet tools' per-call semantics", []string{
			"15 minutes by default", "clamped to 60", "`wait_ended: expired`",
			"rows are headlines", "include_setup_output",
		}},
		// Wait sizing -> the wait_ms and env_vars descriptions; the restart recipe -> the drive tools'
		// error text, read when the error is hit.
		{"fleet wait sizing and restart recipe", []string{
			"handed back at two minutes", "`CLAUDE_AUTO_BACKGROUND_TASKS`", "`worker-unreachable`",
			"`session-busy`", "resume=<conversation id>",
		}},
		// The file-editor brief -> that agent's own description, which the dispatcher sees in the
		// agent listing.
		{"the file-editor agent's brief", []string{
			"kubecoder:file-editor", "Multi-turn file edits", "## What you need to know about",
			"review the diff yourself", "Two jobs are theirs",
		}},
		// An instruction to delegate: the preamble reaches every session in the pod, a dispatched
		// role included, which does its work itself. Delegation prose is the operator's, injected
		// from the shared home into the top-level sessions it is meant for.
		{"an instruction to delegate", []string{
			"Delegating work", "Delegate jobs", "you orchestrate", "Exploration and reading",
			"Dispatching sub-agents is pre-authorized", "is pre-authorized: do not ask first",
			"a cost question", "smallest model that fits",
		}},
	}
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		for _, b := range banned {
			for _, lit := range b.literals {
				if strings.Contains(out, lit) {
					t.Errorf("%s is back in the eager preamble (%q rendered) (ctx %+v)", b.what, lit, ctx)
				}
			}
		}
	}
}

// matrixCases is the capability matrix the unconditional sections must survive: every GithubLevel,
// both tunnel modes, both sides of the kubeconfig conditional (entries projected / none), and both
// sides of the manual pointer's — baseCtx carries a stamped address, the bare contexts none.
//
// The CodeTunnelAutoStart: true case below is load-bearing beyond its own name: it is the ONLY
// autostart-true context left in the package once the goldens drop that axis, and thus the only
// thing that would catch tunnel prose restored behind `{{ if .CodeTunnelAutoStart }}` (see
// TestTrimmedReferenceMaterialAbsent). Do not drop it.
func matrixCases() []Context {
	return []Context{
		baseCtx(),
		{EnvId: "e", Cwd: "c", GithubLevel: "none"},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", CodeTunnelAutoStart: true},
		{EnvId: "e", Cwd: "c", GithubLevel: "none", Kubeconfigs: homelabKubeconfigs()},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", ImageBuilder: true},
		{EnvId: "e", Cwd: "c", GithubLevel: "rw", FleetAdmin: true},
	}
}

// TestImageBuilderGuidance covers the builder flag with Contains-style assertions rather than a
// golden per state.
//
// This preamble is what makes the `kaniko` command discoverable unprompted: the builder is in neither
// the toolchain catalog nor the services catalog, so `kc catalog` does not list it, and the one other
// surface that names it — `kc env describe` — is a command the agent may never run. That it teaches a
// capability here rather than through a catalog `instructions` field is a deliberate departure from
// the D147 split, on the operator's instruction.
func TestImageBuilderGuidance(t *testing.T) {
	on := render(t, Context{EnvId: "e", Cwd: "c", GithubLevel: "rw", ImageBuilder: true})
	for _, want := range []string{
		"**`kaniko`**",
		"--context",
		"--destination",
		// The two properties an agent gets wrong without being told: the builder mounts nothing of
		// this container, and builds are serialized.
		"mounts **nothing else**",
		"one at a time",
		".dockerignore",
	} {
		if !strings.Contains(on, want) {
			t.Errorf("image-builder guidance missing %q", want)
		}
	}
	// An environment without a builder must not be taught a command it cannot run.
	off := render(t, baseCtx())
	if strings.Contains(off, "kaniko") {
		t.Errorf("kaniko guidance rendered for an environment with no image builder")
	}
}

// TestFleetAccessSection covers the `fleetAdmin` block with Contains-style assertions rather than a
// golden per state (the image-builder shape).
//
// The section is what tells the agent its MCP tools reach every environment rather than this one:
// nothing else in the pod says so at the moment a session starts, and an agent that does not know
// its reach is fleet-wide names no environment on a call that needs one. `kc env describe` carries
// the same resolved fact on demand.
func TestFleetAccessSection(t *testing.T) {
	on := render(t, Context{EnvId: "e", Cwd: "c", GithubLevel: "rw", FleetAdmin: true})
	for _, want := range []string{
		"## KubeCoder fleet access",
		"**`fleetAdmin`**",
		"**whole fleet**",
		"name the environment you mean",
		// Two ways to make a timer, told apart: kc for this project, the adapter for any.
		"`kc timer` acts on this\nenvironment's own project alone",
		"`create_timer`",
		"name a `repo` and reach every project",
	} {
		if !strings.Contains(on, want) {
			t.Errorf("fleet access section missing %q", want)
		}
	}
	// An environment with no fleet reach is not told it has any — and gets no empty section header.
	off := render(t, baseCtx())
	for _, banned := range []string{"fleet", "Fleet"} {
		if strings.Contains(off, banned) {
			t.Errorf("fleet prose rendered for an environment without the capability (%q)", banned)
		}
	}
}

// TestFleetDriveGuidance covers the actionable half of the fleet section: what a granted agent must
// do differently, which nothing else in the pod tells it at the moment a session starts — ask for a
// wait instead of watching a pod through a sidecar's kubectl. What one call means — the wait levels
// and budget, how long to let it hold the turn, an expired wait, the reply shapes (D265) — is the
// tool descriptions', which an agent reads before it can make that call, and what to do when a
// drive call is refused under a restarting environment is that refusal's text;
// TestTrimmedReferenceMaterialAbsent keeps both from creeping back. The full condition list is the
// platform doc's (../../../docs/platform/fleet-admin.md); this is the eager half, and it stays short
// because every granted session pays for it on every turn.
func TestFleetDriveGuidance(t *testing.T) {
	on := render(t, Context{EnvId: "e", Cwd: "c", GithubLevel: "rw", FleetAdmin: true})
	for _, want := range []string{
		// The waits: ask for one, and where its semantics live.
		"never watch a pod from a sidecar",
		"`get_environment` take `wait`; its description has the levels",
	} {
		if !strings.Contains(on, want) {
			t.Errorf("fleet drive guidance missing %q", want)
		}
	}
	// The pre-D265 shapes are gone: no operation answers with the environment as it stands, and no
	// list carries a setup step's tail.
	for _, stale := range []string{"as it stands", "`outputTail`"} {
		if strings.Contains(on, stale) {
			t.Errorf("fleet drive guidance still teaches a replaced reply shape (%q)", stale)
		}
	}
	// The guidance is gated with the section it belongs to: an environment with no fleet reach is not
	// told how to drive one.
	off := render(t, baseCtx())
	for _, banned := range []string{"never watch a pod from a sidecar", "`get_environment`"} {
		if strings.Contains(off, banned) {
			t.Errorf("fleet drive guidance rendered without the capability (%q)", banned)
		}
	}
}

// TestCommitAndNotificationNote asserts what survives slice 096's trim of the Trello section: the
// commit strategy and the notification note, unconditionally. Both are UNPROMPTED behaviour — an
// agent must commit correctly and notify at the right moment without being asked — and a skill only
// loads when its description triggers, so these ~2 eager lines must not follow the board reference
// material into one. The notification note carries BOTH halves: the mechanism (the worker-hosted
// `notification` MCP tool) and the trigger rule; the mechanism alone is useless eagerly, since an
// agent that knows how but not when either never notifies or spams.
func TestCommitAndNotificationNote(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if !strings.Contains(out, "## Commits & notifications") {
			t.Errorf("commits/notifications header missing (ctx %+v)", ctx)
		}
		if !strings.Contains(out, "Do not create topic branches unless requested") {
			t.Errorf("commit strategy missing (ctx %+v)", ctx)
		}
		// A shared tree: commit by path, so another session's pathless commit cannot take staged
		// changes; and in a specs repo a swept-up change is never a problem.
		for _, want := range []string{
			"stage nothing until you commit",
			"`git commit -- <paths>`",
			"`git add <file> && git commit -- <paths>`",
			"In a specs repo, a change swept",
			"is never a problem",
			"leave the history",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("shared working tree tip missing %q (ctx %+v)", want, ctx)
			}
		}
		// The confirmation rule: Claude Code's own system prompt carries this sentence for some models
		// only, so the preamble is what gives it to every session.
		for _, want := range []string{
			"hard to reverse or outward-facing, confirm first unless\ndurably authorized",
			"explicitly told to proceed without asking",
			"approval in one context doesn't\nextend to the next.",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("confirm-first rule missing %q (ctx %+v)", want, ctx)
			}
		}
		// The mechanism: the worker-hosted MCP tool.
		if !strings.Contains(out, "`notification` MCP tool") {
			t.Errorf("notification MCP tool guidance missing (ctx %+v)", ctx)
		}
		// The trigger rule — dropping it drops it on the floor: it is not Trello content, so the
		// board skill will not carry it, and no other skill is in scope.
		for _, trigger := range []string{"over 10", "on completion or when", "let me know", "routine progress"} {
			if !strings.Contains(out, trigger) {
				t.Errorf("notification trigger rule %q missing (ctx %+v)", trigger, ctx)
			}
		}
		// HARD constraint: the host-only send_message script does not exist in an env pod and must
		// never be advertised in one.
		if strings.Contains(out, "send_message") {
			t.Errorf("send_message advertised (does not exist in an env pod) (ctx %+v)", ctx)
		}
	}
}

// TestWaitingOnWork holds the anti-polling rule, which is UNPROMPTED behaviour: an agent decides how
// to wait the moment it backgrounds a command or dispatches a sub-agent, long before any skill
// description could trigger. This section is also the ONE copy — the four near-identical
// restatements it replaced (the run-slice and plan-slice skills, the test-agent's rule 7, the
// slice-test-plan's waiting-mechanics paragraph) were deleted in its favour, and none of them
// covered sub-agents. The goldens cannot say that: `-update` would silently bless a deletion.
//
// Both halves are asserted, because the second is what makes the first safe. A ban on polling with
// no legitimate wait named leaves the agent to improvise one — which is how the pgrep spin got
// written in the first place.
//
// The hang clause is asserted on its own. The rule holds headless exactly as it holds
// interactively — 71 background commands completed inside headless sessions across the
// KubeCoder slice corpus and every one re-invoked the model — but it presumes the command
// exits. AIWorkflow slice 192's reviewer backgrounded a mutation run that never did (its output
// file was still empty three minutes in), ended its turn on this section's word, and the run
// loop waited out its 3600 s cap: the hang was the defect, and an outer `timeout(1)` is what
// turns a hang into the exit the notification needs.
func TestWaitingOnWork(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if !strings.Contains(out, "## Waiting on work") {
			t.Errorf("waiting-on-work header missing (ctx %+v)", ctx)
		}
		// The rule, over BOTH kinds of work that report back: the notification is the wait,
		// headless as much as interactive.
		for _, want := range []string{
			"run_in_background: true",
			"dispatched sub-agent",
			"that notification *is* the wait",
			"in a headless session\nexactly as in an interactive one",
			"Never tail its log",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("anti-polling rule missing %q (ctx %+v)", want, ctx)
			}
		}
		// The one way the notification never comes: the command never exits.
		for _, want := range []string{
			"never exits never reports back",
			"`timeout(1)`",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("hang clause missing %q (ctx %+v)", want, ctx)
			}
		}
		// The hand-waited case: without it the ban stands alone and the agent invents a waiter.
		for _, want := range []string{"a purpose-built waiter", "kill -0 <pid>"} {
			if !strings.Contains(out, want) {
				t.Errorf("hand-waiting guidance missing %q (ctx %+v)", want, ctx)
			}
		}
		// The failure mode that earned the rule.
		if !strings.Contains(out, "pgrep -f") {
			t.Errorf("pgrep self-match warning missing (ctx %+v)", ctx)
		}
		// Its killing twin: the match reaches every session's Bash calls, and the pid is the way out.
		for _, want := range []string{
			"`pkill -f` also kills every Bash call whose command line holds the pattern",
			"those of other sessions in the pod",
			"by the pid you saved when you started it, or with `timeout(1)`",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("pkill warning missing %q (ctx %+v)", want, ctx)
			}
		}
		// The reminder Claude Code adds after a slow command, quoted so a session knows it: it
		// shortens no wait and changes no test run.
		for _, want := range []string{
			"A reminder to hurry never shortens a wait.",
			"make slow commands finish sooner.",
			"every return reads the whole conversation again",
			"when a wait runs out, wait again at that length",
			"run them as the project's docs say",
			"write no\nstatus text between waits",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("hurry-reminder rule missing %q (ctx %+v)", want, ctx)
			}
		}
		// The reader the first paragraph does not fit: a sub-agent's ended turn is its report.
		for _, want := range []string{
			"A sub-agent waits in the foreground.",
			"Its ended turn is its report",
			"the WAITING nudge never reaches it",
			"in the foreground under `timeout(1)`",
			"the Bash tool's cap on one call",
		} {
			if !strings.Contains(out, want) {
				t.Errorf("sub-agent foreground rule missing %q (ctx %+v)", want, ctx)
			}
		}
	}
}

// TestGoldenByteEqual asserts the Go render is byte-stable across the GithubLevel axis and across
// both sides of the kubeconfig conditional. The Go worker owns the render; the two GithubLevel
// goldens carry the homelab's three projected entries, and claude_md_nokube.golden is the
// zero-entry render — the deployment that declares no kubeconfig at all, which is the controller's
// own default. It is a case of its own, not a variant of the populated one: it is the only golden
// in which the mechanism prose must be absent along with the file list.
//
// Neither CodeTunnelAutoStart nor the old {instr,noinstr} axis is enumerated here. No template reads
// CodeTunnelAutoStart (slice 096 cut the tunnel prose), and the "what this environment can do" region
// the instruction fields drove was removed (slice 089/121) — those fields now feed `kc env describe`
// (D186), not the preamble, so the render no longer varies on them. Enumerating either axis would
// only produce byte-identical golden PAIRS whose names assert a distinction the render does not make.
// The coverage those axes carried moves to TestTrimmedReferenceMaterialAbsent (the trimmed prose
// stays gone over an autostart-true context) and TestToolingSection (the block's fixed command lines
// render in every case). The manual pointer is not an axis here either: all three goldens carry a stamped
// address, and the unstamped render — an absence a golden cannot express — is byte-checked in
// TestManualPointerReplacesSkillPointer.
func TestGoldenByteEqual(t *testing.T) {
	cases := []struct {
		name string
		ctx  Context
	}{
		{"claude_md_rw.golden", Context{
			EnvId: "pvginkel-designassistant-a3efb1", Cwd: "DesignAssistant",
			GithubLevel: "rw", Kubeconfigs: homelabKubeconfigs(), ManualURL: testManualURL,
		}},
		{"claude_md_none.golden", Context{
			EnvId: "pvginkel-designassistant-a3efb1", Cwd: "DesignAssistant",
			GithubLevel: "none", Kubeconfigs: homelabKubeconfigs(), ManualURL: testManualURL,
		}},
		{"claude_md_nokube.golden", Context{
			EnvId: "pvginkel-designassistant-a3efb1", Cwd: "DesignAssistant",
			GithubLevel: "rw", ManualURL: testManualURL,
		}},
	}
	for _, tc := range cases {
		got := render(t, tc.ctx)
		if *update {
			if err := os.WriteFile(filepath.Join("testdata", tc.name), []byte(got), 0o644); err != nil {
				t.Fatalf("write golden %s: %v", tc.name, err)
			}
			continue
		}
		want, err := os.ReadFile(filepath.Join("testdata", tc.name))
		if err != nil {
			t.Fatalf("read golden %s: %v", tc.name, err)
		}
		if got != string(want) {
			t.Errorf("%s not byte-equal:\n--- got ---\n%q\n--- want ---\n%q", tc.name, got, string(want))
		}
	}
}

// TestKubeconfigEntriesRendered pins the shape of the kubeconfig paragraph: one bullet per
// projected entry, in projection order, each carrying that entry's description verbatim, wrapped by
// kubectl's mechanism prose. The worker is told which files exist and what they hold (D003) — it
// neither stats ~/.kube nor knows a file name of its own.
func TestKubeconfigEntriesRendered(t *testing.T) {
	entries := homelabKubeconfigs()
	section := kubeSection(t, render(t, baseCtx()))

	at := -1
	for _, entry := range entries {
		bullet := "- `~/.kube/" + entry.File + "` — " + entry.Description
		i := strings.Index(section, bullet)
		if i < 0 {
			t.Fatalf("bullet for %q missing or description not verbatim; section:\n%s", entry.File, section)
		}
		if i < at {
			t.Errorf("entry %q rendered out of projection order", entry.File)
		}
		at = i
	}
	for _, want := range []string{
		"mounted under `~/.kube`, identically in this container and in every\ntool container",
		"`~/.kube/config` is the **default** kubeconfig, read when no `--kubeconfig` flag is passed.",
		"is **not** merged into `KUBECONFIG` and is used only by passing\n`--kubeconfig` explicitly.",
	} {
		if !strings.Contains(section, want) {
			t.Errorf("mechanism prose missing %q", want)
		}
	}
}

// TestKubeconfigDefaultOnlyWhereDeclared covers both branches of the default-file sentence.
// `config` is kubectl's default file name, but only a deployment that declared an entry by that
// name has a default at all: the homelab does, and an env whose files are named otherwise must not
// be told its default is a file its pod does not carry (D217). The second render is that
// deployment; what it gets instead is true of the files it does have.
func TestKubeconfigDefaultOnlyWhereDeclared(t *testing.T) {
	declared := kubeSection(t, render(t, baseCtx()))
	if !strings.Contains(declared, "`~/.kube/config` is the **default** kubeconfig") {
		t.Errorf("default-file sentence missing where an entry named `config` was declared:\n%s", declared)
	}
	if strings.Contains(declared, "No file here is the **default**") {
		t.Errorf("both branches rendered:\n%s", declared)
	}

	ctx := baseCtx()
	ctx.Kubeconfigs = []Kubeconfig{
		{File: "alpha", Description: "the only file."},
		{File: "beta", Description: "the other one."},
	}
	section := kubeSection(t, render(t, ctx))
	if strings.Contains(section, "`~/.kube/config`") {
		t.Errorf("a deployment that declared no file named `config` is told one is its default:\n%s", section)
	}
	for _, want := range []string{
		"- `~/.kube/alpha` — the only file.",
		"- `~/.kube/beta` — the other one.",
		"No file here is the **default** kubeconfig: none is merged into `KUBECONFIG`, so each is used\nonly by passing `--kubeconfig` explicitly.",
	} {
		if !strings.Contains(section, want) {
			t.Errorf("paragraph not true of the files this deployment has, missing %q:\n%s", want, section)
		}
	}
}

// TestKubeconfigNoneOmitsParagraph covers the zero-entry render — a deployment declaring no
// kubeconfig, which is the controller's own default. The whole paragraph goes, mechanism sentences
// included: telling an env that `~/.kube/config` is its default kubeconfig would assert a file the
// deployment never configured (D217). The KUBECODER_ENVIRONMENT_ID sentence is all that is left.
func TestKubeconfigNoneOmitsParagraph(t *testing.T) {
	ctx := baseCtx()
	ctx.Kubeconfigs = nil
	section := kubeSection(t, render(t, ctx))

	if !strings.Contains(section, "**`KUBECODER_ENVIRONMENT_ID`**") {
		t.Errorf("env-var sentence missing from an env with no projected kubeconfig")
	}
	for _, banned := range []string{
		"~/.kube", "--kubeconfig", "KUBECONFIG", "kubeconfig",
	} {
		if strings.Contains(section, banned) {
			t.Errorf("zero-entry section asserts %q; section:\n%s", banned, section)
		}
	}
}

// TestKubeconfigSectionAssertsNoClusterOfItsOwn is the D217 line this section draws: everything
// cluster-specific — contexts, namespaces, which file is elevated for what — is the deployment's
// description, so a render against an entry set that names none of the homelab's clusters carries
// none of them. The goldens cannot say this: `-update` would bless a hard-coded cluster's return.
func TestKubeconfigSectionAssertsNoClusterOfItsOwn(t *testing.T) {
	ctx := baseCtx()
	ctx.Kubeconfigs = []Kubeconfig{{File: "alpha", Description: "the only file."}}
	section := kubeSection(t, render(t, ctx))

	for _, banned := range []string{
		"`dev`", "`prd`", "development", "elevated", "read-only",
		"config-dev-write", "config-prd-write", "cluster",
	} {
		if strings.Contains(section, banned) {
			t.Errorf("template asserts %q of its own; section:\n%s", banned, section)
		}
	}
}

// TestNoToolchainNamedInShippedPreamble states the intent of the D217 sweep
// (docs/conventions/toolchain-scope.md): this text renders into EVERY environment, whatever that
// environment declares, so it names no toolchain. `cexec <name> …` asserts both that a toolchain
// called <name> exists and that it carries that command, and is false wherever it is not declared —
// which is why every cexec sample here targets a placeholder. The goldens cannot say this: `-update`
// would silently bless a return.
//
// The Kubernetes-access section is the kubeconfig inventory and nothing else: what an environment's
// kube tooling is comes from `kc env describe` (D147), and `cexec` is documented once, under
// `## Tooling`.
//
// A command on PATH is the same class of claim as a toolchain: it comes from images the deployment
// configures. track_build.py ships in the local-home image the image repo builds, which KubeCoder
// does not own, so the preamble asserts nothing about it — a deployment that does not add it would
// otherwise be told it has a tool its pods do not carry.
func TestNoToolchainNamedInShippedPreamble(t *testing.T) {
	for _, ctx := range matrixCases() {
		out := render(t, ctx)
		if strings.Contains(out, "track_build.py") {
			t.Errorf("the preamble asserts a tool KubeCoder does not ship (ctx %+v)", ctx)
		}
		for i := 0; ; {
			at := strings.Index(out[i:], "cexec ")
			if at < 0 {
				break
			}
			at += i
			arg := at + len("cexec ")
			i = arg
			if arg >= len(out) || out[arg] != '<' {
				t.Errorf("cexec sample names a toolchain, near %q (ctx %+v)",
					out[max(0, at-40):min(len(out), arg+40)], ctx)
			}
		}
		start := strings.Index(out, "## Kubernetes access")
		if start < 0 {
			t.Fatalf("Kubernetes access header missing (ctx %+v)", ctx)
		}
		section := out[start:]
		if next := strings.Index(section[1:], "\n## "); next >= 0 {
			section = section[:next+1]
		}
		for _, banned := range []string{"cexec", "toolchain"} {
			if strings.Contains(section, banned) {
				t.Errorf("## Kubernetes access carries %q; it teaches the kubeconfig inventory alone (ctx %+v)",
					banned, ctx)
			}
		}
	}
}

// TestEnvIdEnvVarDocumented asserts the render documents the KUBECODER_ENVIRONMENT_ID env
// var (#53) carrying this environment's id, on the kubeconfig discovery surface.
func TestEnvIdEnvVarDocumented(t *testing.T) {
	out := render(t, baseCtx())
	idx := strings.Index(out, "KUBECODER_ENVIRONMENT_ID")
	if idx < 0 {
		t.Fatalf("KUBECODER_ENVIRONMENT_ID env var not documented")
	}
	if !strings.Contains(out[idx:], "pvginkel-designassistant-a3efb1") {
		t.Errorf("env id value missing from env-var documentation")
	}
}
