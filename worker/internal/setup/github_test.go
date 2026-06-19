package setup

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// recordingRunner captures command specs without running a real binary.
type recordingRunner struct {
	specs []wexec.Spec
	fail  bool
}

func (r *recordingRunner) Run(spec wexec.Spec) error {
	r.specs = append(r.specs, spec)
	if r.fail {
		return os.ErrInvalid
	}
	return nil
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
	cfg.GhToken = "" // ro/rw but no token -> identity only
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
