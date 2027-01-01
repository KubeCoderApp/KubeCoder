package sandbox

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/claudeshim"
)

// captureCwd is the cwd capture.sh ran the PreToolUse capture in; every target the goldens name lies
// under it.
const captureCwd = "/tmp/claude-shim-capture/work"

// capturedPayload is a PreToolUse golden with its capture cwd moved onto cwd, so the payload's targets
// resolve on this machine.
func capturedPayload(t *testing.T, golden, cwd string) []byte {
	t.Helper()
	body, err := claudeshim.Golden(golden)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(body, []byte(captureCwd)) {
		t.Fatalf("%s does not name the capture cwd %s", golden, captureCwd)
	}
	return bytes.ReplaceAll(body, []byte(captureCwd), []byte(cwd))
}

// withField is payload with one field replaced: a tool_input key, or a top-level one when key is
// prefixed with "/".
func withField(t *testing.T, payload []byte, key string, value any) []byte {
	t.Helper()
	var record map[string]any
	if err := json.Unmarshal(payload, &record); err != nil {
		t.Fatal(err)
	}
	if name, ok := strings.CutPrefix(key, "/"); ok {
		record[name] = value
	} else {
		record["tool_input"].(map[string]any)[key] = value
	}
	out, err := json.Marshal(record)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func runHook(t *testing.T, payload []byte, scope Scope) (int, string) {
	t.Helper()
	scopeJSON, err := json.Marshal(scope)
	if err != nil {
		t.Fatal(err)
	}
	var stderr bytes.Buffer
	code := RunHook(bytes.NewReader(payload), &stderr, string(scopeJSON))
	return code, stderr.String()
}

// realDir is a fresh directory by its symlink-free path, as every scope root is.
func realDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

func assertAllowed(t *testing.T, code int, stderr string) {
	t.Helper()
	if code != hookAllow || stderr != "" {
		t.Errorf("exit %d, stderr %q; want the call let through: exit 0, nothing said", code, stderr)
	}
}

// assertDenied checks a denial: exit 2, and a reason naming the target and every root of the scope.
func assertDenied(t *testing.T, code int, stderr, target string, scope Scope) {
	t.Helper()
	if code != hookDeny {
		t.Fatalf("exit %d, stderr %q; want the call denied: exit 2", code, stderr)
	}
	if !strings.Contains(stderr, target) {
		t.Errorf("the reason does not name the target %s:\n%s", target, stderr)
	}
	if want := "Writable roots: " + strings.Join(scope.Writable, ", "); !strings.Contains(stderr, want) {
		t.Errorf("the reason does not carry %q:\n%s", want, stderr)
	}
	if len(scope.ReadOnly) > 0 {
		if want := "Read-only roots: " + strings.Join(scope.ReadOnly, ", "); !strings.Contains(stderr, want) {
			t.Errorf("the reason does not carry %q:\n%s", want, stderr)
		}
	} else if strings.Contains(stderr, "Read-only roots") {
		t.Errorf("the reason names read-only roots the scope has none of:\n%s", stderr)
	}
}

// Each file tool's captured payload is decided on its own target — Write's and Edit's file_path,
// NotebookEdit's notebook_path: let through inside the scope, denied outside it with the scope named,
// and denied under a read-only root.
func TestHookDecidesTheCapturedPayloads(t *testing.T) {
	for _, tc := range []struct{ golden, file string }{
		{claudeshim.GoldenHookPreToolUseWrite, "notes.txt"},
		{claudeshim.GoldenHookPreToolUseEdit, "notes.txt"},
		{claudeshim.GoldenHookPreToolUseNotebook, "notes.ipynb"},
	} {
		t.Run(tc.golden, func(t *testing.T) {
			cwd, elsewhere := realDir(t), realDir(t)
			payload := capturedPayload(t, tc.golden, cwd)
			target := filepath.Join(cwd, tc.file)

			code, stderr := runHook(t, payload, Scope{Writable: []string{elsewhere, cwd}})
			assertAllowed(t, code, stderr)

			outside := Scope{Writable: []string{elsewhere, "/tmp/x"}}
			code, stderr = runHook(t, payload, outside)
			assertDenied(t, code, stderr, target, outside)

			readOnly := Scope{Writable: []string{elsewhere}, ReadOnly: []string{cwd}}
			code, stderr = runHook(t, payload, readOnly)
			assertDenied(t, code, stderr, target, readOnly)
		})
	}
}

// MultiEdit is matched beside the three captured tools; it is no tool of the captured binary, so its
// payload is Edit's under its name, decided on the same file_path.
func TestHookDecidesMultiEdit(t *testing.T) {
	cwd, elsewhere := realDir(t), realDir(t)
	payload := withField(t, capturedPayload(t, claudeshim.GoldenHookPreToolUseEdit, cwd), "/tool_name", "MultiEdit")
	code, stderr := runHook(t, payload, Scope{Writable: []string{cwd}})
	assertAllowed(t, code, stderr)
	scope := Scope{Writable: []string{elsewhere}}
	code, stderr = runHook(t, payload, scope)
	assertDenied(t, code, stderr, filepath.Join(cwd, "notes.txt"), scope)
}

// A tool the hook does not cover is let through whatever its input names.
func TestHookLetsOtherToolsThrough(t *testing.T) {
	payload := withField(t, capturedPayload(t, claudeshim.GoldenHookPreToolUseWrite, realDir(t)), "/tool_name", "Read")
	payload = withField(t, payload, "file_path", "/etc/passwd")
	code, stderr := runHook(t, payload, Scope{Writable: []string{"/tmp/x"}})
	assertAllowed(t, code, stderr)
}

// With no scope in its environment the hook does nothing: it lets the call through without reading
// its stdin.
func TestHookWithoutAScopeDoesNothing(t *testing.T) {
	var stderr bytes.Buffer
	if code := RunHook(unreadable{t}, &stderr, ""); code != hookAllow || stderr.Len() != 0 {
		t.Errorf("exit %d, stderr %q; want exit 0 and nothing said", code, stderr.String())
	}
}

type unreadable struct{ t *testing.T }

func (u unreadable) Read([]byte) (int, error) {
	u.t.Error("the hook read its stdin with no scope set")
	return 0, os.ErrClosed
}

// The target is resolved the way the kernel resolves the write's path: a relative path against the
// payload's cwd, every symlink among the existing components followed — a dangling last one too — and
// a `..` taken from where the link led. The reason names the target as given and where it resolves.
func TestHookResolvesTheTargetAsTheKernelWould(t *testing.T) {
	cwd, outside := realDir(t), realDir(t)
	if err := os.Mkdir(filepath.Join(outside, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	for name, target := range map[string]string{
		"out":      outside,
		"sub":      filepath.Join(outside, "sub"),
		"dangling": filepath.Join(outside, "new.txt"),
		"chain":    filepath.Join(cwd, "out"),
		"relative": "out/sub",
		"in":       cwd,
	} {
		if err := os.Symlink(target, filepath.Join(cwd, name)); err != nil {
			t.Fatal(err)
		}
	}
	inside := Scope{Writable: []string{cwd}}
	base := capturedPayload(t, claudeshim.GoldenHookPreToolUseWrite, cwd)

	for _, tc := range []struct {
		name, target, resolved string
		allowed                bool
	}{
		{"a plain path inside", filepath.Join(cwd, "a.txt"), filepath.Join(cwd, "a.txt"), true},
		{"a relative path against the cwd", "a/b.txt", filepath.Join(cwd, "a/b.txt"), true},
		{"a directory link leading out", filepath.Join(cwd, "out/x.txt"), filepath.Join(outside, "x.txt"), false},
		{"a dangling link leading out", filepath.Join(cwd, "dangling"), filepath.Join(outside, "new.txt"), false},
		{"a chain of links leading out", filepath.Join(cwd, "chain/x"), filepath.Join(outside, "x"), false},
		{"a relative link leading out", filepath.Join(cwd, "relative/x"), filepath.Join(outside, "sub/x"), false},
		{"a .. taken from the link's target", cwd + "/sub/../x", filepath.Join(outside, "x"), false},
		{"a link back inside", filepath.Join(cwd, "in/x"), filepath.Join(cwd, "x"), true},
		{"a missing directory kept as given", filepath.Join(cwd, "new/dir/x"), filepath.Join(cwd, "new/dir/x"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			code, stderr := runHook(t, withField(t, base, "file_path", tc.target), inside)
			if tc.allowed {
				assertAllowed(t, code, stderr)
				return
			}
			assertDenied(t, code, stderr, tc.target+" (resolving to "+tc.resolved+")", inside)
		})
	}
}

// The hook applies the scope's rule: the deepest enclosing root decides, and the trees the box leaves
// as they are stay writable.
func TestHookAppliesTheNearestRoot(t *testing.T) {
	cwd, home := realDir(t), realDir(t)
	out := filepath.Join(cwd, "out")
	scope := Scope{Writable: []string{home, out}, ReadOnly: []string{cwd}}
	base := capturedPayload(t, claudeshim.GoldenHookPreToolUseWrite, cwd)
	for _, tc := range []struct {
		target  string
		allowed bool
	}{
		{filepath.Join(cwd, "main.go"), false},
		{filepath.Join(out, "a.o"), true},
		{filepath.Join(home, ".claude/projects/p/memory/m.md"), true},
		{"/dev/null", true},
		{"/etc/hosts", false},
	} {
		code, stderr := runHook(t, withField(t, base, "file_path", tc.target), scope)
		if tc.allowed {
			assertAllowed(t, code, stderr)
		} else {
			assertDenied(t, code, stderr, tc.target, scope)
		}
	}
}

// A hook that cannot decide says why and exits 1, a hook error Claude Code runs the call past: the
// box, not the hook, is what refuses the write.
func TestHookErrorsAreNotDenials(t *testing.T) {
	cwd := realDir(t)
	loop := filepath.Join(cwd, "loop")
	if err := os.Symlink(loop, loop); err != nil {
		t.Fatal(err)
	}
	base := capturedPayload(t, claudeshim.GoldenHookPreToolUseWrite, cwd)
	scope, err := json.Marshal(Scope{Writable: []string{"/tmp/x"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, scope string
		payload     []byte
		want        string
	}{
		{"a malformed scope", "{", base, "read " + ScopeEnvVar},
		{"a malformed payload", string(scope), []byte("{"), "read the hook payload"},
		{"no target", string(scope), withField(t, base, "file_path", ""), "the Write call names no file"},
		{"a relative target and no cwd", string(scope), withField(t, withField(t, base, "file_path", "a.txt"), "/cwd", ""),
			"the relative path a.txt"},
		{"a symlink loop", string(scope), withField(t, base, "file_path", filepath.Join(loop, "x")), "symbolic links"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var stderr bytes.Buffer
			code := RunHook(bytes.NewReader(tc.payload), &stderr, tc.scope)
			if code != hookError {
				t.Errorf("exit %d, want %d", code, hookError)
			}
			if got := stderr.String(); !strings.HasPrefix(got, "kc "+HookCommand+": ") || !strings.Contains(got, tc.want) {
				t.Errorf("stderr = %q, want the hook's own error naming %q", got, tc.want)
			}
		})
	}
}
