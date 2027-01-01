package sessioncli

import (
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/tmuxtest"
)

// V07: the client the advisory emit rides abandons a daemon that accepts the connection and never
// answers at its own bound. The handler never replies, so only reconnectEmitTimeout can end the call
// — the 10 s default would show up as a multi-second wait here. No daemon: an httptest server hangs
// in its place.
func TestEmitClientAbandonsAHungOpen(t *testing.T) {
	hang := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) {
		<-hang
	}))
	defer func() { close(hang); srv.Close() }()

	start := time.Now()
	if _, err := newEmitClient(srv.URL).OpenExisting("claude", "win-a", "launch-1"); err == nil {
		t.Fatal("OpenExisting against a hung daemon returned nil error, want the timeout")
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Errorf("OpenExisting returned after %v; the emit bound was not applied (the 10 s default was)", elapsed)
	}
}

// The production seams route the emit through that client rather than the 10 s one.
func TestNewDepsWiresASeparateEmitClient(t *testing.T) {
	d := NewDeps(TransportAttach)
	if d.EmitClient == nil || d.EmitClient == d.Client {
		t.Fatalf("EmitClient = %v, want a client of its own (the emit must not ride Client's 10 s bound)", d.EmitClient)
	}
	// Distinct is not enough — any second client satisfies that, including one carrying the 10 s
	// default. The SHORT bound is what the emit is for, and the test above pins it on newEmitClient,
	// which this wiring is free to stop calling. So read it off the client the wiring actually built.
	emit, ok := d.EmitClient.(*localclient.HTTPClient)
	if !ok {
		t.Fatalf("EmitClient is %T, want the production *localclient.HTTPClient", d.EmitClient)
	}
	if emit.Timeout() != reconnectEmitTimeout {
		t.Errorf("EmitClient bound = %v, want the emit's own %v", emit.Timeout(), reconnectEmitTimeout)
	}
}

// #818 (V04): `kc session list` takes its title-cut width from the real terminal — asserted through
// the resolver seam, so the test needs no TTY.
func TestNewListDepsWiresTheTerminalWidth(t *testing.T) {
	orig := stdoutWidth
	t.Cleanup(func() { stdoutWidth = orig })
	stdoutWidth = func() int { return 120 }

	if got := NewListDeps().Width; got != 120 {
		t.Errorf("NewListDeps().Width = %d, want 120 (the resolved terminal width)", got)
	}
}

// #818 (V04): a non-terminal sink — a redirect to a regular file, a pipe-like /dev/null — has no
// usable width ⇒ 0, the signal that leaves every title verbatim.
func TestTerminalWidthOfANonTerminalIsZero(t *testing.T) {
	regular := filepath.Join(t.TempDir(), "out.txt")
	if err := os.WriteFile(regular, nil, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	for _, path := range []string{regular, os.DevNull} {
		f, err := os.Open(path)
		if err != nil {
			t.Fatalf("Open(%s): %v", path, err)
		}
		if got := terminalWidth(f); got != 0 {
			t.Errorf("terminalWidth(%s) = %d, want 0 (not a terminal)", path, got)
		}
		f.Close()
	}
}

// TS-03-01 (WK-03): an opened /dev/null classifies non-interactive (false). Before the
// term.IsTerminal fix the os.ModeCharDevice idiom mis-read /dev/null (a char device) as a TTY, so
// `kc session </dev/null` dead-ended; now it takes the no-TTY create-in-cwd arm.
func TestFileIsTerminalDevNull(t *testing.T) {
	f, err := os.Open(os.DevNull)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	defer f.Close()
	if fileIsTerminal(f) {
		t.Errorf("fileIsTerminal(%s) = true, want false (a char device that is not a terminal)", os.DevNull)
	}
}

// TS-03-02 (WK-03): a regular file (a genuine file redirect) classifies non-interactive (false).
func TestFileIsTerminalRegularFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "redirect")
	f, err := os.Create(path)
	if err != nil {
		t.Fatalf("create temp file: %v", err)
	}
	defer f.Close()
	if fileIsTerminal(f) {
		t.Errorf("fileIsTerminal(regular file) = true, want false")
	}
}

