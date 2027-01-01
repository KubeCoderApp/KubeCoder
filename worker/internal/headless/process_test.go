package headless

import (
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/fleetmcp"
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

// argvWith returns the fixed stream-json preamble followed by extra — the exact slice a turn's argv
// must equal. Every buildArgv assertion compares the WHOLE slice, so order and adjacency are pinned:
// a joined-substring check could prove neither that an absent-knob argv is unchanged nor that a
// `--mcp-config` value has nothing behind it for claude's variadic parsing to swallow.
func argvWith(extra ...string) []string {
	return append([]string{
		"claude",
		"--print",
		"--verbose",
		"--dangerously-skip-permissions",
		"--input-format", "stream-json",
		"--output-format", "stream-json",
		"--include-partial-messages",
	}, extra...)
}

func assertArgv(t *testing.T, got, want []string) {
	t.Helper()
	if !slices.Equal(got, want) {
		t.Errorf("argv =\n  %q\nwant\n  %q", got, want)
	}
}

func TestBuildArgv(t *testing.T) {
	argv := buildArgv(argvOptions{
		resume: "sid-123",
		agent:  ptr("code-writer"),
		model:  ptr("sonnet"),
		effort: ptr("high"),
	})
	assertArgv(t, argv, argvWith(
		"--resume", "sid-123",
		"--agent", "code-writer",
		"--model", "sonnet",
		"--effort", "high",
		"--settings", crossSessionRefusalSettings,
	))
}

// TestBuildArgvOmitsAbsentKnobs is the "absent changes nothing" pin, with the one exception the
// inverted knob makes: a session that carries no optional knob spawns the preamble plus the
// cross-session refusal, and nothing else.
func TestBuildArgvOmitsAbsentKnobs(t *testing.T) {
	assertArgv(t, buildArgv(argvOptions{}), argvWith("--settings", crossSessionRefusalSettings))
}

// TestBuildArgvClaudeFlagKnobs pins the create knobs' emission: each boolean as a bare flag, the
// refusal as a --settings pair and each --mcp-config value as its own pair, in the order given and
// with duplicates kept. The --mcp-config pairs are last — so nothing trails a value, and --settings
// is ahead of them rather than being swallowed as one.
func TestBuildArgvClaudeFlagKnobs(t *testing.T) {
	argv := buildArgv(argvOptions{
		resume:               "sid-9",
		model:                ptr("opus"),
		disableSlashCommands: true,
		strictMCPConfig:      true,
		mcpConfig:            []string{".mcp.json", `{"mcpServers":{}}`, ".mcp.json"},
	})
	assertArgv(t, argv, argvWith(
		"--resume", "sid-9",
		"--model", "opus",
		"--disable-slash-commands",
		"--strict-mcp-config",
		"--settings", crossSessionRefusalSettings,
		"--mcp-config", ".mcp.json",
		"--mcp-config", `{"mcpServers":{}}`,
		"--mcp-config", ".mcp.json",
	))
}

// TestBuildArgvBooleansMapIndependently proves each boolean gates its OWN flag — with several set,
// the emitted order alone cannot catch a swapped mapping. enableCrossSessionMessaging is the
// inverted one: setting it REMOVES the refusal and adds nothing.
func TestBuildArgvBooleansMapIndependently(t *testing.T) {
	refusal := []string{"--settings", crossSessionRefusalSettings}
	assertArgv(t, buildArgv(argvOptions{disableSlashCommands: true}), argvWith(append([]string{"--disable-slash-commands"}, refusal...)...))
	assertArgv(t, buildArgv(argvOptions{strictMCPConfig: true}), argvWith(append([]string{"--strict-mcp-config"}, refusal...)...))
	assertArgv(t, buildArgv(argvOptions{enableCrossSessionMessaging: true}), argvWith())
}

// A boxed session's settings value is the turn's one --settings value, in place of the refusal it
// already carries whether or not cross-session messaging is enabled, and ahead of the --mcp-config
// pairs.
func TestBuildArgvBoxSettingsReplaceTheRefusal(t *testing.T) {
	const box = `{"hooks":{}}`
	assertArgv(t, buildArgv(argvOptions{boxSettings: box}), argvWith("--settings", box))
	assertArgv(t, buildArgv(argvOptions{boxSettings: box, enableCrossSessionMessaging: true}), argvWith("--settings", box))
	assertArgv(t, buildArgv(argvOptions{boxSettings: box, mcpConfig: []string{".mcp.json"}}),
		argvWith("--settings", box, "--mcp-config", ".mcp.json"))
}

// TestCrossSessionRefusalPayload reads the payload the way claude does. An invalid
// crossSessionInbound value is dropped silently rather than rejected, so a typo would leave the
// spawned session accepting inbound turns with nothing red anywhere: the value has to stay one of
// accept|hold|refuse. SendMessage staying OUT of the deny list is the deliberate carve-out — the same
// tool serves a session's own resumed sub-agents.
func TestCrossSessionRefusalPayload(t *testing.T) {
	var payload struct {
		CrossSessionInbound string `json:"crossSessionInbound"`
		Permissions         struct {
			Deny []string `json:"deny"`
		} `json:"permissions"`
	}
	if err := json.Unmarshal([]byte(crossSessionRefusalSettings), &payload); err != nil {
		t.Fatalf("--settings payload is not the JSON object claude parses: %v", err)
	}
	if !slices.Contains([]string{"accept", "hold", "refuse"}, payload.CrossSessionInbound) {
		t.Errorf("crossSessionInbound = %q, want one of accept|hold|refuse", payload.CrossSessionInbound)
	}
	if payload.CrossSessionInbound != "refuse" {
		t.Errorf("crossSessionInbound = %q, want refuse", payload.CrossSessionInbound)
	}
	if !slices.Equal(payload.Permissions.Deny, []string{"ListAgents"}) {
		t.Errorf("permissions.deny = %v, want exactly [ListAgents] (SendMessage stays)", payload.Permissions.Deny)
	}
}

func TestBuildEnvDropsClaudeCode(t *testing.T) {
	t.Setenv("CLAUDECODE", "1")
	t.Setenv("KUBECODER_KEEPME", "yes")
	env := buildEnv(envOptions{})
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
	env := buildEnv(envOptions{passthrough: []string{"SHARED=passthrough", "NEWVAR=added", "CLAUDECODE=nope"}})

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
	env := buildEnv(envOptions{passthrough: []string{"EMPTY=", "DUP=first", "DUP=second"}})
	assertEnvOnce(t, env, "EMPTY", "")
	assertEnvOnce(t, env, "DUP", "second")
}

// TestBuildEnvDisableFleetAdminStripsTheCredential: under disableFleetAdmin the fleet adapter's
// endpoint and bearer are gone whichever source carries them — the inherited pod env or a
// pass-through — while every other KUBECODER_ variable stays; without it both stay as inherited.
func TestBuildEnvDisableFleetAdminStripsTheCredential(t *testing.T) {
	t.Setenv(fleetmcp.URLEnvVar, "http://adapter")
	t.Setenv(fleetmcp.TokenEnvVar, "bearer")
	t.Setenv("KUBECODER_KEEPME", "yes")

	kept := buildEnv(envOptions{})
	assertEnvOnce(t, kept, fleetmcp.URLEnvVar, "http://adapter")
	assertEnvOnce(t, kept, fleetmcp.TokenEnvVar, "bearer")

	env := buildEnv(envOptions{
		passthrough:       []string{fleetmcp.TokenEnvVar + "=forged", "NEWVAR=added"},
		disableFleetAdmin: true,
	})
	for _, name := range []string{fleetmcp.URLEnvVar, fleetmcp.TokenEnvVar} {
		if n := envCount(env, name); n != 0 {
			t.Errorf("%s present %d times under disableFleetAdmin, want 0", name, n)
		}
	}
	assertEnvOnce(t, env, "KUBECODER_KEEPME", "yes")
	assertEnvOnce(t, env, "NEWVAR", "added")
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
// The prompt that opens a turn is written unmarked: only a message taken into a turn under way
// carries humanEnvelope's mark.
func TestOsSpawnRoundTrip(t *testing.T) {
	if _, err := exec.LookPath("sh"); err != nil {
		t.Skip("sh unavailable")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	proc, err := osSpawn(ctx, []string{"sh", "-c", "cat"}, "", os.Environ(), nil, "hello-prompt")
	if err != nil {
		t.Fatalf("osSpawn: %v", err)
	}
	want, err := userEnvelope("hello-prompt")
	if err != nil {
		t.Fatalf("userEnvelope: %v", err)
	}
	select {
	case line := <-proc.Lines():
		if line+"\n" != string(want) {
			t.Fatalf("echoed envelope = %q, want the unmarked userEnvelope %q", line, want)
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

	proc, err := osSpawn(ctx, []string{"sh", "-c", "sleep 30"}, "", os.Environ(), nil, "x")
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

	proc, err := osSpawn(ctx, []string{"sh", "-c", "sleep 30"}, "", os.Environ(), nil, "x")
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
