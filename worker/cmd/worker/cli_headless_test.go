package main

import (
	"slices"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sessioncli"
)

// TestSessionDriveSubcommandsRegistered: the five headless-drive verbs register under `kc session`
// (flat, no `headless <verb>` nesting; no run/response/log commands).
func TestSessionDriveSubcommandsRegistered(t *testing.T) {
	session := findCmd(t, newRootCmd(), "session")
	got := map[string]bool{}
	for _, c := range session.Commands() {
		got[c.Name()] = true
	}
	for _, want := range []string{"create-headless", "send", "interrupt", "status", "end"} {
		if !got[want] {
			t.Errorf("session subcommand %q missing; have %v", want, names(session.Commands()))
		}
	}
	for _, gone := range []string{"run", "response", "log", "headless"} {
		if got[gone] {
			t.Errorf("session subcommand %q must NOT exist (no run/response/log commands, no headless nesting)", gone)
		}
	}
}

// TestCreateHeadlessFlags: the five CT-14 create knobs are first-class, and the round-1 --effort was
// renamed --reasoning-effort.
func TestCreateHeadlessFlags(t *testing.T) {
	cmd := findCmd(t, findCmd(t, newRootCmd(), "session"), "create-headless")
	for _, flag := range []string{"cwd", "resume", "agent", "model", "reasoning-effort"} {
		if cmd.Flags().Lookup(flag) == nil {
			t.Errorf("create-headless must carry --%s", flag)
		}
	}
	if cmd.Flags().Lookup("effort") != nil {
		t.Error("create-headless must NOT carry --effort (renamed to --reasoning-effort, CT-14)")
	}
}

// TestSendFlags: send carries --prompt-file/--response-file/-v and no others load-bearing.
func TestSendFlags(t *testing.T) {
	cmd := findCmd(t, findCmd(t, newRootCmd(), "session"), "send")
	for _, flag := range []string{"prompt-file", "response-file", "verbose"} {
		if cmd.Flags().Lookup(flag) == nil {
			t.Errorf("send must carry --%s", flag)
		}
	}
}

// TestCreateHeadlessRoutesSeam: `session create-headless --agent X --model Y` threads the changed
// flags into the request and surfaces the seam's code.
func TestCreateHeadlessRoutesSeam(t *testing.T) {
	orig := createHeadlessSession
	t.Cleanup(func() { createHeadlessSession = orig })
	var gotReq contracts.HeadlessCreateRequest
	createHeadlessSession = func(_ sessioncli.DriveDeps, req contracts.HeadlessCreateRequest) int {
		gotReq = req
		return 7
	}

	code, _, _ := runCLI(t, []string{"session", "create-headless", "--agent", "reviewer", "--model", "opus"})
	if code != 7 {
		t.Fatalf("create-headless exit = %d, want the seam's 7", code)
	}
	if gotReq.Agent == nil || *gotReq.Agent != "reviewer" {
		t.Errorf("req.Agent = %v, want reviewer (threaded from the flag)", gotReq.Agent)
	}
	if gotReq.Model == nil || *gotReq.Model != "opus" {
		t.Errorf("req.Model = %v, want opus", gotReq.Model)
	}
	// An unset flag stays nil (the worker falls back to the env default).
	if gotReq.Resume != nil {
		t.Errorf("req.Resume = %v, want nil (flag not set)", gotReq.Resume)
	}
	// No -e/--env supplied → the env pass-through list stays empty.
	if gotReq.Env != nil {
		t.Errorf("req.Env = %v, want nil (no -e/--env supplied)", gotReq.Env)
	}
	// None of the claude flag knobs supplied → each stays at its zero. For the two --disable/--strict
	// flags that zero emits nothing; for --enable-cross-session-messaging the zero is the protection
	// ON, so the worker emits the refusal settings for a create that carries no opinion.
	if gotReq.DisableSlashCommands {
		t.Error("req.DisableSlashCommands = true, want false (flag not set)")
	}
	if gotReq.EnableCrossSessionMessaging {
		t.Error("req.EnableCrossSessionMessaging = true, want false (flag not set: inbound stays refused)")
	}
	if gotReq.StrictMcpConfig {
		t.Error("req.StrictMcpConfig = true, want false (flag not set)")
	}
	if gotReq.McpConfig != nil {
		t.Errorf("req.McpConfig = %v, want nil (no --mcp-config supplied)", gotReq.McpConfig)
	}
}

