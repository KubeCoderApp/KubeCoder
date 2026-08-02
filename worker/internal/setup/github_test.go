package setup

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
)

// recordingRunner captures command specs without running a real binary. It can script per-call
// combined output (outputs) and per-call failure (failAt holds the zero-based call indexes that
// should return an error); fail makes every call fail. Calls beyond the scripted slices succeed with
// an empty output. (Shared with advisory_test.go, whose call sequence is fixed/index-stable; the
// github read-before-write tests use the argv-keyed gitConfigRunner below instead, since the
// read-then-write refactor reorders the call sequence — plan-review Minor-3.)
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

// gitConfigRunner drives the github-auth read-before-write tests. Because the refactor interleaves
// `git config --global --get`/`--get-all` reads with the writes, per-call output / failure is keyed
// by ARGV SHAPE rather than by absolute call index (which the refactor reorders — plan-review
// Minor-3): readOutputs maps a recognised read key (the `safe.directory` / `user.name` / `user.email`
// / `credential.helper` read) to the value that read returns; readFails marks reads that should error
// (modelling an absent key → git exit 1). A read whose key is in neither map succeeds with empty
// output (the absent signal). Writes always succeed unless writeFail is set.
type gitConfigRunner struct {
	specs       []wexec.Spec
	readOutputs map[string]string
	readFails   map[string]bool
	writeFail   bool
}

// readKey returns the config key a `git config --global --get`/`--get-all <key>` read targets, or
// "" when the spec is not a read (i.e. it is a write).
func readKey(args []string) string {
	if len(args) < 5 || args[0] != "git" || args[1] != "config" || args[2] != "--global" {
		return ""
	}
	if args[3] == "--get" || args[3] == "--get-all" {
		return args[4]
	}
	return ""
}

func (r *gitConfigRunner) Run(spec wexec.Spec) (string, error) {
	r.specs = append(r.specs, spec)
	if key := readKey(spec.Args); key != "" {
		if r.readFails[key] {
			return "", os.ErrInvalid
		}
		return r.readOutputs[key], nil
	}
	// A write.
	if r.writeFail {
		return "", os.ErrInvalid
	}
	return "", nil
}

func (r *gitConfigRunner) lines() []string {
	out := make([]string, 0, len(r.specs))
	for _, s := range r.specs {
		out = append(out, strings.Join(s.Args, " "))
	}
	return out
}

// wroteConfig reports whether a `git config --global` WRITE was issued for key — i.e. a spec that is
// a `git config --global` invocation, is NOT a `--get`/`--get-all` read, and names key. This is the
// argv-shape predicate the read-before-write assertions use instead of fragile call indices.
func wroteConfig(specs []wexec.Spec, key string) bool {
	for _, s := range specs {
		a := s.Args
		if len(a) < 4 || a[0] != "git" || a[1] != "config" || a[2] != "--global" {
			continue
		}
		if readKey(a) != "" {
			continue // a read, not a write
		}
		for _, tok := range a[3:] {
			if tok == key {
				return true
			}
		}
	}
	return false
}

// anyConfigWrite reports whether ANY `git config --global` write (non-read) was issued.
func anyConfigWrite(specs []wexec.Spec) bool {
	for _, s := range specs {
		a := s.Args
		if len(a) < 4 || a[0] != "git" || a[1] != "config" || a[2] != "--global" {
			continue
		}
		if readKey(a) == "" {
			return true
		}
	}
	return false
}

// alreadySet scripts the gitConfigRunner so every read returns the already-current desired value:
// safe.directory contains `*`, the identity matches the defaults, credential.helper is `store`.
// It clears GIT_USER_NAME / GIT_USER_EMAIL first: those override the defaults the reads are scripted
// with (github.go:envOr), and a dev environment may export them, which would make the scripted
// identity stale and provoke the very write these tests assert never happens.
func alreadySet(t *testing.T) *gitConfigRunner {
	t.Setenv("GIT_USER_NAME", "")
	t.Setenv("GIT_USER_EMAIL", "")
	return &gitConfigRunner{readOutputs: map[string]string{
		"safe.directory":    "*",
		"user.name":         defaultGitUserName,
		"user.email":        defaultGitUserEmail,
		"credential.helper": "store",
	}}
}

// TS-01-01 (WK-01/WK-02): with every read returning the already-set desired value the step issues
// NO `git config --global` write — only `--get`/`--get-all` reads appear — and returns nil.
func TestIdempotentNoWritesWhenAlreadySet(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := alreadySet(t)
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if anyConfigWrite(rec.specs) {
		t.Errorf("a git config --global write was issued despite already-set config: %v", rec.lines())
	}
	// The reads DID happen (so the gating is real, not skipped).
	if !anyLine(rec.lines(), "--get-all safe.directory") {
		t.Errorf("safe.directory was not read: %v", rec.lines())
	}
	if !anyLine(rec.lines(), "--get user.name") || !anyLine(rec.lines(), "--get user.email") {
		t.Errorf("identity was not read: %v", rec.lines())
	}
	if !anyLine(rec.lines(), "--get credential.helper") {
		t.Errorf("credential.helper was not read: %v", rec.lines())
	}
}

