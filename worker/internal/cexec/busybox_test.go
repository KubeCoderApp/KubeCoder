package cexec

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/execsock"
)

// WK-04 — a REAL-busybox exercise of the shell invocation cexec assembles, over the REAL transport it
// assembles it for. It self-provisions a pinned static busybox into t.TempDir(), verifies its
// sha256, and runs the PURE-builder body strings (assembleBody, shell=sh) as `sh -lc <body>` through
// an in-process exec daemon, with the working directory and the mirrored environment applied
// natively exactly as the daemon applies them in a tool sidecar. Nothing here is faked: the tier
// covers the two surfaces expectations cannot prove — the tool image's own `sh`, and the interaction
// between a native process environment and a login profile.
//
// That interaction is the class this tier exists to catch, and the transport swap CHANGED it: the
// retired body exported the mirror INSIDE the login shell, so an export ran AFTER the profile was
// sourced and won; a native environment is sourced OVER, so the profile wins. TestBusyboxLoginProfile*
// pins both halves of that — the profile-established PATH is what resolves the command, and a
// profile that assigns a mirrored name overrides the mirror.
//
// PATH resolution: the assertions that `build.sh` resolves on PATH model the REAL kaniko:debug env —
// build.sh resolves because its directory is on the PATH the LOGIN shell ends up with. busybox
// `ash -l` sources /etc/profile FIRST then $HOME/.profile LAST, so the staged $HOME/.profile (the
// request supplies HOME, as the mirror does) FIRST resets PATH — mirroring the Debian
// golang:1.24-bookworm /etc/profile that clobbered the injected env PATH in CI build #139 — THEN
// prepends the stub-tool dir (mirroring /usr/local/bin/build.sh on the container PATH). binDir is a
// fresh temp dir, so it is on no ambient PATH and build.sh is resolvable ONLY via the PATH the
// profile establishes; the test cannot false-green the way build #139 did.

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
// login profile runBody stages, so the inner PATH-resolved `sh` in the wrapper heredoc form is ALSO
// busybox). Any download or checksum failure is a HARD test failure (t.Fatal) — never t.Skip: the
// test must actually run wherever the suite runs.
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
// which is what clobbered the injected env PATH in CI build #139. The staged $HOME/.profile replays
// this reset FIRST (it deliberately EXCLUDES binDir) so the reset-then-restore path is walked on
// every run, regardless of the host /etc/profile.
const debianResetPATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

// busyboxDaemon starts a real exec daemon on a socket in the test's own temp dir. The bodies below
// travel the same transport cexec uses in production, so the native working directory and the native
// environment layer are exercised for real.
func busyboxDaemon(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "exec.sock")
	srv, err := execsock.Listen(path)
	if err != nil {
		t.Fatalf("Listen(%s): %v", path, err)
	}
	served := make(chan error, 1)
	go func() { served <- srv.Serve() }()
	t.Cleanup(func() {
		if err := srv.Close(); err != nil {
			t.Errorf("Close: %v", err)
		}
		if err := <-served; err != nil {
			t.Errorf("Serve: %v", err)
		}
	})
	return path
}

