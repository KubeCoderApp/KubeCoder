package setup

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	wexec "github.com/KubeCoderApp/KubeCoder/worker/internal/exec"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// The github-auth tests below run REAL git (per the real-implementation testing policy): the step
// drives the production wexec.OSRunner and reads and writes a scratch ~/.gitconfig under t.TempDir().
// What that buys over the argv-scripted fake it replaces is git's own read semantics — above all the
// exit-1-means-absent convention the whole read-before-write design rests on (D109, D1.3) — plus two
// proofs a fake cannot make: a stranded ~/.gitconfig.lock really does fail a write, so "the
// already-configured re-run issues none" stops being symbolic, and `--replace-all` really does
// collapse a multi-value safe.directory list, so the membership scan's suppression is visible in the
// config afterwards.
//
// No test may touch the operator's own git config: production overrides HOME for these invocations
// (github.go:25-34) and scratchHome clears everything that outranks it.

// configPath is the global config `git config --global` resolves to under home.
func configPath(home string) string { return filepath.Join(home, ".gitconfig") }

// scratchHome returns the HOME for one real-git test, wired so `git config --global` can only resolve
// inside it. GIT_CONFIG_GLOBAL and an XDG global config both OUTRANK HOME, so either one left in
// place would send the step's writes to the operator's own config. The identity vars are set
// explicitly because envOr feeds them straight into the step and the sandbox exports them; an empty
// value selects the built-in default.
func scratchHome(t *testing.T, userName, userEmail string) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, "xdg"))
	t.Setenv("GIT_USER_NAME", userName)
	t.Setenv("GIT_USER_EMAIL", userEmail)
	unsetEnv(t, "GIT_CONFIG_GLOBAL")
	return home
}

// unsetEnv removes key for the duration of the test, restoring it afterwards (t.Setenv only sets).
func unsetEnv(t *testing.T, key string) {
	t.Helper()
	old, ok := os.LookupEnv(key)
	if !ok {
		return
	}
	os.Unsetenv(key)
	t.Cleanup(func() { os.Setenv(key, old) })
}

// realGitRunner is the production wexec.OSRunner with a recorder in front: every spec runs for real —
// real git, real exit codes, real output — and is also kept, so the read-before-write assertions can
// ask which invocations the step issued. It substitutes nothing.
type realGitRunner struct{ specs []wexec.Spec }

func (r *realGitRunner) Run(spec wexec.Spec) (string, error) {
	r.specs = append(r.specs, spec)
	return wexec.OSRunner{}.Run(spec)
}

func (r *realGitRunner) lines() []string {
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

// gitConfigValues reports what git stores for key in the scratch config, read through an explicit
// --file so the read cannot inherit the same HOME resolution the writes are under test for: a write
// that missed the scratch home shows up here as an absent key. Git's exit 1 is the absent signal,
// including for a config file that was never created.
func gitConfigValues(t *testing.T, home, key string) []string {
	t.Helper()
	out, err := exec.Command("git", "config", "--file", configPath(home), "--get-all", key).Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() == 1 {
			return nil
		}
		t.Fatalf("read %s from the scratch config: %v", key, err)
	}
	return strings.Split(strings.TrimSuffix(string(out), "\n"), "\n")
}

// gitConfigValue is gitConfigValues for a key the step writes single-valued ("" when absent).
func gitConfigValue(t *testing.T, home, key string) string {
	t.Helper()
	got := gitConfigValues(t, home, key)
	if len(got) == 0 {
		return ""
	}
	if len(got) != 1 {
		t.Fatalf("%s holds %d values (%v), want one", key, len(got), got)
	}
	return got[0]
}

// seedGitConfig writes the scratch config's PRE-state with real git — the state the step's reads then
// find. It addresses the file directly rather than through HOME, so the file the seed builds and the
// file the step resolves are the same file only if production's HOME override works.
func seedGitConfig(t *testing.T, home string, args ...string) {
	t.Helper()
	cmd := exec.Command("git", append([]string{"config", "--file", configPath(home)}, args...)...)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("seed git config %v: %v\n%s", args, err, out)
	}
}

