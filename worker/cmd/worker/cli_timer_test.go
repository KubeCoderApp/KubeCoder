package main

import (
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/timercli"
)

// `kc timer create` hands every flag to the create seam verbatim — the prompt's source included, as
// a path the seam reads — and surfaces the seam's code through exit.
func TestTimerCreateWiring(t *testing.T) {
	orig := timerCreate
	t.Cleanup(func() { timerCreate = orig })

	var calls int
	var got timercli.CreateArgs
	timerCreate = func(_ timercli.Deps, a timercli.CreateArgs) int { calls++; got = a; return 3 }

	code, _, _ := runCLI(t, []string{"timer", "create", "--title", "Nightly triage", "--cron", "0 3 * * *",
		"--prompt-file", "/tmp/prompt.md", "--model", "opus", "--reasoning-effort", "high"})
	if code != 3 {
		t.Fatalf("exit = %d, want 3 (the seam's code)", code)
	}
	if calls != 1 {
		t.Fatalf("timerCreate called %d times, want 1", calls)
	}
	want := timercli.CreateArgs{Title: "Nightly triage", Cron: "0 3 * * *", PromptFile: "/tmp/prompt.md", Model: "opus", ReasoningEffort: "high"}
	if got != want {
		t.Errorf("args = %+v, want %+v", got, want)
	}

	code, _, _ = runCLI(t, []string{"timer", "create", "--title", "t", "--at", "2026-09-20T09:00:00+02:00", "--prompt-file", "-"})
	if code != 3 {
		t.Fatalf("one-off exit = %d, want 3", code)
	}
	if want := (timercli.CreateArgs{Title: "t", At: "2026-09-20T09:00:00+02:00", PromptFile: "-"}); got != want {
		t.Errorf("one-off args = %+v, want %+v", got, want)
	}
}

// `kc timer delete <id>` hands the id to the delete seam verbatim.
func TestTimerDeleteWiring(t *testing.T) {
	orig := timerDelete
	t.Cleanup(func() { timerDelete = orig })

	var got string
	timerDelete = func(_ timercli.Deps, id string) int { got = id; return 1 }

	if code, _, _ := runCLI(t, []string{"timer", "delete", "3f9a1c2e"}); code != 1 {
		t.Fatalf("exit = %d, want 1 (the seam's code)", code)
	}
	if got != "3f9a1c2e" {
		t.Errorf("id = %q, want 3f9a1c2e", got)
	}
}

// Bare `kc timer` renders the category's help, listing its three verbs, and exits 0.
func TestTimerCategoryHelp(t *testing.T) {
	code, stdout, _ := runCLI(t, []string{"timer"})
	if code != 0 {
		t.Fatalf("bare kc timer exit = %d, want 0", code)
	}
	for _, want := range []string{"create", "list", "delete"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("kc timer help missing %q; got:\n%s", want, stdout)
		}
	}
}