// TestCreateHeadlessEnvFlag: -e/--env exists as a repeatable StringArray (NOT StringSlice, so a VALUE
// is never comma-split).
func TestCreateHeadlessEnvFlag(t *testing.T) {
	cmd := findCmd(t, findCmd(t, newRootCmd(), "session"), "create-headless")
	f := cmd.Flags().Lookup("env")
	if f == nil {
		t.Fatal("create-headless must carry --env")
	}
	if f.Shorthand != "e" {
		t.Errorf("--env shorthand = %q, want e", f.Shorthand)
	}
	if f.Value.Type() != "stringArray" {
		t.Errorf("--env value type = %q, want stringArray (StringArray, no comma split)", f.Value.Type())
	}
}

// TestCreateHeadlessEnvThreads: repeated -e/--env values thread into req.Env in order, and a value
// containing `,` and `=` is NOT split (StringArray), and an empty VALUE (`NAME=`) is accepted.
func TestCreateHeadlessEnvThreads(t *testing.T) {
	orig := createHeadlessSession
	t.Cleanup(func() { createHeadlessSession = orig })
	var gotReq contracts.HeadlessCreateRequest
	createHeadlessSession = func(_ sessioncli.DriveDeps, req contracts.HeadlessCreateRequest) int {
		gotReq = req
		return 0
	}

	code, _, _ := runCLI(t, []string{
		"session", "create-headless",
		"-e", "FOO=bar",
		"--env", "LIST=a,b=c",
		"-e", "EMPTY=",
	})
	if code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{"FOO=bar", "LIST=a,b=c", "EMPTY="}
	if len(gotReq.Env) != len(want) {
		t.Fatalf("req.Env = %v, want %v (StringArray, in order, no comma split)", gotReq.Env, want)
	}
	for i := range want {
		if gotReq.Env[i] != want[i] {
			t.Errorf("req.Env[%d] = %q, want %q", i, gotReq.Env[i], want[i])
		}
	}
}

// TestCreateHeadlessClaudeFlagKnobs: the claude flag knobs are first-class — four plain bools
// (absent is false, so no shorthand and no presence gymnastics) and a repeatable StringArray whose
// VALUE may be inline JSON and so is never comma-split.
func TestCreateHeadlessClaudeFlagKnobs(t *testing.T) {
	cmd := findCmd(t, findCmd(t, newRootCmd(), "session"), "create-headless")
	for _, tc := range []struct{ name, typ string }{
		{"disable-slash-commands", "bool"},
		{"strict-mcp-config", "bool"},
		{"enable-cross-session-messaging", "bool"},
		{"mcp-config", "stringArray"},
		{"disable-fleet-admin", "bool"},
		{"sandbox", "bool"},
		{"sandbox-writable-dir", "stringArray"},
		{"sandbox-ro-cwd", "bool"},
	} {
		f := cmd.Flags().Lookup(tc.name)
		if f == nil {
			t.Errorf("create-headless must carry --%s", tc.name)
			continue
		}
		if f.Value.Type() != tc.typ {
			t.Errorf("--%s value type = %q, want %q", tc.name, f.Value.Type(), tc.typ)
		}
	}
	// Scope guard (R3): neither flag the slice deliberately left out.
	for _, gone := range []string{"bare", "disallowedTools"} {
		if cmd.Flags().Lookup(gone) != nil {
			t.Errorf("create-headless must NOT carry --%s", gone)
		}
	}
}