// alreadyWired seeds the scratch config into exactly the state WireGithubAuth wants, so every
// read-before-write gate finds its value already current.
func alreadyWired(t *testing.T, home string) {
	t.Helper()
	seedGitConfig(t, home, "--replace-all", "safe.directory", "*")
	seedGitConfig(t, home, "user.name", defaultGitUserName)
	seedGitConfig(t, home, "user.email", defaultGitUserEmail)
	seedGitConfig(t, home, "credential.helper", "store")
}

// assertScratchOriginOnly asserts that, under the env the step itself runs git with, every global
// config entry git can see comes from the scratch home. Git's global scope is two files, not one: it
// falls back to $XDG_CONFIG_HOME/git/config when ~/.gitconfig does not exist, and writes there too,
// so an unconfigured home is exactly where a stray XDG_CONFIG_HOME would capture the step's writes.
func assertScratchOriginOnly(t *testing.T, cfg *config.Config) {
	t.Helper()
	out, err := (wexec.OSRunner{}).Run(wexec.Spec{
		Args: []string{"git", "config", "--global", "--list", "--show-origin"},
		Env:  gitEnv(cfg),
	})
	if err != nil {
		t.Fatalf("list the global config the step sees: %v", err)
	}
	want := "file:" + configPath(cfg.Home)
	for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
		origin, _, ok := strings.Cut(line, "\t")
		if !ok || origin != want {
			t.Errorf("the step's global config carries %q, from %q — want everything from %q", line, origin, want)
		}
	}
}

// TS-01-01 (WK-01/WK-02): a re-run over an already-configured global config issues NO
// `git config --global` write — only `--get`/`--get-all` reads — and leaves the config file
// byte-identical. Every gate's "already current" verdict here is real git's own output and exit code.
func TestIdempotentNoWritesWhenAlreadySet(t *testing.T) {
	home := scratchHome(t, "", "")
	alreadyWired(t, home)
	before, err := os.ReadFile(configPath(home))
	if err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	if anyConfigWrite(rec.specs) {
		t.Errorf("a git config --global write was issued despite already-set config: %v", rec.lines())
	}
	after, err := os.ReadFile(configPath(home))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Errorf("the global config changed:\nbefore %q\nafter  %q", before, after)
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

// TS-01-02 (WK-02): the already-set setup PLUS a stranded ~/.gitconfig.lock. Real git refuses to write
// while that lock exists ("could not lock config file", exit 255), so the step completing at all is
// the proof that it attempted no write — the case the fake could only make symbolically. Its mirror
// is TestGenuineWriteErrorPropagates: same stranded lock, opposite outcome, because there the reads
// find work to do.
func TestStrandedLockDoesNotBlockWhenAlreadySet(t *testing.T) {
	home := scratchHome(t, "", "")
	alreadyWired(t, home)
	lock := configPath(home) + ".lock"
	if err := os.WriteFile(lock, []byte("stale"), 0o600); err != nil {
		t.Fatal(err)
	}

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth with a stranded lock: %v", err)
	}
	if anyConfigWrite(rec.specs) {
		t.Errorf("a git config --global write was issued (it would have contended on the lock): %v", rec.lines())
	}
	// The lock is left in place — the step does not manage it (scope boundary).
	if _, err := os.Stat(lock); err != nil {
		t.Errorf(".gitconfig.lock should be left untouched: %v", err)
	}
}

// TS-01-03 (RE-01): when the keys are absent or hold the wrong value the writes ARE issued, and what
// real git ends up storing is the assertion — safe.directory=*, the GIT_USER_NAME / GIT_USER_EMAIL
// overrides, and credential.helper=store over a wrong pre-existing value.
func TestGenuineWritesWhenAbsentOrWrong(t *testing.T) {
	home := scratchHome(t, "Custom Name", "custom@example.com")
	seedGitConfig(t, home, "credential.helper", "cache") // present but WRONG -> must be rewritten

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	for _, want := range []struct{ key, value string }{
		{"safe.directory", "*"},
		{"user.name", "Custom Name"},
		{"user.email", "custom@example.com"},
		{"credential.helper", "store"},
	} {
		if got := gitConfigValue(t, home, want.key); got != want.value {
			t.Errorf("%s = %q in the env's global config, want %q: %v", want.key, got, want.value, rec.lines())
		}
	}
}

