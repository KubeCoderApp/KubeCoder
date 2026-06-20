package setup

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// recordingRunner captures command specs without running a real binary. It can script
// per-call combined output (outputs) and per-call failure (failAt holds the zero-based call
// indexes that should return an error); fail makes every call fail. Calls beyond the scripted
// slices succeed with an empty output.
type recordingRunner struct {
	specs   []wexec.Spec
	fail    bool
	outputs []string
	failAt  map[int]bool
}

func (r *recordingRunner) Run(spec wexec.Spec) (string, error) {
	idx := len(r.specs)
	r.specs = append(r.specs, spec)
	out := ""
	if idx < len(r.outputs) {
		out = r.outputs[idx]
	}
	if r.fail || r.failAt[idx] {
		return out, os.ErrInvalid
	}
	return out, nil
}

func (r *recordingRunner) lines() []string {
	out := make([]string, 0, len(r.specs))
	for _, s := range r.specs {
		out = append(out, strings.Join(s.Args, " "))
	}
	return out
}

func anyLine(lines []string, substr string) bool {
	for _, l := range lines {
		if strings.Contains(l, substr) {
			return true
		}
	}
	return false
}

func TestRwWiresCredentialStore(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &recordingRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	lines := rec.lines()
	if !anyLine(lines, "safe.directory") {
		t.Errorf("safe.directory not set: %v", lines)
	}
	if !anyLine(lines, "user.name") {
		t.Errorf("user.name not set: %v", lines)
	}
	if !anyLine(lines, "user.email") {
		t.Errorf("user.email not set: %v", lines)
	}
	if !anyLine(lines, "credential.helper store") {
		t.Errorf("credential.helper store not wired: %v", lines)
	}

	creds := filepath.Join(home, ".git-credentials")
	body, err := os.ReadFile(creds)
	if err != nil {
		t.Fatalf("read creds: %v", err)
	}
	if !strings.Contains(string(body), "x-access-token:gh-token@github.com") {
		t.Errorf("creds content = %q", string(body))
	}
	info, err := os.Stat(creds)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Errorf("creds mode = %v, want 0600", info.Mode().Perm())
	}
}

func TestNoneLevelWiresNoCredentials(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	rec := &recordingRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	lines := rec.lines()
	if !anyLine(lines, "safe.directory") {
		t.Errorf("safe.directory not set: %v", lines)
	}
	if anyLine(lines, "credential.helper") {
		t.Errorf("credential.helper should not be wired: %v", lines)
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}

func TestEmptyTokenWiresNoCredentials(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	cfg.GhToken = "" // rw but no token -> identity only
	rec := &recordingRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if anyLine(rec.lines(), "credential.helper") {
		t.Errorf("credential.helper should not be wired without a token")
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}