// TestCreateHeadlessClaudeFlagKnobsThread: the flags thread verbatim into the request body — all
// six bools true, and repeated --mcp-config and --sandbox-writable-dir values in order, duplicates
// kept, a value carrying `,` and `=` unsplit. Nothing here is validated: a path and inline JSON are
// both legal, and claude judges the value; the worker judges a writable dir.
func TestCreateHeadlessClaudeFlagKnobsThread(t *testing.T) {
	orig := createHeadlessSession
	t.Cleanup(func() { createHeadlessSession = orig })
	var gotReq contracts.HeadlessCreateRequest
	createHeadlessSession = func(_ sessioncli.DriveDeps, req contracts.HeadlessCreateRequest) int {
		gotReq = req
		return 0
	}

	inline := `{"mcpServers":{"a":{"command":"x","args":["--p=1,2"]}}}`
	code, _, _ := runCLI(t, []string{
		"session", "create-headless",
		"--disable-slash-commands",
		"--strict-mcp-config",
		"--enable-cross-session-messaging",
		"--disable-fleet-admin",
		"--sandbox",
		"--sandbox-ro-cwd",
		"--mcp-config", ".mcp.json",
		"--mcp-config", inline,
		"--mcp-config", ".mcp.json",
		"--sandbox-writable-dir", "/work/a,b",
		"--sandbox-writable-dir", "relative",
		"--sandbox-writable-dir", "/work/a,b",
	})
	if code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !gotReq.DisableSlashCommands {
		t.Error("req.DisableSlashCommands = false, want true")
	}
	if !gotReq.StrictMcpConfig {
		t.Error("req.StrictMcpConfig = false, want true")
	}
	if !gotReq.EnableCrossSessionMessaging {
		t.Error("req.EnableCrossSessionMessaging = false, want true")
	}
	if !gotReq.DisableFleetAdmin {
		t.Error("req.DisableFleetAdmin = false, want true")
	}
	if !gotReq.Sandbox || !gotReq.SandboxReadOnlyCwd {
		t.Errorf("req.Sandbox, req.SandboxReadOnlyCwd = %v, %v; want true, true", gotReq.Sandbox, gotReq.SandboxReadOnlyCwd)
	}
	if want := []string{"/work/a,b", "relative", "/work/a,b"}; !slices.Equal(gotReq.SandboxWritableDirs, want) {
		t.Errorf("req.SandboxWritableDirs = %v, want %v (StringArray, in order, duplicates kept)", gotReq.SandboxWritableDirs, want)
	}
	want := []string{".mcp.json", inline, ".mcp.json"}
	if len(gotReq.McpConfig) != len(want) {
		t.Fatalf("req.McpConfig = %v, want %v (StringArray, in order, duplicates kept)", gotReq.McpConfig, want)
	}
	for i := range want {
		if gotReq.McpConfig[i] != want[i] {
			t.Errorf("req.McpConfig[%d] = %q, want %q", i, gotReq.McpConfig[i], want[i])
		}
	}
}

// TestCreateHeadlessBooleanKnobsMapIndependently proves each boolean flag fills its OWN request
// field. The thread test passes all four on one invocation, where a swapped read of the flag names
// is invisible — `--disable-slash-commands` alone would then spawn `--strict-mcp-config`, which with
// no --mcp-config alongside it strips every MCP server from the session, or would silently open the
// session to inbound peer turns or strip its fleet tools, or box it under the wrong scope.
func TestCreateHeadlessBooleanKnobsMapIndependently(t *testing.T) {
	type knobs struct{ disable, strict, enable, noFleet, sandbox, roCwd bool }
	for _, tc := range []struct {
		flag string
		want knobs
	}{
		{"--disable-slash-commands", knobs{disable: true}},
		{"--strict-mcp-config", knobs{strict: true}},
		{"--enable-cross-session-messaging", knobs{enable: true}},
		{"--disable-fleet-admin", knobs{noFleet: true}},
		{"--sandbox", knobs{sandbox: true}},
		{"--sandbox-ro-cwd", knobs{roCwd: true}},
	} {
		t.Run(tc.flag, func(t *testing.T) {
			orig := createHeadlessSession
			t.Cleanup(func() { createHeadlessSession = orig })
			var gotReq contracts.HeadlessCreateRequest
			createHeadlessSession = func(_ sessioncli.DriveDeps, req contracts.HeadlessCreateRequest) int {
				gotReq = req
				return 0
			}

			code, _, _ := runCLI(t, []string{"session", "create-headless", tc.flag})
			if code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			got := knobs{gotReq.DisableSlashCommands, gotReq.StrictMcpConfig, gotReq.EnableCrossSessionMessaging,
				gotReq.DisableFleetAdmin, gotReq.Sandbox, gotReq.SandboxReadOnlyCwd}
			if got != tc.want {
				t.Errorf("%s → {disableSlashCommands strictMcpConfig enableCrossSessionMessaging disableFleetAdmin sandbox sandboxReadOnlyCwd} = %+v, want %+v",
					tc.flag, got, tc.want)
			}
			if gotReq.SandboxWritableDirs != nil {
				t.Errorf("%s → sandboxWritableDirs = %v, want none", tc.flag, gotReq.SandboxWritableDirs)
			}
		})
	}
}

// envTokenError's two refusal reasons, verbatim. Each -e test asserts its own rule's reason and the
// absence of the other, so a build that swaps them — a reserved NAME refused as malformed, or the
// reverse — fails here instead of passing on the echoed token alone.
const (
	malformedEnvReason = "want NAME=VALUE with a non-empty NAME"
	reservedEnvReason  = "NAME must not begin with KUBECODER_ (reserved for the environment's own variables)"
)

