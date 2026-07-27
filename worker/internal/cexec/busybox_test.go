package cexec

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// WK-04 — a REAL-busybox exercise of the shell-invocation forms cexec assembles. It self-provisions a
// pinned static busybox into t.TempDir(), verifies its sha256, and feeds the PURE-builder body strings
// (assembleBody, shell=sh) to a locally spawned real busybox `sh`, asserting on real stdout. This
// covers the one hard-to-fake surface — the tool image's `sh` — that the seam-faked k8s exec cannot
// prove (fake-only-what-we-don't-control; the interim external-surface-probe floor in
// docs/conventions/real-implementation-testing.md).
//
// Boundary (important): this does NOT go through Run/Deps.Exec (the k8s exec seam is faked, LV-only) —
// it runs the assembled body under a locally spawned busybox `sh`. It exercises ONLY the
// shell-invocation seam and must NOT assert passwd/HOME/skip-parity semantics against local busybox:
// the sandbox has a host `getent` on PATH and a uid-1000 passwd entry, so the passwd proxy reports
// PASSWD_OK locally even though kaniko:debug would report missing — a sandbox artifact, not the kaniko
// environment. Those semantics live on the faked-probe unit tests (TestInterpretPreflight and the
// TS-03 Run tests). The assertions below are shaped from real captured output, re-confirmed in the
// sandbox on 2026-07-05 (see plan.md's External-surface probe log).
//
// PATH resolution (WK-04 CI fix): the assertions that `build.sh` resolves on PATH model the REAL
// kaniko:debug env — build.sh resolves because its directory is on the PATH the LOGIN shell ends up
// with, NOT because an ambient injected PATH happened to survive the login profile. busybox `ash -l`
// sources /etc/profile FIRST then $HOME/.profile LAST, so runLC stages a $HOME/.profile (the test
// controls HOME) that FIRST resets PATH — mirroring the Debian golang:1.24-bookworm /etc/profile that
// clobbered the injected env PATH in CI build #139 — THEN prepends the stub-tool dir (mirroring
// /usr/local/bin/build.sh on the container PATH). The spawned command's ambient PATH deliberately
// EXCLUDES that dir (ambientPATH), so build.sh is resolvable ONLY via the PATH the profile
// establishes. That way the "login profile clobbers PATH, then the build-tool dir is re-established"
// path is walked on EVERY run — sandbox and CI alike, regardless of the host /etc/profile (the
// sandbox's has no PATH line) — so the test cannot false-green the way build #139 did.

const (
	busyboxURL = "https://busybox.net/downloads/binaries/1.35.0-x86_64-linux-musl/busybox"
	// busyboxSHA256 is the pinned sha256 of the static x86_64-linux-musl busybox 1.35.0, re-captured
	// by re-downloading in the sandbox. A mismatch is a HARD failure (we refuse to run an unverified
	// binary), never a skip.
	busyboxSHA256 = "6e123e7f3202a8c1e9b1f94d8941580a25135382b99e8d3e34fb858bba311348"

	heredocMarker = "HEREDOC_OK"
	wrapMarker    = "WRAP_PRE"
)

// provisionBusybox downloads the pinned static busybox into t.TempDir(), verifies its sha256, makes it
// executable, and stages a self-contained bin directory: the busybox binary, a `sh` symlink to it (so
// argv[0] is `sh`, faithful to a container's /bin/sh → busybox), plus stub `build.sh` and `wrap.sh`
// helpers. It returns the path to the `sh` symlink and the bin directory (established on PATH by the
// login profile runLC stages, so the inner PATH-resolved `sh` in the wrapper heredoc form is ALSO
// busybox). Any download or checksum failure is
// a HARD test failure (t.Fatal) — never t.Skip: the test must actually run wherever the suite runs.
func provisionBusybox(t *testing.T) (shPath, binDir string) {
	t.Helper()
	binDir = t.TempDir()
	bbPath := filepath.Join(binDir, "busybox")

	resp, err := http.Get(busyboxURL)
	if err != nil {
		t.Fatalf("busybox download failed (network is REQUIRED — do NOT skip): %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("busybox download HTTP %d from %s (network is REQUIRED — do NOT skip)", resp.StatusCode, busyboxURL)
	}
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading busybox body: %v", err)
	}
	sum := sha256.Sum256(data)
	if got := hex.EncodeToString(sum[:]); got != busyboxSHA256 {
		t.Fatalf("busybox sha256 = %s, want the pinned %s (refusing to run against an unverified binary)", got, busyboxSHA256)
	}
	if err := os.WriteFile(bbPath, data, 0o755); err != nil {
		t.Fatalf("writing busybox: %v", err)
	}

	shPath = filepath.Join(binDir, "sh")
	// A relative symlink within binDir (mirrors a container's /bin/sh → busybox); busybox dispatches
	// to the sh applet from argv[0]'s basename.
	if err := os.Symlink("busybox", shPath); err != nil {
		t.Fatalf("symlinking sh -> busybox: %v", err)
	}

	// A stub build.sh that echoes a marker with its first arg (proves PATH resolution of the command).
	writeStub(t, filepath.Join(binDir, "build.sh"), "#!/bin/sh\necho \"BUILD_OK ctx=$1\"\n")
	// A stub wrap.sh that prints a pre-marker then exec "$@"s — a faithful activation-wrapper shape.
	writeStub(t, filepath.Join(binDir, "wrap.sh"), "#!/bin/sh\necho "+wrapMarker+"\nexec \"$@\"\n")
	return shPath, binDir
}