// TS-01-04 (WK-01 / D1.2): a multi-value safe.directory list that already contains `*` suppresses the
// --replace-all write. Real `--get-all` output — several lines, the `*` not first — is what the
// membership scan reads, and the list afterwards is the second half of the proof: --replace-all
// collapses the list to a single value, so an unsuppressed write shows up as the siblings vanishing.
func TestMultiValueSafeDirectoryDetectsWildcard(t *testing.T) {
	home := scratchHome(t, "", "")
	alreadyWired(t, home)
	seedGitConfig(t, home, "--replace-all", "safe.directory", "/work")
	seedGitConfig(t, home, "--add", "safe.directory", "*")
	seedGitConfig(t, home, "--add", "safe.directory", "/foo")

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if wroteConfig(rec.specs, "safe.directory") {
		t.Errorf("safe.directory --replace-all issued despite `*` present in a multi-value list: %v", rec.lines())
	}
	want := []string{"/work", "*", "/foo"}
	if got := gitConfigValues(t, home, "safe.directory"); !slices.Equal(got, want) {
		t.Errorf("safe.directory = %v, want %v left untouched", got, want)
	}
}

// A multi-value safe.directory list WITHOUT `*` must still write — the membership test is exact. Real
// git then collapses the list to the single `*` the step asked for, which is the point of
// --replace-all rather than --add.
func TestMultiValueSafeDirectoryWritesWhenWildcardMissing(t *testing.T) {
	home := scratchHome(t, "", "")
	alreadyWired(t, home)
	seedGitConfig(t, home, "--replace-all", "safe.directory", "/work")
	seedGitConfig(t, home, "--add", "safe.directory", "/foo")

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if !anyLine(rec.lines(), "--replace-all safe.directory *") {
		t.Errorf("safe.directory=* not written when `*` is absent from the multi-value list: %v", rec.lines())
	}
	if got := gitConfigValues(t, home, "safe.directory"); !slices.Equal(got, []string{"*"}) {
		t.Errorf("safe.directory = %v after the write, want [*]", got)
	}
}

