package headless

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// realDir is a fresh temporary directory by its symlink-free path, the form a resolved root takes.
func realDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

// realTmp is /tmp as the scope holds it.
func realTmp(t *testing.T) string {
	t.Helper()
	tmp, err := filepath.EvalSymlinks("/tmp")
	if err != nil {
		t.Fatal(err)
	}
	return tmp
}

// sandboxConfig is an environment whose pod was composed with the sandbox profile, its $HOME a
// temporary directory.
func sandboxConfig(t *testing.T) *config.Config {
	t.Helper()
	profile := "kubecoder-sandbox"
	return &config.Config{
		WorkRoot: "/work",
		Home:     realDir(t),
		Env:      contracts.WorkerEnvConfig{Cwd: "proj", SandboxAppArmorProfile: &profile},
	}
}

// spawnForTurn sends one turn on a session, captures what the engine handed the spawner, then
// resolves the turn so the session takes another send.
func spawnForTurn(t *testing.T, e *Engine, sp *fakeSpawner, name string) spawnCall {
	t.Helper()
	if err := e.Send(name, "go", false); err != nil {
		t.Fatalf("Send: %v", err)
	}
	p := sp.next(t)
	call := sp.lastCall(t)
	p.emit(`{"type":"result","result":"ok"}`)
	ch, err := e.StreamResponse(context.Background(), name, nil, 0)
	if err != nil {
		t.Fatalf("StreamResponse: %v", err)
	}
	collect(t, ch)
	return call
}

// assertBoxed checks one turn's spawn: the box holds want, and the environment carries it once, as
// the JSON a boxed process reads its scope from.
func assertBoxed(t *testing.T, call spawnCall, want sandbox.Scope, turn int) {
	t.Helper()
	if call.scope == nil {
		t.Fatalf("turn %d spawned unboxed, want the scope %+v", turn, want)
	}
	if !slices.Equal(call.scope.Writable, want.Writable) || !slices.Equal(call.scope.ReadOnly, want.ReadOnly) {
		t.Errorf("turn %d scope = %+v, want %+v", turn, *call.scope, want)
	}
	if n := envCount(call.env, sandbox.ScopeEnvVar); n != 1 {
		t.Fatalf("turn %d carries %s %d times, want once", turn, sandbox.ScopeEnvVar, n)
	}
	raw, _ := envValue(call.env, sandbox.ScopeEnvVar)
	var got sandbox.Scope
	if err := json.Unmarshal([]byte(raw), &got); err != nil {
		t.Fatalf("turn %d %s = %q: %v", turn, sandbox.ScopeEnvVar, raw, err)
	}
	if !slices.Equal(got.Writable, want.Writable) || !slices.Equal(got.ReadOnly, want.ReadOnly) {
		t.Errorf("turn %d %s = %+v, want %+v", turn, sandbox.ScopeEnvVar, got, want)
	}
}

// Each sandbox knob boxes every turn under the scope resolved at create: $HOME, /tmp and the cwd
// writable unless the cwd is the read-only root, each listed directory writable by its resolved
// path, a root listed twice held once. The two knobs beside `sandbox` imply it.
func TestSandboxKnobsBoxEveryTurn(t *testing.T) {
	cfg := sandboxConfig(t)
	home, tmp := cfg.Home, realTmp(t)
	cwd, extra := realDir(t), realDir(t)
	out := filepath.Join(cwd, "out")
	if err := os.Mkdir(out, 0o755); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(realDir(t), "link")
	if err := os.Symlink(extra, link); err != nil {
		t.Fatal(err)
	}

	for _, tc := range []struct {
		name string
		req  contracts.HeadlessCreateRequest
		want sandbox.Scope
	}{
		{"sandbox alone",
			contracts.HeadlessCreateRequest{Sandbox: true},
			sandbox.Scope{Writable: []string{cwd, home, tmp}}},
		{"writable dirs, a symlink resolved",
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{out, link}},
			sandbox.Scope{Writable: []string{cwd, home, tmp, out, extra}}},
		{"read-only cwd",
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true},
			sandbox.Scope{Writable: []string{home, tmp}, ReadOnly: []string{cwd}}},
		{"read-only cwd, a listed directory inside it",
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true, SandboxWritableDirs: []string{out}},
			sandbox.Scope{Writable: []string{home, tmp, out}, ReadOnly: []string{cwd}}},
		{"a root listed twice",
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{cwd, home, extra, link}},
			sandbox.Scope{Writable: []string{cwd, home, tmp, extra}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, sp := newTestEngineWith(t, cfg)
			req := tc.req
			req.Cwd = &cwd
			snap, err := e.Create(req)
			if err != nil {
				t.Fatalf("Create: %v", err)
			}
			for turn := 1; turn <= 2; turn++ {
				call := spawnForTurn(t, e, sp, snap.Name)
				assertBoxed(t, call, tc.want, turn)
				if call.cwd != cwd {
					t.Errorf("turn %d cwd = %q, want %q", turn, call.cwd, cwd)
				}
			}
		})
	}
}