// runBody runs `<sh> -lc <body>` as a LOGIN shell over a real exec daemon, in dir and with env
// applied natively over the daemon's own environment — the exact shape attachExec sends. HOME is
// supplied through env (as the mirror always does) and points at a private home whose .profile
// establishes binDir on PATH. It returns the combined stdout+stderr and the final status.
func runBody(t *testing.T, shPath, binDir, body, dir string, env []string) (string, execsock.Status) {
	t.Helper()
	home := t.TempDir()
	writeProfile(t, home, binDir)

	null, err := os.OpenFile(os.DevNull, os.O_RDONLY, 0)
	if err != nil {
		t.Fatalf("open %s: %v", os.DevNull, err)
	}
	defer func() { _ = null.Close() }()
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatalf("pipe: %v", err)
	}

	sess, startErr := execsock.Start(busyboxDaemon(t), execsock.Command{
		Argv:   []string{shPath, "-lc", body},
		Dir:    dir,
		Env:    append([]string{"HOME=" + home}, env...),
		Stdin:  null,
		Stdout: outW,
		Stderr: outW,
	})
	_ = outW.Close()
	if startErr != nil {
		_ = outR.Close()
		t.Fatalf("starting `sh -lc <body>`: %v\nbody=%q", startErr, body)
	}

	var wg sync.WaitGroup
	var out []byte
	wg.Add(1)
	go func() { defer wg.Done(); out, _ = io.ReadAll(outR) }()

	st, err := sess.Wait()
	wg.Wait()
	_ = outR.Close()
	if err != nil {
		t.Fatalf("waiting for `sh -lc <body>`: %v", err)
	}
	if err := sess.Close(); err != nil {
		t.Fatalf("Close: %v", err)
	}
	return string(out), st
}

// runOK is runBody for the cases that must succeed: it fails the test on a non-zero status and
// returns the output.
func runOK(t *testing.T, shPath, binDir, body, dir string, env []string) string {
	t.Helper()
	out, st := runBody(t, shPath, binDir, body, dir, env)
	if st != (execsock.Status{}) {
		t.Fatalf("busybox `sh -lc <body>` = %+v, want a clean exit\nbody=%q\noutput=%q", st, body, out)
	}
	return out
}

// writeProfile stages the login shell's $HOME/.profile so that build.sh resolves the way it does in
// the real kaniko:debug env: via the PATH the login shell ends up with, NOT via an ambient PATH that
// happened to survive. busybox `ash -l` sources /etc/profile FIRST then $HOME/.profile LAST, so this
// file wins over any /etc/profile PATH reset. It RESETS PATH first (mirroring the Debian /etc/profile
// that clobbered CI build #139) THEN prepends binDir (mirroring /usr/local/bin/build.sh on the
// container PATH), both exported — so the reset-then-restore path is walked on EVERY run, sandbox and
// CI alike, and the test cannot false-green on a benign host /etc/profile.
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

// TS-05-01: the login command form — assembleBody's `build.sh --context=/work/x` under `sh -lc`,
// with a stub build.sh on the profile's PATH — runs cleanly, resolves build.sh on PATH, and starts in
// the natively-applied working directory rather than a `cd` clause.
func TestBusyboxLoginCommandForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"build.sh", "--context=/work/x"}},
		toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	if !attachStdin {
		t.Error("command form should report attachStdin=true")
	}

	out := runOK(t, shPath, binDir, body+"; pwd", work, nil)
	if !strings.Contains(out, "BUILD_OK ctx=--context=/work/x") {
		t.Errorf("stdout = %q, want the build.sh marker BUILD_OK ctx=--context=/work/x", out)
	}
	if !strings.Contains(out, work) {
		t.Errorf("stdout = %q, want the command to have started in the request's directory %s", out, work)
	}
}

// The mirrored environment reaches the command NATIVELY, and the login profile is sourced OVER it:
// a mirrored name the profile does not touch arrives intact, while one the profile assigns loses to
// the profile. That second half is the behaviour change this transport makes — the retired export
// clause ran after the profile and won — and PATH is the name it matters for: the tool image's own
// login-shell PATH must keep resolving the command, which is why PATH is denylisted from the mirror
// in the first place.
func TestBusyboxLoginProfileWinsOverTheNativeEnvironment(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)

	out := runOK(t, shPath, binDir,
		`echo "MIRRORED=$CEXEC_MIRRORED"; echo "CLOBBERED=$PATH"; build.sh --context=/work/w`,
		work,
		// A var the profile never mentions, and PATH — which the mirror never carries, so the value
		// below is the hostile case: even if one leaked across, the profile's reset would win.
		[]string{"CEXEC_MIRRORED=from-the-mirror", "PATH=/nonexistent"},
	)
	if !strings.Contains(out, "MIRRORED=from-the-mirror") {
		t.Errorf("stdout = %q, want the mirrored variable applied natively to the command", out)
	}
	if strings.Contains(out, "CLOBBERED=/nonexistent") {
		t.Errorf("stdout = %q, want the login profile's PATH to win over the process environment", out)
	}
	if !strings.Contains(out, "BUILD_OK ctx=--context=/work/w") {
		t.Errorf("stdout = %q, want build.sh still resolvable through the profile's PATH", out)
	}
}