// TestCreateHeadlessMalformedEnvExitsTwo: a token with no `=` or an empty NAME is a usage error → exit
// 2 raised in the CLI layer carrying the malformed reason (not the reserved-NAME one), and the create
// seam is NEVER invoked (rejected before any request). It is the COMMAND's own message: RunE exits
// through the seam and returns nil, so cobra appends no usage block to it (slice 081 — this must stay
// true now that SilenceUsage is gone).
func TestCreateHeadlessMalformedEnvExitsTwo(t *testing.T) {
	orig := createHeadlessSession
	t.Cleanup(func() { createHeadlessSession = orig })
	calls := 0
	createHeadlessSession = func(sessioncli.DriveDeps, contracts.HeadlessCreateRequest) int { calls++; return 0 }

	for _, bad := range []string{"NOEQUALS", "=noname"} {
		code, stdout, stderr := runCLI(t, []string{"session", "create-headless", "-e", bad})
		if code != 2 {
			t.Errorf("-e %q exit = %d, want 2 (usage error)", bad, code)
		}
		if !strings.Contains(stderr, "invalid --env") || !strings.Contains(stderr, malformedEnvReason) {
			t.Errorf("-e %q stderr = %q, want an 'invalid --env' usage line reading %q", bad, stderr, malformedEnvReason)
		}
		if strings.Contains(stderr, reservedEnvReason) {
			t.Errorf("-e %q stderr = %q, but a malformed token must not be refused as a reserved NAME", bad, stderr)
		}
		if strings.Contains(stdout, "Usage:") {
			t.Errorf("-e %q gained a usage block — the command reports itself and returns nil; got:\n%s", bad, stdout)
		}
	}
	if calls != 0 {
		t.Errorf("create seam invoked %d times on a malformed -e token, want 0", calls)
	}
}

// TestCreateHeadlessReservedEnvExitsTwo: a -e/--env NAME beginning with KUBECODER_ is a usage error →
// exit 2 raised in the CLI layer naming the offending token and the reserved-NAME reason (not the
// malformed one), with the create seam NEVER invoked (no request, no network). The whole prefix is
// refused, not just KUBECODER_SESSION_NAME; a NAME that merely contains or extends the word still
// passes through to the request.
func TestCreateHeadlessReservedEnvExitsTwo(t *testing.T) {
	orig := createHeadlessSession
	t.Cleanup(func() { createHeadlessSession = orig })
	var gotReq contracts.HeadlessCreateRequest
	calls := 0
	createHeadlessSession = func(_ sessioncli.DriveDeps, req contracts.HeadlessCreateRequest) int {
		calls++
		gotReq = req
		return 0
	}

	reserved := []string{
		"KUBECODER_SESSION_NAME=other",
		"KUBECODER_ENV_TOKEN=stolen",
		"KUBECODER_CONTROL_TOKEN=stolen",
		"KUBECODER_CONTROLLER_URL=http://elsewhere",
		"KUBECODER_=x",
	}
	for _, bad := range reserved {
		code, stdout, stderr := runCLI(t, []string{"session", "create-headless", "-e", "FOO=bar", "-e", bad})
		if code != 2 {
			t.Errorf("-e %q exit = %d, want 2 (usage error)", bad, code)
		}
		if !strings.Contains(stderr, bad) || !strings.Contains(stderr, reservedEnvReason) {
			t.Errorf("-e %q stderr = %q, want the offending token and the reason %q", bad, stderr, reservedEnvReason)
		}
		if strings.Contains(stderr, malformedEnvReason) {
			t.Errorf("-e %q stderr = %q, but a well-formed reserved NAME must not be refused as malformed", bad, stderr)
		}
		if strings.Contains(stdout, "Usage:") {
			t.Errorf("-e %q gained a usage block — the command reports itself and returns nil; got:\n%s", bad, stdout)
		}
	}
	if calls != 0 {
		t.Errorf("create seam invoked %d times on a KUBECODER_-prefixed token, want 0", calls)
	}

	code, _, _ := runCLI(t, []string{"session", "create-headless", "-e", "KUBECODERISH=fine", "-e", "MY_KUBECODER_VAR=fine"})
	if code != 0 {
		t.Fatalf("exit = %d, want 0 (neither NAME begins with KUBECODER_)", code)
	}
	want := []string{"KUBECODERISH=fine", "MY_KUBECODER_VAR=fine"}
	if len(gotReq.Env) != len(want) {
		t.Fatalf("req.Env = %v, want %v (ordinary NAMEs pass through untouched)", gotReq.Env, want)
	}
	for i := range want {
		if gotReq.Env[i] != want[i] {
			t.Errorf("req.Env[%d] = %q, want %q", i, gotReq.Env[i], want[i])
		}
	}
}