// boxedSettings is what a turn's one --settings value holds, read the way claude reads it.
type boxedSettings struct {
	CrossSessionInbound string `json:"crossSessionInbound"`
	Permissions         struct {
		Deny []string `json:"deny"`
	} `json:"permissions"`
	Hooks map[string][]struct {
		Matcher string `json:"matcher"`
		Hooks   []struct {
			Type    string `json:"type"`
			Command string `json:"command"`
		} `json:"hooks"`
	} `json:"hooks"`
}

// Every turn of a boxed session registers the write-scope hook in its one --settings value: a
// PreToolUse group on the file tools running `kc sandbox-hook` through the `kc` beside this binary,
// beside the cross-session refusal unless the session enabled messaging.
func TestSandboxedTurnsRegisterTheWriteScopeHook(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	wantCommand := filepath.Join(filepath.Dir(exe), "kc") + " " + sandbox.HookCommand
	for _, messaging := range []bool{false, true} {
		t.Run(fmt.Sprintf("enableCrossSessionMessaging=%v", messaging), func(t *testing.T) {
			e, sp := newTestEngineWith(t, sandboxConfig(t))
			cwd := realDir(t)
			snap, err := e.Create(contracts.HeadlessCreateRequest{Cwd: &cwd, Sandbox: true, EnableCrossSessionMessaging: messaging})
			if err != nil {
				t.Fatalf("Create: %v", err)
			}
			for turn := 1; turn <= 2; turn++ {
				argv := spawnForTurn(t, e, sp, snap.Name).argv
				i := slices.Index(argv, "--settings")
				if i < 0 || slices.Contains(argv[i+1:], "--settings") {
					t.Fatalf("turn %d argv %q, want exactly one --settings", turn, argv)
				}
				assertArgv(t, argv, argvWith("--settings", argv[i+1]))
				var keys map[string]json.RawMessage
				var got boxedSettings
				if err := json.Unmarshal([]byte(argv[i+1]), &keys); err != nil {
					t.Fatalf("turn %d --settings %q: %v", turn, argv[i+1], err)
				}
				if err := json.Unmarshal([]byte(argv[i+1]), &got); err != nil {
					t.Fatal(err)
				}
				groups := got.Hooks["PreToolUse"]
				if len(got.Hooks) != 1 || len(groups) != 1 || groups[0].Matcher != sandbox.HookMatcher ||
					len(groups[0].Hooks) != 1 || groups[0].Hooks[0].Type != "command" || groups[0].Hooks[0].Command != wantCommand {
					t.Errorf("turn %d hooks = %+v, want one PreToolUse group on %q running %q", turn, got.Hooks, sandbox.HookMatcher, wantCommand)
				}
				if messaging {
					if len(keys) != 1 {
						t.Errorf("turn %d --settings %s, want the hook alone", turn, argv[i+1])
					}
					continue
				}
				if len(keys) != 3 || got.CrossSessionInbound != "refuse" || !slices.Equal(got.Permissions.Deny, []string{"ListAgents"}) {
					t.Errorf("turn %d --settings %s, want the hook beside the cross-session refusal", turn, argv[i+1])
				}
			}
		})
	}
}

