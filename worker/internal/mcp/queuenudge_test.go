package mcp

import (
	"net/http"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// nudgeRuntime wires a runtime whose Sessions seam RECORDS what the tool asked it to queue, so a
// refusal is observable as a call that never reached the manager at all.
func nudgeRuntime(t *testing.T) (*runtime.Runtime, *internaltest.FakeSessions) {
	t.Helper()
	fs := &internaltest.FakeSessions{}
	return internaltest.MakeRuntimeWithNotifier(internaltest.SettingsOpts{}, fs, internaltest.NewFakeNotifier()), fs
}

// V13/V14: the tool queues the nudge for the session that CALLED it — the name it resolves off the
// call's own identity header, and no name the call could have supplied (it takes no argument).
func TestQueueResumeNudgeQueuesForTheCallingSession(t *testing.T) {
	rt, fs := nudgeRuntime(t)
	cs := connect(t, rt, sessionHeader("claude-2"))

	res := callTool(t, cs, "queue_resume_nudge", map[string]any{})
	if res.IsError {
		t.Fatalf("queue_resume_nudge returned IsError, want success: %q", resultText(res))
	}
	if got := fs.QueueNudgeCalls; len(got) != 1 || got[0] != "claude-2" {
		t.Errorf("queued for %v, want [claude-2] (the calling session)", got)
	}
}

// V15: wherever the caller cannot be identified — a headless session, or a `claude` started by hand
// in a plain pod shell, both of which reach the handler as an absent / empty / unexpanded header —
// the tool refuses in words the agent can read and queues NOTHING (the seam is never called, so no
// row is created for a name that is not one).
func TestQueueResumeNudgeRefusesWhenTheCallerCannotBeIdentified(t *testing.T) {
	cases := []struct {
		name   string
		header http.Header
	}{
		{"absent", nil},
		{"empty", sessionHeader("")},
		{"whitespace", sessionHeader("  \t ")},
		{"unexpanded", sessionHeader("${" + session.EnvVarSessionName + ":-}")},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			rt, fs := nudgeRuntime(t)
			cs := connect(t, rt, c.header)

			res := callTool(t, cs, "queue_resume_nudge", map[string]any{})
			if !res.IsError {
				t.Fatalf("queue_resume_nudge returned success, want a refusal")
			}
			if text := resultText(res); !strings.Contains(text, "could not be identified") {
				t.Errorf("refusal = %q, want it to say the calling session could not be identified", text)
			}
			if len(fs.QueueNudgeCalls) != 0 {
				t.Errorf("queued %v, want nothing queued for an unidentifiable caller", fs.QueueNudgeCalls)
			}
		})
	}
}

// V15 (cont.): the notification tool is untouched by the identity channel — it works in exactly the
// sessions the queue tool refuses, on the same connection.
func TestNotificationStillWorksWithoutAnIdentifiableSession(t *testing.T) {
	rt, fn := wiredRuntime(t)
	fn.Subscribe()
	cs := connect(t, rt, nil)

	if res := callTool(t, cs, "notification", map[string]any{"message": "no header here"}); res.IsError {
		t.Fatalf("notification returned IsError with no identity header: %q", resultText(res))
	}
	if got := len(fn.ForwardsSnapshot()); got != 1 {
		t.Errorf("forwards = %d, want 1", got)
	}
}

// A caller whose name is not a tracked tmux session — the manager's unknown-session sentinel — is
// refused as its own answer rather than reported as a queue that happened.
func TestQueueResumeNudgeRefusesAnUntrackedCallingSession(t *testing.T) {
	rt, fs := nudgeRuntime(t)
	fs.QueueNudgeErr = session.ErrUnknownSession
	cs := connect(t, rt, sessionHeader("claude-9"))

	res := callTool(t, cs, "queue_resume_nudge", map[string]any{})
	if !res.IsError {
		t.Fatalf("queue_resume_nudge returned success for an untracked session, want a refusal")
	}
	if text := resultText(res); !strings.Contains(text, "not a tracked session") {
		t.Errorf("refusal = %q, want it to say the calling session is not tracked", text)
	}
}