// D191: the argv-exact round-trip proven against REAL busybox sh — an argument carrying a space,
// a single quote, shell metacharacters, and a `$VAR` reference arrives at the remote command as ONE
// literal argv word (no re-splitting, no expansion). build.sh echoes its $1, so the marker IS the
// received argv word.
func TestBusyboxArgvRoundTrip(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)

	hostile := `a b'c && rm $(id) $HOME`
	body, _, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"build.sh", hostile}},
		toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	out := runOK(t, shPath, binDir, body, work, nil)
	if !strings.Contains(out, "BUILD_OK ctx="+hostile) {
		t.Errorf("stdout = %q, want the hostile argument as ONE literal argv word: BUILD_OK ctx=%s", out, hostile)
	}
}

// D191: the field-report incident — `cexec tool sh -c 'exit 7'` must exit 7. Under the retired
// flattening it collapsed to `sh -c exit 7` ($0=7, exit 0); argv-exact quoting preserves the
// wrapper, and the remote exit code travels the socket back verbatim.
func TestBusyboxShCExitCode(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)

	body, _, err := assembleBody(
		Deps{Stdin: strings.NewReader("")},
		Invocation{Container: "kaniko", RemoteArgv: []string{"sh", "-c", "exit 7"}},
		toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	out, st := runBody(t, shPath, binDir, body, work, nil)
	if st != (execsock.Status{Code: 7}) {
		t.Errorf("status = %+v (output %q), want exit code 7 (the inner sh -c wrapper must not collapse)", st, out)
	}
}

// TS-05-02: the no-wrapper -s form — assembleBody's script, verbatim — is accepted by busybox sh as
// an `-lc` body, runs in the request's working directory, and resolves build.sh on PATH.
func TestBusyboxNoWrapperScriptForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("echo S_LINE_OK pwd=$(pwd)\nbuild.sh --context=/work/z\n")},
		Invocation{Container: "kaniko", ScriptStdin: true},
		toolActivation{Shell: "sh"},
	)
	if err != nil {
		t.Fatalf("assembleBody: %v", err)
	}
	if attachStdin {
		t.Error("-s form should report attachStdin=false (stdin consumed into the body)")
	}

	out := runOK(t, shPath, binDir, body, work, nil)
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

// TS-05-04: the wrapper + -s heredoc form — assembleBody's `'<wrap>' sh -s <<'SENTINEL'…` — runs the
// wrapper, then the inner `sh -s` reads the heredoc script and resolves build.sh, all under real
// busybox. The markers must appear in order: wrapper pre-marker, then the heredoc script output.
func TestBusyboxWrapperScriptForm(t *testing.T) {
	shPath, binDir := provisionBusybox(t)
	work := realTempDir(t)
	wrapPath := filepath.Join(binDir, "wrap.sh")

	body, attachStdin, err := assembleBody(
		Deps{Stdin: strings.NewReader("echo " + heredocMarker + "\nbuild.sh --context=/work/y\n")},
		Invocation{Container: "kaniko", ScriptStdin: true},
		toolActivation{Shell: "sh", Wrapper: []string{wrapPath}},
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

	out := runOK(t, shPath, binDir, body, work, nil)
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

// realTempDir is t.TempDir() with its symlinks resolved: the working directory now travels natively,
// so `pwd` in the child reports the real path (on macOS-style /tmp symlinks the two differ).
func realTempDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatalf("EvalSymlinks: %v", err)
	}
	return dir
}