// A create without the sandbox knobs spawns unboxed and its environment names no scope — on a pod
// with the profile as on one without, and with disableFleetAdmin, which needs no profile.
func TestUnsandboxedCreateSpawnsUnboxed(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  *config.Config
		req  contracts.HeadlessCreateRequest
	}{
		{"profile, no knobs", sandboxConfig(t), contracts.HeadlessCreateRequest{}},
		{"no profile, no knobs", testConfig(), contracts.HeadlessCreateRequest{}},
		{"no profile, disableFleetAdmin", testConfig(), contracts.HeadlessCreateRequest{DisableFleetAdmin: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, sp := newTestEngineWith(t, tc.cfg)
			snap, err := e.Create(tc.req)
			if err != nil {
				t.Fatalf("Create: %v", err)
			}
			call := spawnForTurn(t, e, sp, snap.Name)
			if call.scope != nil {
				t.Errorf("scope = %+v, want an unboxed spawn", *call.scope)
			}
			if n := envCount(call.env, sandbox.ScopeEnvVar); n != 0 {
				t.Errorf("env carries %s %d times, want none", sandbox.ScopeEnvVar, n)
			}
			assertArgv(t, call.argv, argvWith("--settings", crossSessionRefusalSettings))
		})
	}
}

// The scope a boxed turn reads is the one it was created with: neither an inherited variable nor a
// pass-through of the same name replaces it.
func TestSandboxScopeVariableCannotBeForged(t *testing.T) {
	t.Setenv(sandbox.ScopeEnvVar, `{"writable":["/"]}`)
	cfg := sandboxConfig(t)
	cwd := realDir(t)
	e, sp := newTestEngineWith(t, cfg)
	snap, err := e.Create(contracts.HeadlessCreateRequest{
		Cwd:     &cwd,
		Sandbox: true,
		Env:     []string{sandbox.ScopeEnvVar + `={"writable":["/etc"]}`},
	})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	assertBoxed(t, spawnForTurn(t, e, sp, snap.Name), sandbox.Scope{Writable: []string{cwd, cfg.Home, realTmp(t)}}, 1)
}

// A sandboxed create the worker cannot hold is refused with its cause and the path, and creates
// nothing: no session, no spawn, no name taken.
func TestSandboxedCreateRefusals(t *testing.T) {
	cfg := sandboxConfig(t)
	cwd, dir := realDir(t), realDir(t)
	file := filepath.Join(dir, "file")
	if err := os.WriteFile(file, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	fileLink := filepath.Join(dir, "file-link")
	if err := os.Symlink(file, fileLink); err != nil {
		t.Fatal(err)
	}
	dirLink := filepath.Join(realDir(t), "dir-link")
	if err := os.Symlink(cwd, dirLink); err != nil {
		t.Fatal(err)
	}
	gone := filepath.Join(dir, "gone")
	tmp := realTmp(t)

	unavailable := "sandboxing is not enabled for this environment: its pod was composed without controllerConfig.sandboxAppArmorProfile; restart the environment once that key is set"
	for _, tc := range []struct {
		name      string
		cfg       *config.Config
		cwd       string
		req       contracts.HeadlessCreateRequest
		isRefusal func(error) bool
		want      string
	}{
		{"no profile, sandbox", testConfig(), cwd,
			contracts.HeadlessCreateRequest{Sandbox: true}, IsSandboxUnavailable, unavailable},
		{"no profile, writable dir", testConfig(), cwd,
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{dir}}, IsSandboxUnavailable, unavailable},
		{"no profile, read-only cwd", testConfig(), cwd,
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true}, IsSandboxUnavailable, unavailable},
		{"relative entry", cfg, cwd,
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{"out"}}, IsInvalidScope,
			`invalid sandbox scope: sandboxWritableDirs entry "out" is not an absolute path`},
		{"missing entry", cfg, cwd,
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{dir, gone}}, IsInvalidScope,
			`invalid sandbox scope: sandboxWritableDirs entry "` + gone + `" does not exist`},
		{"a file", cfg, cwd,
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{file}}, IsInvalidScope,
			`invalid sandbox scope: sandboxWritableDirs entry "` + file + `" is not a directory`},
		{"a symlink to a file", cfg, cwd,
			contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{fileLink}}, IsInvalidScope,
			`invalid sandbox scope: sandboxWritableDirs entry "` + fileLink + `" is not a directory`},
		{"missing cwd", cfg, gone,
			contracts.HeadlessCreateRequest{Sandbox: true}, IsInvalidScope,
			`invalid sandbox scope: the cwd "` + gone + `" does not exist`},
		{"read-only cwd is $HOME", cfg, cfg.Home,
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true}, IsInvalidScope,
			"invalid sandbox scope: the read-only cwd " + cfg.Home + " is also a writable root, $HOME"},
		{"read-only cwd is /tmp", cfg, tmp,
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true}, IsInvalidScope,
			"invalid sandbox scope: the read-only cwd " + tmp + " is also a writable root, /tmp"},
		{"read-only cwd is a listed entry, through a symlink", cfg, cwd,
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true, SandboxWritableDirs: []string{dir, dirLink}}, IsInvalidScope,
			"invalid sandbox scope: the read-only cwd " + cwd + ` is also a writable root, the sandboxWritableDirs entry "` + dirLink + `"`},
		{"read-only cwd under /proc", cfg, "/proc",
			contracts.HeadlessCreateRequest{SandboxReadOnlyCwd: true}, IsInvalidScope,
			"invalid sandbox scope: read-only root /proc lies under /proc, which the box leaves as it is"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, sp := newTestEngineWith(t, tc.cfg)
			req := tc.req
			req.Cwd = &tc.cwd
			_, err := e.Create(req)
			if err == nil || !tc.isRefusal(err) {
				t.Fatalf("Create = %v, want the refusal %q", err, tc.want)
			}
			if err.Error() != tc.want {
				t.Errorf("Create = %q, want %q", err, tc.want)
			}
			if views := e.ListViews(); len(views) != 0 {
				t.Errorf("a refused create left sessions %+v", views)
			}
			sp.mu.Lock()
			spawns := len(sp.calls)
			sp.mu.Unlock()
			if spawns != 0 {
				t.Errorf("a refused create spawned %d times", spawns)
			}
			snap, err := e.Create(contracts.HeadlessCreateRequest{})
			if err != nil || snap.Name != "claude" {
				t.Errorf("the next create = %q, %v; want the first name, claude, still free", snap.Name, err)
			}
		})
	}
}

