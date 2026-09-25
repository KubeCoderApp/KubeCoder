package server_test

import (
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/drive"
	"github.com/pvginkel/KubeCoder/worker/internal/headless"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
	"github.com/pvginkel/KubeCoder/worker/internal/session"
)

// inboxPid is the pid the stub launcher reports for the interactive session's pane.
const inboxPid = 4242

// inboxLauncher is the tmux side of the manager for the inbox route: only the pane read is live —
// "claude" has a pane with inboxPid, every other name has none. Nothing is launched.
type inboxLauncher struct{}

func (inboxLauncher) LaunchSession(string, string, string, session.Nudge) error { return nil }
func (inboxLauncher) SpawnSession(string, string, string) error                 { return nil }
func (inboxLauncher) AwaitSurvival(string) bool                                 { return true }
func (inboxLauncher) TmuxAlive(name string) bool                                { return name == "claude" }
func (inboxLauncher) TmuxAttached(string) bool                                  { return false }
func (inboxLauncher) TmuxPanePid(name string) (int, error) {
	if name != "claude" {
		return 0, errors.New("can't find session: " + name)
	}
	return inboxPid, nil
}

// inboxHandler builds surface ③ over the REAL drive coordinator, session manager and headless engine,
// with the registry tracking the interactive session "claude" and the engine holding the headless
// "claude-2". It returns the handler and the directory the manager looks for inbox sockets in.
func inboxHandler(t *testing.T) (http.Handler, string) {
	t.Helper()
	internaltest.UseStateDir(t, t.TempDir())
	if err := session.WriteRegistry(contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
	}}); err != nil {
		t.Fatal(err)
	}
	// Not t.TempDir(): a Unix socket path is capped at 108 bytes.
	dir, err := os.MkdirTemp("", "inbox")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })

	rt := internaltest.MakeRuntime(defaultOpts())
	rt.Config.ClaudeInboxDir = dir
	authority := session.NewNameAuthority()
	manager := session.NewManager(rt.Config, inboxLauncher{}, session.NewReportHolder())
	manager.SetNameAuthority(authority)
	engine := headless.NewEngine(rt.Config, authority)
	snap, err := engine.Create(contracts.HeadlessCreateRequest{})
	if err != nil {
		t.Fatalf("create headless: %v", err)
	}
	if snap.Name != "claude-2" {
		t.Fatalf("headless session = %q, want claude-2", snap.Name)
	}
	rt.Drive = drive.New(manager, engine, authority)
	return server.New(readyWith(rt)), dir
}

// A message to a live interactive session reaches its Claude's inbox socket as the exact line Claude
// Code's cross-session inbox accepts, and the route answers 204.
func TestInboxRouteDeliversTheExactLine(t *testing.T) {
	h, dir := inboxHandler(t)
	ln, err := net.Listen("unix", filepath.Join(dir, strconv.Itoa(inboxPid)+".sock"))
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	got := make(chan string, 1)
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		b, _ := io.ReadAll(conn)
		got <- string(b)
	}()

	rec := doBodyToken(t, h, "POST", "/sessions/claude/inbox", authToken,
		`{"message":"Headless session claude on environment pvginkel-foo-abc123 has a response (turn 3). Fetch it with get_session_response."}`)
	if rec.Code != http.StatusNoContent || rec.Body.Len() != 0 {
		t.Fatalf("status = %d body %q, want 204 with no body", rec.Code, rec.Body.String())
	}
	want := `{"type":"user","message":{"role":"user","content":"<cross-session-message from-name=\"kubecoder\" from-mode=\"bypass\">\n` +
		`Headless session claude on environment pvginkel-foo-abc123 has a response (turn 3). Fetch it with get_session_response.` +
		`\n</cross-session-message>"}}` + "\n"
	select {
	case line := <-got:
		if line != want {
			t.Errorf("inbox received\n%s\nwant\n%s", line, want)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the inbox received nothing")
	}
}

// Every answer that is not a delivery tells the caller what to do next: retry a session that cannot
// take a message yet, drop a name no session has, and a headless session is refused.
func TestInboxRouteAnswers(t *testing.T) {
	for _, tc := range []struct {
		name     string
		path     string
		wantCode int
		wantType contracts.ProblemType
	}{
		// "claude" is tracked and has a pane, but nothing listens on its socket: Claude is not up.
		{"not listening", "/sessions/claude/inbox", http.StatusServiceUnavailable, contracts.ProblemTypeSessionUnavailable},
		{"no such session", "/sessions/claude-3/inbox", http.StatusNotFound, contracts.ProblemTypeNotFound},
		{"headless session", "/sessions/claude-2/inbox", http.StatusConflict, contracts.ProblemTypeConflict},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h, _ := inboxHandler(t)
			rec := doBodyToken(t, h, "POST", tc.path, authToken, `{"message":"hello"}`)
			if rec.Code != tc.wantCode {
				t.Fatalf("status = %d body %q, want %d", rec.Code, rec.Body.String(), tc.wantCode)
			}
			var p contracts.Problem
			decode(t, rec, &p)
			if p.Type != string(tc.wantType) {
				t.Errorf("problem type = %q, want %q", p.Type, tc.wantType)
			}
		})
	}
}

// The route is surface ③'s alone, behind the control token: the localhost sub-path `kc` and the
// in-pod clients reach does not mount it.
func TestInboxRouteIsControllerOnly(t *testing.T) {
	h, _ := inboxHandler(t)
	if rec := doBodyToken(t, h, "POST", "/sessions/claude/inbox", "", `{"message":"hello"}`); rec.Code != http.StatusUnauthorized {
		t.Errorf("no token: status = %d, want 401", rec.Code)
	}
	local := server.NewLocal(internaltest.MakeRuntime(internaltest.SettingsOpts{}))
	for _, path := range []string{"/sessions/claude/inbox", "/local/sessions/claude/inbox"} {
		if rec := doBodyToken(t, local, "POST", path, "", `{"message":"hello"}`); rec.Code != http.StatusNotFound {
			t.Errorf("localhost POST %s: status = %d, want 404", path, rec.Code)
		}
	}
}
