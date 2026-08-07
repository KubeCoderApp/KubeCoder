package session

import (
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
	"github.com/pvginkel/KubeCoder/worker/internal/opensession"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// TS-01-01 (WK-02): a successful create fires the status-changed signal EXACTLY ONCE (one
// Manager.write per Start).
func TestManagerStartFiresStatusSignalOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	fires := 0
	m.statusSignal = func() { fires++ }

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 (WK-02)", fires)
	}
}

// TS-01-02 (WK-02): stopping a TRACKED session fires exactly once (the one write that removes it).
func TestManagerStopTrackedFiresStatusSignalOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", true)
	fires := 0
	m.statusSignal = func() { fires++ }

	if err := m.Stop("claude"); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 (WK-02)", fires)
	}
}

// TS-01-03: stopping an absent/already-stopped session returns before write() → ZERO fires.
func TestManagerStopUntrackedFiresNothing(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	fires := 0
	m.statusSignal = func() { fires++ }

	if err := m.Stop("absent"); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if fires != 0 {
		t.Errorf("status fires = %d, want 0 (an untracked Stop makes no write)", fires)
	}
}

// TS-01-04 (WK-02): clearing a session fires exactly once (the relaunch-in-place write).
func TestManagerClearFiresStatusSignalOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", SessionId: "old-id", Cwd: "/work/proj", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.reportOnLaunch["claude"] = Report{SessionId: "new-id"}
	fires := 0
	m.statusSignal = func() { fires++ }

	if _, err := m.Clear("claude"); err != nil {
		t.Fatalf("Clear: %v", err)
	}
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 (WK-02)", fires)
	}
}

// TS-01-05 (WK-03): a late ReportStarted that folds an authoritative sessionId into an ALREADY-created
// entry fires once; a ReportStarted for a name with no entry yet returns before write() → zero.
func TestManagerReportStartedFoldFiresStatusSignal(t *testing.T) {
	t.Run("fold into existing entry fires once", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
			{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
		}})
		fires := 0
		m.statusSignal = func() { fires++ }

		m.ReportStarted(runtimeReport("claude", "folded-id"))
		if fires != 1 {
			t.Errorf("status fires = %d, want exactly 1 (WK-03 late fold)", fires)
		}
		if got := ReadRegistry().Sessions[0].SessionId; got != "folded-id" {
			t.Errorf("registry sessionId = %q, want folded-id (the fold landed)", got)
		}
	})

	t.Run("report with no entry yet fires nothing", func(t *testing.T) {
		l := newFakeLauncher()
		m, _, _ := newManager(t, l)
		fires := 0
		m.statusSignal = func() { fires++ }

		m.ReportStarted(runtimeReport("claude", "pending-id"))
		if fires != 0 {
			t.Errorf("status fires = %d, want 0 (no entry → no write, report waits in the holder)", fires)
		}
	})
}

// TS-01-06 (WK-04): the reaper autonomously removing a tracked running session that ended in tmux
// fires exactly once (the one reapDead write).
func TestManagerReaperFiresStatusSignalOnce(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	seedRegistry(t, contracts.RuntimeState{Sessions: []contracts.SessionEntry{
		{Name: "claude", Status: contracts.SessionRegistryStatusRunning},
	}})
	l.setAlive("claude", false) // ended in tmux
	fires := 0
	m.statusSignal = func() { fires++ }

	m.monitorTick()
	if fires != 1 {
		t.Errorf("status fires = %d, want exactly 1 (WK-04 reaper removal)", fires)
	}
	if len(ReadRegistry().Sessions) != 0 {
		t.Errorf("ended running entry should be removed")
	}
}

// TS-01-07 (WK-08): the fire happens AFTER the persist — a signal callback reading the registry
// LOCK-FREE (ReadRegistry, no m.mu) already observes the new running session at fire time.
func TestManagerStatusSignalFiresAfterRegistryObservable(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)
	var atFire contracts.RuntimeState
	// ReadRegistry() is a package func (no m.mu), so reading it from inside the fire — which runs
	// under m.mu — is safe (the mutex is non-reentrant; m.List()/Get() would deadlock).
	m.statusSignal = func() { atFire = ReadRegistry() }

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}
	if len(atFire.Sessions) != 1 || atFire.Sessions[0].Status != contracts.SessionRegistryStatusRunning {
		t.Errorf("registry at fire time = %+v, want one running session already persisted (WK-08)", atFire.Sessions)
	}
}

// TS-01-08 (RE-02): the notification hub and the open-session hub stay DISTINCT — a real notify.Hub
// wired as m.statusSignal and a real opensession.Hub wired as m.openSignaler each receive exactly one
// value on a create, and neither crosses into the other's subscriber.
func TestManagerCreateFiresDistinctHubs(t *testing.T) {
	l := newFakeLauncher()
	m, _, _ := newManager(t, l)

	notifyHub := notify.New()
	openHub := opensession.New()
	const envId = "env-distinct"
	m.statusSignal = func() {
		notifyHub.Forward(contracts.AgentNotificationForward{EnvId: envId, Kind: contracts.NotificationKindStatusChanged})
	}
	m.openSignaler = openHub

	notifyCh := notifyHub.Subscribe()
	defer notifyHub.Unsubscribe(notifyCh)
	openCh := openHub.Subscribe("")
	defer openHub.Unsubscribe(openCh)

	if _, err := m.Start("", "", "", false); err != nil {
		t.Fatalf("Start: %v", err)
	}

	// The notify subscriber received EXACTLY ONE status-changed forward and nothing else.
	select {
	case f := <-notifyCh:
		if f.Kind != contracts.NotificationKindStatusChanged || f.EnvId != envId {
			t.Errorf("notify forward = %+v, want status-changed for %q", f, envId)
		}
	default:
		t.Fatal("notify subscriber received no status-changed forward")
	}
	select {
	case f := <-notifyCh:
		t.Errorf("notify subscriber received a SECOND value %+v, want exactly one", f)
	default:
	}

	// The open-session subscriber received EXACTLY ONE Signal and nothing else — no status-changed
	// leaked across (the two hubs are typed differently, so a cross-delivery cannot even compile).
	select {
	case s := <-openCh:
		if s.Name != "claude" {
			t.Errorf("open signal = %+v, want the created session name", s)
		}
	default:
		t.Fatal("open-session subscriber received no Signal")
	}
	select {
	case s := <-openCh:
		t.Errorf("open-session subscriber received a SECOND value %+v, want exactly one", s)
	default:
	}
}

// runtimeReport builds a minimal runtime.SessionReport folding an authoritative sessionId under name.
func runtimeReport(name, sessionId string) runtime.SessionReport {
	return runtime.SessionReport{Name: name, SessionId: sessionId}
}