func writeStub(t *testing.T, path, body string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(body), 0o755); err != nil {
		t.Fatalf("writing stub %s: %v", path, err)
	}
}

// debianResetPATH is the PATH the Debian golang:1.24-bookworm /etc/profile sets — it RESETS PATH,
// which is what clobbered the injected env PATH in CI build #139. The test's own $HOME/.profile
// replays this reset FIRST (it deliberately EXCLUDES binDir) so the reset-then-restore path is walked
// on every run, regardless of the host /etc/profile.
const debianResetPATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

// ambientPATH is the PATH handed to the spawned busybox `sh -lc` command. It deliberately EXCLUDES
// binDir, so `build.sh` is resolvable ONLY via the PATH the login profile establishes — never via an
// ambient injected PATH surviving the login profile (the false-green root cause of CI build #139).
const ambientPATH = "/usr/bin:/bin"

// runLC runs `<sh> -lc <body>` as a LOGIN shell against a private HOME whose $HOME/.profile
// establishes binDir on PATH, requiring rc==0 and returning combined stdout+stderr. This is the exact
// outer invocation cexec's real exec seam performs (Command = [<shell>, -lc, <body>]), only against a
// locally spawned busybox instead of the faked k8s exec. The child env sets HOME and PATH explicitly
// (ambientPATH, which excludes binDir), so `build.sh` resolves solely through the profile — faithful
// to the real kaniko:debug env where build.sh sits on the login shell's PATH, and robust to a
// PATH-resetting login profile.
func runLC(t *testing.T, shPath, binDir, body string) string {
	t.Helper()
	home := t.TempDir()
	writeProfile(t, home, binDir)
	cmd := exec.Command(shPath, "-lc", body)
	cmd.Env = childEnv(map[string]string{"HOME": home, "PATH": ambientPATH})
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("busybox `sh -lc <body>` failed: %v\nbody=%q\noutput=%q", err, body, out)
	}
	return string(out)
}

// writeProfile stages the login shell's $HOME/.profile so that build.sh resolves the way it does in
// the real kaniko:debug env: via the PATH the login shell ends up with, NOT via an ambient injected
// PATH that happened to survive. busybox `ash -l` sources /etc/profile FIRST then $HOME/.profile LAST,
// so this file wins over any /etc/profile PATH reset. It RESETS PATH first (mirroring the Debian
// /etc/profile that clobbered CI build #139) THEN prepends binDir (mirroring /usr/local/bin/build.sh
// on the container PATH), both exported — so the reset-then-restore path is walked on EVERY run,
// sandbox and CI alike, and the test cannot false-green on a benign host /etc/profile.
func writeProfile(t *testing.T, home, binDir string) {
	t.Helper()
	// binDir is single-quoted so a TMPDIR with a space or shell metacharacter can't misparse the
	// line; $PATH stays outside the quotes so it still expands. debianResetPATH is a constant literal,
	// so its line needs no quoting.
	profile := "PATH=" + debianResetPATH + "\nexport PATH\n" +
		"PATH='" + binDir + "':$PATH\nexport PATH\n"
	if err := os.WriteFile(filepath.Join(home, ".profile"), []byte(profile), 0o644); err != nil {
		t.Fatalf("writing .profile: %v", err)
	}
}

// childEnv returns os.Environ() with the given keys set to the given values, dropping any pre-existing
// entry for those keys first — so the override is unambiguous rather than relying on duplicate-key
// last-wins precedence when appending to os.Environ().
func childEnv(overrides map[string]string) []string {
	var env []string
	for _, kv := range os.Environ() {
		key := kv
		if i := strings.IndexByte(kv, '='); i >= 0 {
			key = kv[:i]
		}
		if _, ok := overrides[key]; ok {
			continue
		}
		env = append(env, kv)
	}
	for k, v := range overrides {
		env = append(env, k+"="+v)
	}
	return env
}

// TS-05-01: the login command form — assembleBody's `cd '<t>' && build.sh --context=/work/x` under
// `sh -lc`, with a stub build.sh on PATH — runs cleanly and resolves build.sh on PATH.
func TestBusyboxLoginCommandForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"build.sh", "--context=/work/x"}},
		work, "", toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	if !attachStdin {
		t.Error("command form should report attachStdin=true")
	}

	out := runLC(t, shPath, binDir, body)
	if !strings.Contains(out, "BUILD_OK ctx=--context=/work/x") {
		t.Errorf("stdout = %q, want the build.sh marker BUILD_OK ctx=--context=/work/x", out)
	}
}

