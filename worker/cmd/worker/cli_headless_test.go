package main

import (
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/sessioncli"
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

// TestCreateHeadlessFlags: the five create knobs are first-class, and the round-1 --effort was renamed
// --reasoning-effort (CT-14).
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
