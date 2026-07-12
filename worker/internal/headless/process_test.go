package headless

import (
	"context"
	"io"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// oneReadReader returns its whole payload in a SINGLE Read, then EOF — the R-047 scenario where one
// OS read pulls the final assistant event AND the terminal result line together.
type oneReadReader struct {
	data []byte
	done bool
}

func (r *oneReadReader) Read(p []byte) (int, error) {
	if r.done {
		return 0, io.EOF
	}
	n := copy(p, r.data)
	r.done = true
	return n, nil
}

// TestStreamLinesDrainsOneRead is the load-bearing R-047 regression: when a single read delivers the
// final assistant event and the terminal `result` line together, the reader must surface BOTH lines
// (never strand the result behind a select/readline gate) so the turn resolves promptly.
func TestStreamLinesDrainsOneRead(t *testing.T) {
	payload := `{"type":"assistant","message":{"content":[{"type":"text","text":"done"}]}}` + "\n" +
		`{"type":"result","result":"ok","session_id":"s1"}` + "\n"
	out := make(chan string, 8)
	go streamLines(&oneReadReader{data: []byte(payload)}, out)

	var got []string
	for l := range out {
		got = append(got, l)
	}
	if len(got) != 2 {
		t.Fatalf("streamLines yielded %d lines, want 2 (both drained from one read): %v", len(got), got)
	}
	if !strings.Contains(got[0], `"assistant"`) || !strings.Contains(got[1], `"result"`) {
		t.Fatalf("lines out of order / missing: %v", got)
	}
}

func ptr(s string) *string { return &s }

func TestBuildArgv(t *testing.T) {
	argv := buildArgv("sid-123", ptr("code-writer"), ptr("sonnet"), ptr("high"))
	joined := strings.Join(argv, " ")
	for _, want := range []string{
		"claude --print --verbose --dangerously-skip-permissions --input-format stream-json --output-format stream-json",
		"--resume sid-123",
		"--agent code-writer",
		"--model sonnet",
		"--effort high",
	} {
		if !strings.Contains(joined, want) {
			t.Errorf("argv %q missing %q", joined, want)
		}
	}
}

func TestBuildArgvOmitsAbsentKnobs(t *testing.T) {
	argv := buildArgv("", nil, nil, nil)
	joined := strings.Join(argv, " ")
	for _, absent := range []string{"--resume", "--agent", "--model", "--effort"} {
		if strings.Contains(joined, absent) {
			t.Errorf("argv %q should omit %q when unset", joined, absent)
		}
	}
}

func TestBuildEnvDropsClaudeCode(t *testing.T) {
	t.Setenv("CLAUDECODE", "1")
	t.Setenv("KUBECODER_KEEPME", "yes")
	env := buildEnv(nil)
	if n := envCount(env, "CLAUDECODE"); n != 0 {
		t.Errorf("buildEnv leaked CLAUDECODE %d times, want 0", n)
	}
	assertEnvOnce(t, env, "KUBECODER_KEEPME", "yes")
}

// TestBuildEnvMergesPassthrough pins the merge/precedence at the buildEnv level: a pass-through NAME
// wins over an inherited same-name var and appears EXACTLY once (a naive append-on-top would leave
// both, and Unix getenv would resolve to the inherited value — inverting the precedence); a
// pass-through-only NAME is added; an unrelated inherited var is preserved; and CLAUDECODE is stripped
// from BOTH the inherited env and an explicit `-e CLAUDECODE=…` pass-through (stance (b)).
func TestBuildEnvMergesPassthrough(t *testing.T) {
	t.Setenv("CLAUDECODE", "1")
	t.Setenv("SHARED", "inherited")
	t.Setenv("KUBECODER_KEEPME", "yes")
	env := buildEnv([]string{"SHARED=passthrough", "NEWVAR=added", "CLAUDECODE=nope"})

	assertEnvOnce(t, env, "SHARED", "passthrough") // pass-through wins, exactly once
	assertEnvOnce(t, env, "NEWVAR", "added")       // pass-through-only NAME added
	assertEnvOnce(t, env, "KUBECODER_KEEPME", "yes")
	if n := envCount(env, "CLAUDECODE"); n != 0 {
		t.Errorf("CLAUDECODE present %d times, want 0 (stripped from inherited AND explicit -e)", n)
	}
}

// TestBuildEnvPassthroughEmptyAndDupNames covers an empty VALUE (`NAME=`) and a duplicate NAME across
// two pass-through tokens (later wins), each resolving to exactly one entry.
func TestBuildEnvPassthroughEmptyAndDupNames(t *testing.T) {
	env := buildEnv([]string{"EMPTY=", "DUP=first", "DUP=second"})
	assertEnvOnce(t, env, "EMPTY", "")
	assertEnvOnce(t, env, "DUP", "second")
}

// envCount returns how many entries in env carry NAME (i.e. `NAME=...`).
func envCount(env []string, name string) int {
	prefix := name + "="
	n := 0
	for _, kv := range env {
		if strings.HasPrefix(kv, prefix) {
			n++
		}
	}
	return n
}

// envValue returns the value of the first `NAME=...` entry and whether it was present.
func envValue(env []string, name string) (string, bool) {
	prefix := name + "="
	for _, kv := range env {
		if strings.HasPrefix(kv, prefix) {
			return kv[len(prefix):], true
		}
	}
	return "", false
}

// assertEnvOnce asserts NAME appears exactly once in env and carries want.
func assertEnvOnce(t *testing.T, env []string, name, want string) {
	t.Helper()
	if n := envCount(env, name); n != 1 {
		t.Errorf("%s appears %d times, want exactly 1", name, n)
	}
	if v, ok := envValue(env, name); !ok || v != want {
		t.Errorf("%s = %q (present=%v), want %q", name, v, ok, want)
	}
}

// TestOsSpawnRoundTrip exercises the real supervisor against `cat` (a controlled binary): it delivers
// the stream-json envelope on stdin, streams stdout, and CloseStdin lets the process exit for Wait.
func TestOsSpawnRoundTrip(t *testing.T) {
	if _, err := exec.LookPath("sh"); err != nil {
		t.Skip("sh unavailable")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	proc, err := osSpawn(ctx, []string{"sh", "-c", "cat"}, "", os.Environ(), "hello-prompt")
	if err != nil {
		t.Fatalf("osSpawn: %v", err)
	}
	select {
	case line := <-proc.Lines():
		if !strings.Contains(line, "hello-prompt") {
			t.Fatalf("echoed envelope = %q, want it to contain the prompt", line)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no stdout line within 5s")
	}
	if err := proc.CloseStdin(); err != nil {
		t.Fatalf("CloseStdin: %v", err)
	}
	for range proc.Lines() { // drain to EOF
	}
	if err := proc.Wait(); err != nil {
		t.Fatalf("Wait: %v", err)
	}
}

// TestOsSpawnKill proves Kill tears down a long-lived process promptly (SIGTERM path).
func TestOsSpawnKill(t *testing.T) {
	if _, err := exec.LookPath("sh"); err != nil {
		t.Skip("sh unavailable")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	proc, err := osSpawn(ctx, []string{"sh", "-c", "sleep 30"}, "", os.Environ(), "x")
	if err != nil {
		t.Fatalf("osSpawn: %v", err)
	}
	done := make(chan struct{})
	go func() { proc.Kill(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Kill did not tear down the process within 5s")
	}
}

// TestOsSpawnCtxCancelKills proves cancelling the turn ctx kills the process (interrupt/teardown).
func TestOsSpawnCtxCancelKills(t *testing.T) {
	if _, err := exec.LookPath("sh"); err != nil {
		t.Skip("sh unavailable")
	}
	ctx, cancel := context.WithCancel(context.Background())

	proc, err := osSpawn(ctx, []string{"sh", "-c", "sleep 30"}, "", os.Environ(), "x")
	if err != nil {
		t.Fatalf("osSpawn: %v", err)
	}
	cancel() // the ctx-watch goroutine kills the process
	done := make(chan struct{})
	go func() { proc.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("ctx cancel did not kill the process within 5s")
	}
}
