package cexec

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/execsock"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// TestMain lets this test binary stand in for the worker binary twice: as the box's init, which the
// real daemon under the transport tests re-execs for a boxed request, and as the exec daemon itself,
// which daemonProcess starts as a process a test can kill.
func TestMain(m *testing.M) {
	switch filepath.Base(os.Args[0]) {
	case sandbox.InitName:
		os.Exit(sandbox.RunInit(os.Args[1:], os.Stderr))
	case daemonArgv0:
		if err := execsock.RunDaemon(os.Args[1:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// A cexec from a boxed session carries the session's scope, read from its environment, as the plan's
// own field — never in the mirror, which drops the whole KUBECODER_ prefix; outside a boxed session
// the plan carries none.
func TestPlanCarriesTheSessionsSandboxScope(t *testing.T) {
	scope := sandbox.Scope{Writable: []string{"/home/coder", "/tmp", "/work/out"}, ReadOnly: []string{"/work/proj"}}
	for name, c := range map[string]struct {
		env  map[string]string
		want *sandbox.Scope
	}{
		"boxed session": {
			env:  map[string]string{"HOME": "/home/coder", sandbox.ScopeEnvVar: `{"writable":["/home/coder","/tmp","/work/out"],"readOnly":["/work/proj"]}`},
			want: &scope,
		},
		"unboxed session": {env: map[string]string{"HOME": "/home/coder"}},
	} {
		t.Run(name, func(t *testing.T) {
			rec := &recordedExec{}
			d, _, _ := baseDeps(rec)
			d.Env = c.env
			if code := Run(d, []string{"esp-idf", "ls"}); code != 0 {
				t.Fatalf("Run = %d, want 0", code)
			}
			if !reflect.DeepEqual(rec.plan.Sandbox, c.want) {
				t.Errorf("plan.Sandbox = %+v, want %+v", rec.plan.Sandbox, c.want)
			}
			if keySet(rec.plan.Env)[sandbox.ScopeEnvVar] {
				t.Errorf("the scope rode the mirror: %v", rec.plan.Env)
			}
		})
	}
}

// A scope variable that does not parse is cexec's setup error, and nothing runs: it is never taken
// for no scope.
func TestUnreadableSandboxScopeIsASetupError(t *testing.T) {
	rec := &recordedExec{}
	d, _, errb := baseDeps(rec)
	d.Env = map[string]string{sandbox.ScopeEnvVar: "not json"}
	if code := Run(d, []string{"esp-idf", "ls"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d", code, exitSetup)
	}
	if rec.called {
		t.Error("the command ran under a scope cexec could not read")
	}
	if !strings.Contains(errb.String(), sandbox.ScopeEnvVar) {
		t.Errorf("stderr = %q, want it to name %s", errb.String(), sandbox.ScopeEnvVar)
	}
}

// End to end over a real daemon: a box the target cannot build is the daemon refusing the request,
// so cexec exits with its setup code (255) and says why, and the command never ran. A root that
// resolves elsewhere fails the box whatever the host allows.
func TestRunInABoxTheTargetCannotBuildIsRefused(t *testing.T) {
	tr := &pipedTransport{}
	d, errb := realDeps(t, daemonOn(t), tr.exec(t))
	elsewhere, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(elsewhere, "link")
	if err := os.Symlink(d.Pwd, link); err != nil {
		t.Fatal(err)
	}
	d.Env = map[string]string{sandbox.ScopeEnvVar: `{"writable":["` + d.Pwd + `","` + link + `"],"readOnly":[]}`}

	if code := Run(d, []string{"tool", "touch", "written"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d; stderr %q", code, exitSetup, errb.String())
	}
	if !strings.Contains(errb.String(), "refused the request: sandbox: ") {
		t.Errorf("stderr = %q, want the daemon's refusal naming the box's failure", errb.String())
	}
	if _, err := os.Stat(filepath.Join(d.Pwd, "written")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the box failed yet the command ran (%v)", err)
	}
}

// The terminal transport carries the scope as well: a cexec at a terminal from a boxed session goes
// through attachTerminal, and the same unbuildable box is the daemon refusing it there too.
func TestAttachTerminalInABoxTheTargetCannotBuildIsRefused(t *testing.T) {
	redirectTerminal(t)
	d, errb := terminalDeps(t)
	elsewhere, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(elsewhere, "link")
	if err := os.Symlink(d.Pwd, link); err != nil {
		t.Fatal(err)
	}
	d.Env = map[string]string{sandbox.ScopeEnvVar: `{"writable":["` + d.Pwd + `","` + link + `"],"readOnly":[]}`}

	if code := Run(d, []string{"tool", "touch", "written"}); code != exitSetup {
		t.Fatalf("Run = %d, want %d; stderr %q", code, exitSetup, errb.String())
	}
	if !strings.Contains(errb.String(), "refused the request: sandbox: ") {
		t.Errorf("stderr = %q, want the daemon's refusal naming the box's failure", errb.String())
	}
	if _, err := os.Stat(filepath.Join(d.Pwd, "written")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the box failed yet the command ran (%v)", err)
	}
}
