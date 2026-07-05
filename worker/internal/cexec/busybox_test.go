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
// helpers. It returns the path to the `sh` symlink and the bin directory (put on PATH so the inner
// PATH-resolved `sh` in the wrapper heredoc form is ALSO busybox). Any download or checksum failure is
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

// runLC runs `<sh> -lc <body>` with binDir prepended to PATH, requiring rc==0 and returning combined
// stdout+stderr. This is the exact outer invocation cexec's real exec seam performs (Command =
// [<shell>, -lc, <body>]), only against a locally spawned busybox instead of the faked k8s exec.
func runLC(t *testing.T, shPath, binDir, body string) string {
	t.Helper()
	cmd := exec.Command(shPath, "-lc", body)
	cmd.Env = append(os.Environ(), "PATH="+binDir+":"+os.Getenv("PATH"))
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("busybox `sh -lc <body>` failed: %v\nbody=%q\noutput=%q", err, body, out)
	}
	return string(out)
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