// TestSendRoutesSeam: `session send claude` passes the name + flags to the seam and surfaces its code.
func TestSendRoutesSeam(t *testing.T) {
	orig := sendSession
	t.Cleanup(func() { sendSession = orig })
	var gotName, gotPrompt, gotResp string
	var gotVerbose bool
	sendSession = func(_ sessioncli.DriveDeps, name, promptFile, responseFile string, verbose bool) int {
		gotName, gotPrompt, gotResp, gotVerbose = name, promptFile, responseFile, verbose
		return 3
	}

	code, _, _ := runCLI(t, []string{"session", "send", "claude", "--prompt-file", "/p", "-v"})
	if code != 3 {
		t.Fatalf("send exit = %d, want the seam's 3", code)
	}
	if gotName != "claude" || gotPrompt != "/p" || gotResp != "" || !gotVerbose {
		t.Errorf("send seam got (%q,%q,%q,%v), want (claude,/p,\"\",true)", gotName, gotPrompt, gotResp, gotVerbose)
	}
}

// TestSendWrongArgsExitsTwo: `session send` with no name is a usage error (ExactArgs(1)) → exit 2, and
// the seam is not invoked.
func TestSendWrongArgsExitsTwo(t *testing.T) {
	orig := sendSession
	t.Cleanup(func() { sendSession = orig })
	calls := 0
	sendSession = func(sessioncli.DriveDeps, string, string, string, bool) int { calls++; return 0 }

	code, _, _ := runCLI(t, []string{"session", "send"})
	if code != 2 {
		t.Fatalf("session send (no name) exit = %d, want 2 (usage error)", code)
	}
	if calls != 0 {
		t.Errorf("send seam invoked %d times on a wrong-arg-count call, want 0", calls)
	}
}

// TestStatusRoutesJSON: --output=json flips the seam's jsonOutput; the default is human-readable.
func TestStatusRoutesJSON(t *testing.T) {
	orig := statusSession
	t.Cleanup(func() { statusSession = orig })
	var gotName string
	var gotJSON bool
	statusSession = func(_ sessioncli.DriveDeps, name string, jsonOut bool) int {
		gotName, gotJSON = name, jsonOut
		return 0
	}

	runCLI(t, []string{"session", "status", "claude", "--output=json"})
	if gotName != "claude" || !gotJSON {
		t.Errorf("status seam got (%q,%v), want (claude,true)", gotName, gotJSON)
	}

	gotJSON = false
	runCLI(t, []string{"session", "status", "claude"})
	if gotJSON {
		t.Error("status without --output must pass jsonOutput=false")
	}
}

// TestInterruptRoutesSeam: `session interrupt claude` passes the name; a missing name is exit 2.
func TestInterruptRoutesSeam(t *testing.T) {
	orig := interruptSession
	t.Cleanup(func() { interruptSession = orig })
	var gotName string
	interruptSession = func(_ sessioncli.DriveDeps, name string) int { gotName = name; return 4 }

	code, _, _ := runCLI(t, []string{"session", "interrupt", "claude"})
	if code != 4 || gotName != "claude" {
		t.Fatalf("interrupt got (code=%d,name=%q), want (4,claude)", code, gotName)
	}

	if code, _, _ := runCLI(t, []string{"session", "interrupt"}); code != 2 {
		t.Errorf("session interrupt (no name) exit = %d, want 2", code)
	}
}

// TestEndRoutesSeam: `session end claude` passes the name; a missing name is exit 2.
func TestEndRoutesSeam(t *testing.T) {
	orig := endSession
	t.Cleanup(func() { endSession = orig })
	var gotName string
	endSession = func(_ sessioncli.DriveDeps, name string) int { gotName = name; return 0 }

	runCLI(t, []string{"session", "end", "claude"})
	if gotName != "claude" {
		t.Errorf("end seam name = %q, want claude", gotName)
	}

	if code, _, _ := runCLI(t, []string{"session", "end"}); code != 2 {
		t.Errorf("session end (no name) exit = %d, want 2", code)
	}
}
