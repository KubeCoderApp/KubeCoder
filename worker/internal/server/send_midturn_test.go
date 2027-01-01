package server_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/drive"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/server"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// heldTurnClaude puts first on the test process's PATH, where the engine's spawn resolves `claude`,
// a `claude` that holds its turn open: it emits nothing and copies its stdin into the returned file
// until EOF. Its stdout stays open on fd 3, since a closed stdout is the EOF that ends a turn.
func heldTurnClaude(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	stdin := filepath.Join(dir, "stdin.jsonl")
	script := "#!/bin/sh\nexec cat 3>&1 > '" + stdin + "'\n"
	if err := os.WriteFile(filepath.Join(dir, "claude"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	return stdin
}

// readEnvelopes waits for the held turn's stdin to hold want whole lines and decodes them.
func readEnvelopes(t *testing.T, stdin string, want int) []map[string]any {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for {
		data, _ := os.ReadFile(stdin)
		text := string(data)
		if strings.Count(text, "\n") >= want && strings.HasSuffix(text, "\n") {
			var envelopes []map[string]any
			for _, line := range strings.Split(strings.TrimSuffix(text, "\n"), "\n") {
				var env map[string]any
				if err := json.Unmarshal([]byte(line), &env); err != nil {
					t.Fatalf("stdin line %q: %v", line, err)
				}
				envelopes = append(envelopes, env)
			}
			return envelopes
		}
		if time.Now().After(deadline) {
			t.Fatalf("stdin = %q after 10s, want %d lines", text, want)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// Surface ③ through the real coordinator and engine: a send starts a turn its `claude` holds open; a
// plain send to the busy session is 409 session-busy and writes nothing; an opted-in one is 202 and
// is written into the running turn's stdin, marked as the user's, behind the unmarked opening prompt.
func TestSendHeadlessMidTurnJoinsABusyTurnThroughTheEngine(t *testing.T) {
	prev := session.SetStateDir(t.TempDir())
	t.Cleanup(func() { session.SetStateDir(prev) })
	stdin := heldTurnClaude(t)
	authority := session.NewNameAuthority()
	engine := headless.NewEngine(&config.Config{WorkRoot: "/work", Home: t.TempDir(), Env: contracts.WorkerEnvConfig{Cwd: "proj"}}, authority)
	rt := internaltest.MakeRuntimeWith(defaultOpts(), &internaltest.FakeSessions{})
	rt.Drive = drive.New(&internaltest.FakeSessions{}, engine, authority)
	h := server.New(readyWith(rt))

	rec := doBodyToken(t, h, "POST", "/sessions/headless", authToken, `{"cwd":"`+t.TempDir()+`"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("create = %d, want 200", rec.Code)
	}
	var snap contracts.StatusSnapshot
	decode(t, rec, &snap)
	t.Cleanup(func() { _ = engine.End(snap.Name) })
	send := func(body string) *httptest.ResponseRecorder {
		return doBodyToken(t, h, "POST", "/sessions/headless/"+snap.Name+"/messages", authToken, body)
	}

	if rec := send(`{"message":"start the turn"}`); rec.Code != http.StatusAccepted {
		t.Fatalf("opening send = %d, want 202", rec.Code)
	}
	rec = send(`{"message":"refused"}`)
	if rec.Code != http.StatusConflict {
		t.Fatalf("plain send to the busy session = %d, want 409", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != string(contracts.ProblemTypeSessionBusy) {
		t.Errorf("problem type = %q, want session-busy", prob.Type)
	}
	if rec := send(`{"message":"join the turn","midTurn":true}`); rec.Code != http.StatusAccepted {
		t.Fatalf("opted-in send to the busy session = %d, want 202", rec.Code)
	}

	envelopes := readEnvelopes(t, stdin, 2)
	if len(envelopes) != 2 {
		t.Fatalf("stdin envelopes = %+v, want the opening prompt and the joined message", envelopes)
	}
	for i, want := range []struct {
		content string
		marked  bool
	}{{"start the turn", false}, {"join the turn", true}} {
		env := envelopes[i]
		message, _ := env["message"].(map[string]any)
		origin, marked := env["origin"]
		if env["type"] != "user" || message["content"] != want.content || marked != want.marked {
			t.Errorf("envelope %d = %+v, want a user envelope of %q, marked %v", i, env, want.content, want.marked)
		}
		if marked && (origin == nil || origin.(map[string]any)["kind"] != "human") {
			t.Errorf("envelope %d origin = %+v, want {kind: human}", i, origin)
		}
	}
}