// TS-01-05 (RE-02): rw + a non-empty token over an unconfigured home ⇒ the identity DEFAULTS land
// (nothing exported), safe.directory=*, credential.helper=store, and ~/.git-credentials at mode 0600
// in the x-access-token form. This is also where the scratch-home isolation is asserted: an
// unconfigured home is the state in which git will reach for a second global location, so it is the
// one case where a write could still land outside the env's own home.
func TestRwWiresCredentialStore(t *testing.T) {
	home := scratchHome(t, "", "")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	for _, want := range []struct{ key, value string }{
		{"safe.directory", "*"},
		{"user.name", defaultGitUserName},
		{"user.email", defaultGitUserEmail},
		{"credential.helper", "store"},
	} {
		if got := gitConfigValue(t, home, want.key); got != want.value {
			t.Errorf("%s = %q in the env's global config, want %q: %v", want.key, got, want.value, rec.lines())
		}
	}
	assertScratchOriginOnly(t, cfg)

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
	home := scratchHome(t, "", "")
	alreadyWired(t, home)

	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	rec := &realGitRunner{}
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

// TS-01-06 (RE-02): level none writes no credentials and never touches credential.helper — the key is
// absent from the env's global config afterwards, and the step neither read nor wrote it.
func TestNoneLevelWiresNoCredentials(t *testing.T) {
	home := scratchHome(t, "", "")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}

	if got := gitConfigValue(t, home, "safe.directory"); got != "*" {
		t.Errorf("safe.directory = %q, want * (the identity half runs at every level): %v", got, rec.lines())
	}
	if anyLine(rec.lines(), "credential.helper") {
		t.Errorf("credential.helper should not be touched (no read, no write): %v", rec.lines())
	}
	if got := gitConfigValues(t, home, "credential.helper"); got != nil {
		t.Errorf("credential.helper = %v in the global config, want absent", got)
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}

// TS-01-06 (RE-02): rw with an empty token writes no credentials and issues no credential.helper.
func TestEmptyTokenWiresNoCredentials(t *testing.T) {
	home := scratchHome(t, "", "")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	cfg.GhToken = "" // rw but no token -> identity only
	rec := &realGitRunner{}
	if err := WireGithubAuth(cfg, rec); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if anyLine(rec.lines(), "credential.helper") {
		t.Errorf("credential.helper should not be touched without a token: %v", rec.lines())
	}
	if got := gitConfigValues(t, home, "credential.helper"); got != nil {
		t.Errorf("credential.helper = %v in the global config, want absent", got)
	}
	if _, err := os.Stat(filepath.Join(home, ".git-credentials")); !os.IsNotExist(err) {
		t.Errorf(".git-credentials should not exist")
	}
}

// RE-01: a genuine WRITE error propagates (it is not swallowed the way a read error is). Real git
// supplies the failure: a stranded ~/.gitconfig.lock over a config that still NEEDS its writes makes
// the very first `git config --global` exit non-zero. The mirror of
// TestStrandedLockDoesNotBlockWhenAlreadySet — same lock, opposite outcome.
func TestGenuineWriteErrorPropagates(t *testing.T) {
	home := scratchHome(t, "", "")
	if err := os.WriteFile(configPath(home)+".lock", []byte("stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "rw", Home: home})
	if err := WireGithubAuth(cfg, &realGitRunner{}); err == nil {
		t.Errorf("WireGithubAuth should propagate a genuine git config write error")
	}
}

// seedGlobalIgnore writes the scratch home's global excludes file with content.
func seedGlobalIgnore(t *testing.T, home, content string) {
	t.Helper()
	path := globalIgnorePath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

// readGlobalIgnore returns the scratch home's global excludes file.
func readGlobalIgnore(t *testing.T, home string) string {
	t.Helper()
	data, err := os.ReadFile(globalIgnorePath(home))
	if err != nil {
		t.Fatalf("read the global git ignore: %v", err)
	}
	return string(data)
}

// A home with no ~/.config/git/ignore gets one holding __pycache__/.
func TestGlobalIgnoreCreatedWhenAbsent(t *testing.T) {
	home := scratchHome(t, "", "")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	if err := WireGithubAuth(cfg, &realGitRunner{}); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if got, want := readGlobalIgnore(t, home), "__pycache__/\n"; got != want {
		t.Errorf("global git ignore = %q, want %q", got, want)
	}
}

// An existing ignore file without the entry gets it appended, and every line already there — Claude
// Code's own, here with no trailing newline — is kept as it was.
func TestGlobalIgnoreAppendKeepsExistingLines(t *testing.T) {
	home := scratchHome(t, "", "")
	seedGlobalIgnore(t, home, "**/.claude/settings.local.json")
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	if err := WireGithubAuth(cfg, &realGitRunner{}); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if got, want := readGlobalIgnore(t, home), "**/.claude/settings.local.json\n__pycache__/\n"; got != want {
		t.Errorf("global git ignore = %q, want %q", got, want)
	}
}

// An ignore file that already lists __pycache__/ is left byte-identical.
func TestGlobalIgnoreNoWriteWhenPresent(t *testing.T) {
	home := scratchHome(t, "", "")
	before := "**/.claude/settings.local.json\n__pycache__/\n*.swp\n"
	seedGlobalIgnore(t, home, before)
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{GithubLevel: "none", Home: home})
	if err := WireGithubAuth(cfg, &realGitRunner{}); err != nil {
		t.Fatalf("WireGithubAuth: %v", err)
	}
	if got := readGlobalIgnore(t, home); got != before {
		t.Errorf("global git ignore changed:\nbefore %q\nafter  %q", before, got)
	}
}
