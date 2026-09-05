package session

import (
	"os"
	"strings"
	"testing"
)

// seedInstruction is the create's first instruction throughout this file — distinctive enough that a
// registry scan for it is a real assertion.
const seedInstruction = "Run slice 211's test phase"

// A create hands its first instruction to the spawn.
func TestStartHandsInitialPromptToTheSpawn(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	if _, err := m.Start("", "", "", seedInstruction, false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := lastLaunch(t, l, "claude").prompt; got != seedInstruction {
		t.Errorf("spawned prompt = %q, want the create's instruction %q", got, seedInstruction)
	}
}

// A create without one spawns bare — no placeholder reaches the launcher.
func TestStartWithoutInitialPromptSpawnsBare(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	if _, err := m.Start("", "", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if got := lastLaunch(t, l, "claude").prompt; got != "" {
		t.Errorf("spawned prompt = %q, want none", got)
	}
}

// One-shot at launch: the instruction is consumed by the spawn and never recorded, so the row the
// create persists holds no copy of it and the boot restore relaunches that session bare.
func TestInitialPromptIsNeitherRecordedNorReplayed(t *testing.T) {
	l := newFakeLauncher()
	m, cfg, _ := newManager(t, l)
	// The launch's hook report gives the row a session id, so the restore below has a resume to make.
	l.reportOnLaunch["claude"] = Report{SessionId: "sess-1", Cwd: "/work/proj"}

	if _, err := m.Start("", "", "", seedInstruction, false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	data, err := os.ReadFile(RegistryPath())
	if err != nil {
		t.Fatalf("read registry: %v", err)
	}
	if strings.Contains(string(data), seedInstruction) {
		t.Errorf("the create's instruction reached the registry: %s", data)
	}

	// The pod goes down and boots again — a NEW manager over the same registry, which is the only
	// account of that session there is. Its resume carries no instruction, because none was kept.
	if err := m.FlipRunningToWasRunning(); err != nil {
		t.Fatalf("FlipRunningToWasRunning: %v", err)
	}
	l.setAlive("claude", false)
	next := NewManager(cfg, l, l.holder)
	next.dispatchWatch = func(watch func()) { watch() }
	if err := next.RestoreAll(); err != nil {
		t.Fatalf("RestoreAll: %v", err)
	}
	call := lastLaunch(t, l, "claude")
	if call.sessionID != "sess-1" {
		t.Fatalf("restored sessionID = %q, want sess-1 (the row resumed)", call.sessionID)
	}
	if call.prompt != "" {
		t.Errorf("restore replayed the create's instruction %q; it is one-shot at launch", call.prompt)
	}
}