// NewDeps wires AttachedNames to session.AttachedTmuxSessions — the single home for the
// attached-session query (WK-01). The wiring reads that rebindable package var at NewDeps call time,
// so a fake installed before the constructor runs is what the picker sees.
func TestNewDepsWiresAttachedNamesToTheSessionPackage(t *testing.T) {
	previous := session.AttachedTmuxSessions
	t.Cleanup(func() { session.AttachedTmuxSessions = previous })
	session.AttachedTmuxSessions = func() map[string]bool { return map[string]bool{"claude-2": true} }

	got := NewDeps(TransportAuto).AttachedNames()
	if len(got) != 1 || !got["claude-2"] {
		t.Errorf("AttachedNames = %v, want {claude-2} from session.AttachedTmuxSessions", got)
	}
}

// TS-04-18 (WK-01, real tmux): the attach site — the third TmuxTarget targeting site — is
// exact-matched by REAL tmux. Target resolution is what is provable here: attachTmux replaces the
// process image (syscall.Exec) and a completed attach needs a controlling terminal, which neither the
// gate's container nor CI's Go stage has, so every attach below fails; WHERE it fails is the signal.
// The discriminator is tmux's own answer for a target that resolved, read off the running binary
// rather than hardcoded — the two execution homes run different tmux releases, and nothing about this
// property depends on the wording of either release's diagnostics. The exec itself stays
// live-verified (LV-01).
func TestAttachArgvTargetExactMatchesRealTmux(t *testing.T) {
	srv := tmuxtest.New(t)
	srv.NewSession("claude-2")

	resolved := runTmuxArgv(t, []string{"tmux", "attach", "-t", "=claude-2"})

	bare := []string{"tmux", "attach", "-t", "claude"}
	if out := runTmuxArgv(t, bare); out != resolved {
		t.Errorf("tmux %v = %q, want it to prefix-match claude-2 and fail exactly as a resolved target does (%q) — the real grammar the `=` prefix disables", bare, out, resolved)
	}
	argv := attachArgv("claude")
	if out := runTmuxArgv(t, argv); out == resolved {
		t.Errorf("tmux %v failed exactly as a RESOLVED target does (%q), so =claude reached claude-2", argv, out)
	}
}

// runTmuxArgv runs an attach argv VERBATIM (argv[0] is the binary, socket-less exactly as production
// runs it) and returns its combined output, trimmed. No attach here can succeed, so the failure tmux
// reports IS the signal.
func runTmuxArgv(t *testing.T, argv []string) string {
	t.Helper()
	out, err := exec.Command(argv[0], argv[1:]...).CombinedOutput()
	if err == nil {
		t.Fatalf("tmux %v unexpectedly succeeded: %s", argv, out)
	}
	return strings.TrimSpace(string(out))
}

// CT-04: NewDeps observes the originating VS Code window from KUBECODER_VSCODE_WINDOW_ID — the
// KUBECODER_ prefix the naming rule requires (D106; the variable is KubeCoder-owned, so no
// upstream-name exemption applies). This is the ONE place the environment is read; every mode takes
// the value off Deps, which is why the routing logic is testable without touching the process
// environment at all.
func TestNewDepsReadsWindowIdEnvVar(t *testing.T) {
	t.Setenv(windowIdEnvVar, "win-a")
	if got := NewDeps(TransportAuto).VSCodeWindowId; got != "win-a" {
		t.Errorf("VSCodeWindowId = %q, want win-a (read from %s)", got, windowIdEnvVar)
	}
	// The `kc session` constructor layers on top of NewDeps, so it inherits the same read.
	if got := NewConnectDeps(TransportAuto, "sub", true, false).VSCodeWindowId; got != "win-a" {
		t.Errorf("NewConnectDeps VSCodeWindowId = %q, want win-a", got)
	}
}

// NewConnectDeps carries BOTH of `kc session`'s own flags onto the Deps the modes read.
func TestNewConnectDepsCarriesTheSessionFlags(t *testing.T) {
	d := NewConnectDeps(TransportAuto, "sub", true, true)
	if d.LaunchCwd != "sub" || !d.LaunchCwdSet || !d.OmitCurrentFolder {
		t.Errorf("NewConnectDeps = %+v, want LaunchCwd sub (set) and OmitCurrentFolder true", d)
	}
}

// An UNSET variable is the normal case, not an error: it yields an empty id, which every subscriber
// accepts (open in every window — the pre-window-id behaviour).
func TestNewDepsWindowIdUnsetIsEmpty(t *testing.T) {
	t.Setenv(windowIdEnvVar, "")
	if got := NewDeps(TransportAuto).VSCodeWindowId; got != "" {
		t.Errorf("VSCodeWindowId = %q, want empty when %s is unset", got, windowIdEnvVar)
	}
}