// A listed directory gone since create fails that turn through the real spawn, naming the path —
// the box is rebuilt at every turn and refuses the root, never running the turn unboxed or in a
// narrower scope.
func TestSandboxedTurnFailsOnARootGoneSinceCreate(t *testing.T) {
	if os.Getuid() == 0 {
		t.Skip("the box refuses a root caller before its init checks the roots")
	}
	e := shimEngine(t)
	profile := "kubecoder-sandbox"
	e.cfg.Env.SandboxAppArmorProfile = &profile
	listed := realDir(t)
	snap, err := e.Create(contracts.HeadlessCreateRequest{SandboxWritableDirs: []string{listed}})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if err := os.Remove(listed); err != nil {
		t.Fatal(err)
	}

	_, res := sendThroughTheShim(t, e, snap.Name, "write somewhere")
	if res.Result == nil || res.IsError == nil || !*res.IsError {
		t.Fatalf("result = %+v, want a failed turn", res)
	}
	if strings.HasPrefix(*res.Result, "spawn failed: sandbox: start the box: ") {
		t.Skipf("the box's init cannot run here: %s", *res.Result)
	}
	if want := "spawn failed: sandbox: scope root " + listed + ": "; !strings.HasPrefix(*res.Result, want) {
		t.Errorf("result = %q, want it to open %q", *res.Result, want)
	}
	if _, err := os.Stat(filepath.Join(e.cfg.Home, ".claude")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the shim wrote its transcript under $HOME (%v): the turn ran", err)
	}
}

// With a scope, osSpawn starts the command inside the box or not at all: either a *sandbox.BoxError
// (where the box cannot be built, this environment's default AppArmor profile among them) or a
// command running in a user namespace other than the caller's.
func TestOsSpawnBoxesTheCommandOrRefuses(t *testing.T) {
	dir := realDir(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	proc, err := osSpawn(ctx, []string{"sh", "-c", "readlink /proc/self/ns/user; cat"}, dir, os.Environ(),
		&sandbox.Scope{Writable: []string{dir}}, "x")
	if err != nil {
		var box *sandbox.BoxError
		if !errors.As(err, &box) {
			t.Fatalf("osSpawn = %v (%T), want a *sandbox.BoxError", err, err)
		}
		t.Logf("the box cannot be built here, and refused: %v", err)
		return
	}
	defer proc.Kill()
	own, err := os.Readlink("/proc/self/ns/user")
	if err != nil {
		t.Fatal(err)
	}
	select {
	case line := <-proc.Lines():
		if line == own {
			t.Errorf("the command ran in the caller's user namespace %s", own)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no stdout line within 5s")
	}
}