// D191: the argv-exact round-trip proven against REAL busybox sh — an argument carrying a space,
// a single quote, shell metacharacters, and a `$VAR` reference arrives at the remote command as ONE
// literal argv word (no re-splitting, no expansion). build.sh echoes its $1, so the marker IS the
// received argv word.
func TestBusyboxArgvRoundTrip(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()

	hostile := `a b'c && rm $(id) $HOME`
	body, _, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"build.sh", hostile}},
		work, "", toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	out := runLC(t, shPath, binDir, body)
	if !strings.Contains(out, "BUILD_OK ctx="+hostile) {
		t.Errorf("stdout = %q, want the hostile argument as ONE literal argv word: BUILD_OK ctx=%s", out, hostile)
	}
}

// D191: the field-report incident — `cexec tool sh -c 'exit 7'` must exit 7. Under the retired
// flattening it collapsed to `sh -c exit 7` ($0=7, exit 0); argv-exact quoting preserves the
// wrapper, and the remote exit code passes through the `-lc` body.
func TestBusyboxShCExitCode(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()

	body, _, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"sh", "-c", "exit 7"}},
		work, "", toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	home := t.TempDir()
	writeProfile(t, home, binDir)
	cmd := exec.Command(shPath, "-lc", body)
	cmd.Env = childEnv(map[string]string{"HOME": home, "PATH": ambientPATH})
	out, err := cmd.CombinedOutput()
	var exitErr *exec.ExitError
	if !errors.As(err, &exitErr) {
		t.Fatalf("`sh -c 'exit 7'` body err = %v (output %q), want an ExitError", err, out)
	}
	if code := exitErr.ExitCode(); code != 7 {
		t.Errorf("exit code = %d, want 7 (the inner sh -c wrapper must not collapse)", code)
	}
}

// TS-05-02: the no-wrapper -s form — assembleBody's multi-line `cd '<t>'\n<script>` run via `sh -lc`
// — is accepted by busybox sh and resolves build.sh on PATH.
func TestBusyboxNoWrapperScriptForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("echo S_LINE_OK pwd=$(pwd)\nbuild.sh --context=/work/z\n")},
		Invocation{Container: "kaniko", ScriptStdin: true},
		work, "", toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	if attachStdin {
		t.Error("-s form should report attachStdin=false (stdin consumed into the body)")
	}

	out := runLC(t, shPath, binDir, body)
	if !strings.Contains(out, "S_LINE_OK pwd="+work) {
		t.Errorf("stdout = %q, want the script marker S_LINE_OK pwd=%s", out, work)
	}
	if !strings.Contains(out, "BUILD_OK ctx=--context=/work/z") {
		t.Errorf("stdout = %q, want the build.sh marker after the script's own line", out)
	}
}

// TS-05-03: busybox `sh -s` reads a script from stdin — the inner-shell stdin mechanism the wrapper
// heredoc form relies on. Fed directly (not through assembleBody) to prove the seam busybox supports.
func TestBusyboxScriptStdinForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()

	cmd := exec.Command(shPath, "-s")
	cmd.Env = append(os.Environ(), "PATH="+binDir+":"+os.Getenv("PATH"))
	cmd.Stdin = strings.NewReader(fmt.Sprintf("cd '%s'\necho S_OK pwd=$(pwd)\n", work))
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("busybox `sh -s` from stdin failed: %v\noutput=%q", err, out)
	}
	if !strings.Contains(string(out), "S_OK pwd="+work) {
		t.Errorf("stdout = %q, want S_OK pwd=%s (sh -s read the piped script)", out, work)
	}
}

// TS-05-04: the wrapper + -s heredoc form — assembleBody's `cd '<t>' && '<wrap>' sh -s <<'SENTINEL'…`
// — runs the wrapper, then the inner `sh -s` reads the heredoc script and resolves build.sh, all under
// real busybox. The markers must appear in order: wrapper pre-marker, then the heredoc script output.
func TestBusyboxWrapperScriptForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := t.TempDir()
	wrapPath := filepath.Join(binDir, "wrap.sh")

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("echo " + heredocMarker + "\nbuild.sh --context=/work/y\n")},
		Invocation{Container: "kaniko", ScriptStdin: true},
		work, "", toolActivation{Shell: "sh", Wrapper: []string{wrapPath}},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	if attachStdin {
		t.Error("-s wrapper form should report attachStdin=false")
	}
	// Sanity: the assembled body carries the inner `sh -s` heredoc shape (literal, unquoted shell).
	if !strings.Contains(body, "sh -s <<'"+heredocSentinel+"'") {
		t.Fatalf("assembled body = %q, want the inner `sh -s <<'SENTINEL'` heredoc shape", body)
	}

	out := runLC(t, shPath, binDir, body)
	wrapIdx := strings.Index(out, wrapMarker)
	heredocIdx := strings.Index(out, heredocMarker)
	buildIdx := strings.Index(out, "BUILD_OK ctx=--context=/work/y")
	if wrapIdx < 0 || heredocIdx < 0 || buildIdx < 0 {
		t.Fatalf("stdout = %q, want the wrapper, heredoc, and build markers all present", out)
	}
	if !(wrapIdx < heredocIdx && heredocIdx < buildIdx) {
		t.Errorf("stdout = %q, want order %s < %s < BUILD_OK", out, wrapMarker, heredocMarker)
	}
}