// TS-01-02 (WK-02): the already-set setup PLUS a pre-existing ~/.gitconfig.lock in the temp home
// still completes with no config write — symbolic proof that the lock-contending write path is
// never taken (the recordingRunner takes no real lock).
func TestStrandedLockDoesNotBlockWhenAlreadySet(t *testing.T) {
	home := t.TempDir()
	if err := os.WriteFile(filepath.Join(home, ".gitconfig.lock"), []byte("stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := alreadySet(t)
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth with a stranded lock: %v", err)
	}
	if anyConfigWrite(rec.specs) {
		t.Errorf("a git config --global write was issued (would contend on the stranded lock): %v", rec.lines())
	}
	// The lock is left in place — the step does not manage it (scope boundary).
	if _, err := os.Stat(filepath.Join(home, ".gitconfig.lock")); err != nil {
		t.Errorf(".gitconfig.lock should be left untouched: %v", err)
	}
}

// TS-01-03 (RE-01): when the reads report the keys absent/wrong the correct writes ARE issued —
// safe.directory=*, user.name, user.email — honouring the GIT_USER_NAME / GIT_USER_EMAIL overrides.
func TestGenuineWritesWhenAbsentOrWrong(t *testing.T) {
	t.Setenv("GIT_USER_NAME", "Custom Name")
	t.Setenv("GIT_USER_EMAIL", "custom@example.com")

	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	// safe.directory + identity reads error (absent); credential.helper read returns a WRONG value.
	rec := &gitConfigRunner{
		readFails:   map[string]bool{"safe.directory": true, "user.name": true, "user.email": true},
		readOutputs: map[string]string{"credential.helper": "cache"},
	}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	lines := rec.lines()
	if !anyLine(lines, "--replace-all safe.directory *") {
		t.Errorf("safe.directory=* not written when absent: %v", lines)
	}
	if !anyLine(lines, "git config --global user.name Custom Name") {
		t.Errorf("user.name override not written: %v", lines)
	}
	if !anyLine(lines, "git config --global user.email custom@example.com") {
		t.Errorf("user.email override not written: %v", lines)
	}
	if !wroteConfig(rec.specs, "credential.helper") {
		t.Errorf("credential.helper=store not written when the read returned a wrong value: %v", lines)
	}
}

// TS-01-04 (WK-01 / D1.2): a multi-value safe.directory read that already contains `*` (e.g.
// `*\n/work\n/foo`) must suppress the --replace-all write — the membership test detects `*` across
// the multi-value list. This is the load-bearing guard against re-taking the lock every start.
func TestMultiValueSafeDirectoryDetectsWildcard(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := alreadySet(t)
	rec.readOutputs["safe.directory"] = "*\n/work\n/foo"
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if wroteConfig(rec.specs, "safe.directory") {
		t.Errorf("safe.directory --replace-all issued despite `*` present in a multi-value list: %v", rec.lines())
	}
}

// A multi-value safe.directory list WITHOUT `*` must still write — the membership test is exact.
func TestMultiValueSafeDirectoryWritesWhenWildcardMissing(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := alreadySet(t)
	rec.readOutputs["safe.directory"] = "/work\n/foo"
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if !anyLine(rec.lines(), "--replace-all safe.directory *") {
		t.Errorf("safe.directory=* not written when `*` is absent from the multi-value list: %v", rec.lines())
	}
}

// TS-01-05 (RE-02): rw + a non-empty token + credential.helper read absent ⇒ ~/.git-credentials at
// mode 0600 in the x-access-token form (unconditional write) AND credential.helper=store written.
func TestRwWiresCredentialStore(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &gitConfigRunner{} // all reads return empty/absent -> writes needed
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	lines := rec.lines()
	if !wroteConfig(rec.specs, "safe.directory") {
		t.Errorf("safe.directory not set: %v", lines)
	}
	if !wroteConfig(rec.specs, "user.name") {
		t.Errorf("user.name not set: %v", lines)
	}
	if !wroteConfig(rec.specs, "user.email") {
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

// TS-01-05 (RE-02): when credential.helper is ALREADY `store`, the ~/.git-credentials write still
// happens (unconditional, D1.1) but NO credential.helper write is issued (read-before-write).
func TestRwSkipsCredentialHelperWriteWhenAlreadyStore(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := alreadySet(t)
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if wroteConfig(rec.specs, "credential.helper") {
		t.Errorf("credential.helper write issued despite it already being `store`: %v", rec.lines())
	}
	// The credentials file is still (unconditionally) written so a rotated token is absorbed.
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); err != nil {
		t.Errorf("~/.git-credentials should be written unconditionally: %v", err)
	}
}

// TS-01-06 (RE-02): level none writes no credentials and issues no credential.helper line.
func TestNoneLevelWiresNoCredentials(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	rec := &gitConfigRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	lines := rec.lines()
	if !wroteConfig(rec.specs, "safe.directory") {
		t.Errorf("safe.directory not set: %v", lines)
	}
	if anyLine(lines, "credential.helper") {
		t.Errorf("credential.helper should not be touched (no read, no write): %v", lines)
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}

// TS-01-06 (RE-02): rw with an empty token writes no credentials and issues no credential.helper.
func TestEmptyTokenWiresNoCredentials(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	cfg.GhToken = "" // rw but no token -> identity only
	rec := &gitConfigRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if anyLine(rec.lines(), "credential.helper") {
		t.Errorf("credential.helper should not be touched without a token: %v", rec.lines())
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}

// RE-01: a genuine WRITE error still propagates (it is not swallowed like a read error).
func TestGenuineWriteErrorPropagates(t *testing.T) {
	home := t.TempDir()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &gitConfigRunner{writeFail: true} // reads succeed-empty (write needed), writes error
	if err := WireGithubAuth(cfg, rec); err == nil {
		t.Errorf("WireGithubAuth should propagate a genuine git config write error")
	}
}
