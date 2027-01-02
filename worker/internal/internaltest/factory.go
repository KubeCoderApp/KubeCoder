// Package internaltest provides shared test fixtures mirroring the Python conftest's
// make_settings / make_context: a Config factory and fake capability handlers. It is only
// imported from _test.go files.
package internaltest

import (
	"context"
	"sync"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/drive"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/opensession"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/projects"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/session"
)

// SeedSetupStatus publishes status into rt's advisory setup-status holder so server/writer
// tests can drive the /status + persisted-file setup block. Passing nil leaves the holder
// empty (Snapshot returns nil → omitempty drops the setup block). The sequence is left
// UNFINISHED — use SeedFinalSetupStatus for the terminal publish.
func SeedSetupStatus(rt *runtime.Runtime, status *contracts.SetupStatus) {
	if status != nil {
		rt.SetupStatus.Replace(status)
	}
}

// SeedFinalSetupStatus publishes status as the advisory sequence's FINAL one (holder.Finish), the
// way RunAdvisorySetup's last publish does — the state in which GET /status reports `setupFinal`
// true, the sole input to the controller's `setupRunning` flag.
func SeedFinalSetupStatus(rt *runtime.Runtime, status *contracts.SetupStatus) {
	rt.SetupStatus.Finish(status)
}

// SettingsOpts configures the Config factory (mirrors conftest._make_settings kwargs).
type SettingsOpts struct {
	ControlToken string
	HasToken     bool // when false, ControlToken is forced to "" (no token configured)
	Tunnel       bool
	TunnelName   string
	GithubLevel  contracts.GithubLevel
	Home         string
	WorkRoot     string
	VscodeData   string
	AutoStart    bool
	Packages     []string // declared apt packages for the advisory setup sequence (slice 005)
	Setup        []string // manifest setup: commands for the advisory setup sequence (slice 005)
	// RepoDirs seeds Config.Env.RepoDirs: the ordered /work-relative checkout dirs the pod-start
	// project walk and the remote /projects fan-out both run over (primary first, then the extras).
	RepoDirs []string
	// EnvName seeds Config.EnvName (the env's display name; empty = unset).
	EnvName string
	// EnvNamePath OVERRIDES the produced Config's EnvNamePath field (the per-pod env-name file
	// path) so startup/route tests point the establish + POST /env-name at a t.TempDir() path.
	// Empty => the real default (envname.DefaultPath), since MakeConfig builds the Config literal
	// directly and so does NOT inherit config.Load's default.
	EnvNamePath string
	// ManagedClaudeMdDir OVERRIDES the produced Config's ManagedClaudeMdDir field (the container-local
	// managed policy dir). Empty => the real default (config.DefaultManagedClaudeMdDir =
	// "/etc/claude-code"), mirroring EnvNamePath. TRAP: because the default is the real path, EVERY
	// test that drives setup.RenderPolicy or setup.InstallClaude MUST set this to a t.TempDir() path —
	// otherwise the render's MkdirAll("/etc/claude-code") is permission-denied under the uid-1000 CI
	// golang stage (green as root, red in CI), and the step reads whatever outcome the real path holds.
	ManagedClaudeMdDir string
	// FleetAdmin seeds Config.Env.FleetAdmin — the granted `fleetAdmin` capability the worker writes
	// the fleet MCP registration for and both launchers pass to Claude.
	FleetAdmin bool
	// Sshd composes the env's sshd block (the capability-enabled flag both sshd routes gate on).
	Sshd bool
	// SshdKeys override the composed block's authorized keys; SshdDir OVERRIDES the produced Config's
	// SshdDir field so a test points the render at a t.TempDir() path instead of the real
	// /run/kubecoder-sshd.
	SshdKeys []string
	SshdDir  string
	// HttpsPorts are the ports whose HTTPS the worker ends, as the input contract names them.
	HttpsPorts []contracts.WorkerHttpsPort
}

// MakeConfig builds a Config mirroring conftest._make_settings defaults.
func MakeConfig(opts SettingsOpts) *config.Config {
	if opts.Home == "" {
		opts.Home = "/tmp/kubecoder-test-home"
	}
	if opts.WorkRoot == "" {
		opts.WorkRoot = "/work"
	}
	if opts.GithubLevel == "" {
		opts.GithubLevel = contracts.GithubLevelRw
	}
	if opts.TunnelName == "" {
		opts.TunnelName = "ns-proj-abc123"
	}
	token := opts.ControlToken
	if !opts.HasToken {
		token = ""
	}
	// MakeConfig bypasses config.Load, so the EnvNamePath default config.Load applies does not
	// reach here — set it explicitly (the override when given, else the const default).
	envNamePath := opts.EnvNamePath
	if envNamePath == "" {
		envNamePath = envname.DefaultPath
	}
	// Same for ManagedClaudeMdDir: the real /etc/claude-code default unless a test overrides it (which
	// every render- or step-driving test MUST do — see the SettingsOpts field note).
	managedClaudeMdDir := opts.ManagedClaudeMdDir
	if managedClaudeMdDir == "" {
		managedClaudeMdDir = config.DefaultManagedClaudeMdDir
	}
	// Same again for SshdDir: the real /run/kubecoder-sshd default unless a test overrides it (which
	// every test that drives a render MUST do).
	sshdDir := opts.SshdDir
	if sshdDir == "" {
		sshdDir = config.DefaultSshdDir
	}

	env := contracts.WorkerEnvConfig{
		EnvId:       "ns-proj-abc123",
		Cwd:         "proj",
		Github:      contracts.WorkerGithub{Level: opts.GithubLevel},
		Preamble:    &contracts.WorkerPreamble{Instructions: ""},
		Packages:    opts.Packages,
		Setup:       opts.Setup,
		RepoDirs:    opts.RepoDirs,
		ControlPort: 9000,
		FleetAdmin:  opts.FleetAdmin,
		HttpsPorts:  opts.HttpsPorts,
	}
	if opts.Tunnel {
		env.CodeTunnel = &contracts.WorkerCodeTunnel{AutoStart: opts.AutoStart, TunnelName: opts.TunnelName}
	}
	if opts.Sshd {
		keys := opts.SshdKeys
		if keys == nil {
			keys = []string{"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 pieter@workstation"}
		}
		env.Sshd = &contracts.WorkerSshd{Port: 44522, AuthorizedKeys: keys}
	}

	return &config.Config{
		Env:                env,
		ControlToken:       token,
		ControlPort:        9000,
		Home:               opts.Home,
		WorkRoot:           opts.WorkRoot,
		GhToken:            "gh-token",
		VscodeDataDir:      opts.VscodeData,
		EnvName:            opts.EnvName,
		EnvNamePath:        envNamePath,
		ManagedClaudeMdDir: managedClaudeMdDir,
		SshdDir:            sshdDir,
		EditorSocket:       config.DefaultEditorSocket,
		EditorGatePort:     config.DefaultEditorGatePort,
	}
}

// FakeCodeTunnel is a scripted CodeTunnel capability.
type FakeCodeTunnel struct {
	IsEnabled   bool
	Report      contracts.TunnelStatus
	StartReport contracts.TunnelStatus
	Stops       int
	RetainCalls int
	RetainErr   error
}

func (f *FakeCodeTunnel) Enabled() bool                  { return f.IsEnabled }
func (f *FakeCodeTunnel) Status() contracts.TunnelStatus { return f.Report }
func (f *FakeCodeTunnel) Start() contracts.TunnelStatus  { return f.StartReport }
func (f *FakeCodeTunnel) Stop()                          { f.Stops++ }
func (f *FakeCodeTunnel) RetainServer() error            { f.RetainCalls++; return f.RetainErr }

// FakeSshd is a scripted Sshd capability: Enabled reports IsEnabled, Status returns Report, and
// SetHostIdentity records every pushed identity and returns IdentityErr (the all-or-nothing
// rejection the route maps to 500).
type FakeSshd struct {
	IsEnabled   bool
	Report      contracts.SshdStatus
	Identities  []contracts.SshdHostIdentity
	IdentityErr error
}

func (f *FakeSshd) Enabled() bool                { return f.IsEnabled }
func (f *FakeSshd) Status() contracts.SshdStatus { return f.Report }
func (f *FakeSshd) SetHostIdentity(id contracts.SshdHostIdentity) error {
	f.Identities = append(f.Identities, id)
	return f.IdentityErr
}

// FakeEditor is a scripted Editor capability: Status returns Report, and Token returns EditorToken,
// held when it is non-empty.
type FakeEditor struct {
	Report      contracts.EditorStatus
	EditorToken string
}

func (f *FakeEditor) Status() contracts.EditorStatus { return f.Report }
func (f *FakeEditor) Token() (string, bool)          { return f.EditorToken, f.EditorToken != "" }

// FakeHttps is a scripted Https capability: Enabled reports IsEnabled, Status returns Report, and
// SetCertificate records each push and returns CertificateErr.
type FakeHttps struct {
	IsEnabled      bool
	Report         contracts.HttpsStatus
	Pushes         []contracts.HttpsCertificate
	CertificateErr error
}

func (f *FakeHttps) Enabled() bool                 { return f.IsEnabled }
func (f *FakeHttps) Status() contracts.HttpsStatus { return f.Report }
func (f *FakeHttps) SetCertificate(push contracts.HttpsCertificate) error {
	f.Pushes = append(f.Pushes, push)
	return f.CertificateErr
}

// FakeSessions is a scripted runtime.Sessions surface for server/status tests. List returns
// ListReport; ListLocal returns ListLocalReport (the localhost list, most-recently-active first); Status
// returns StatusView unless StatusErr is set (the interactive unified status); Start returns
// OpResult+StartDeliverable unless StartErr is set; OpenExisting returns OpenDeliverable unless
// OpenErr is set; Stop records its calls.
type FakeSessions struct {
	ListReport      contracts.SessionListResponse
	ListLocalReport contracts.SessionListResponse
	StatusView      contracts.StatusSnapshot
	StatusErr       error
	OpResult        contracts.SessionOpResult
	StartErr        error
	StopErr         error
	StopCalls       []string
	// StartCwds records the cwd each Start call received (server-side cwd-forwarding tests).
	StartCwds []string
	// StartSuppress records the suppressEmit flag each Start call received (the --attach path).
	StartSuppress []bool
	// StartPrompts records the initialPrompt each Start call received (the surface-③ seed; "" on the
	// localhost create, whose body has no such field).
	StartPrompts []string
	// StartWindowIds records the originating VS Code window id each Start call received, so a route
	// test asserts the decoded windowId reached the manager seam (empty = no originating window);
	// StartLaunchIds does the same for the extension-launched panel id.
	StartWindowIds []string
	StartLaunchIds []string
	// StartDeliverable is the deliverability the StartOutcome carries (server deliverability tests).
	StartDeliverable bool
	// OpenDeliverable is the deliverability OpenExisting returns; OpenErr forces an error (e.g. the
	// unknown-session sentinel); OpenCalls records the names OpenExisting was asked to open and
	// OpenWindowIds / OpenLaunchIds the window id and launch id each call carried (the
	// StartCwds/StartSuppress shape, one slice per argument, index-aligned).
	OpenDeliverable bool
	OpenErr         error
	OpenCalls       []string
	OpenWindowIds   []string
	OpenLaunchIds   []string
	// ReportStartedCalls records every started-session report ReportStarted received (so the
	// localhost report-endpoint test asserts the decoded fields reached the manager seam).
	ReportStartedCalls []runtime.SessionReport
	// QueueNudgeCalls records the names QueueResumeNudge was asked to queue a nudge for (so the MCP
	// tool test asserts the resolved calling-session name reached the manager seam, and that a
	// refused call reached it not at all); QueueNudgeErr forces an error.
	QueueNudgeCalls []string
	QueueNudgeErr   error
	// FoldCalls counts FoldDisplayFields calls and FoldWrote is what it returns — false (the zero
	// value, and the common case at an idle boundary) meaning the fold persisted nothing, which is
	// what makes the turn-boundary route fire its own status-changed poke.
	FoldCalls int
	FoldWrote bool
}

func (f *FakeSessions) List() contracts.SessionListResponse      { return f.ListReport }
func (f *FakeSessions) ListLocal() contracts.SessionListResponse { return f.ListLocalReport }

func (f *FakeSessions) Status(name string) (contracts.StatusSnapshot, error) {
	if f.StatusErr != nil {
		return contracts.StatusSnapshot{}, f.StatusErr
	}
	return f.StatusView, nil
}

func (f *FakeSessions) Start(cwd, windowId, launchId, initialPrompt string, suppressEmit bool) (runtime.StartOutcome, error) {
	f.StartCwds = append(f.StartCwds, cwd)
	f.StartPrompts = append(f.StartPrompts, initialPrompt)
	f.StartSuppress = append(f.StartSuppress, suppressEmit)
	f.StartWindowIds = append(f.StartWindowIds, windowId)
	f.StartLaunchIds = append(f.StartLaunchIds, launchId)
	if f.StartErr != nil {
		return runtime.StartOutcome{}, f.StartErr
	}
	return runtime.StartOutcome{Result: f.OpResult, Deliverable: f.StartDeliverable}, nil
}

func (f *FakeSessions) OpenExisting(name, windowId, launchId string) (bool, error) {
	f.OpenCalls = append(f.OpenCalls, name)
	f.OpenWindowIds = append(f.OpenWindowIds, windowId)
	f.OpenLaunchIds = append(f.OpenLaunchIds, launchId)
	if f.OpenErr != nil {
		return false, f.OpenErr
	}
	return f.OpenDeliverable, nil
}

func (f *FakeSessions) Stop(name string) error {
	f.StopCalls = append(f.StopCalls, name)
	return f.StopErr
}

func (f *FakeSessions) ReportStarted(report runtime.SessionReport) {
	f.ReportStartedCalls = append(f.ReportStartedCalls, report)
}

// QueueResumeNudge records the names it was asked to queue and returns QueueNudgeErr (the
// unknown-session sentinel, in the untracked-name test).
func (f *FakeSessions) QueueResumeNudge(name string) error {
	f.QueueNudgeCalls = append(f.QueueNudgeCalls, name)
	return f.QueueNudgeErr
}

func (f *FakeSessions) FoldDisplayFields() bool {
	f.FoldCalls++
	return f.FoldWrote
}

func (f *FakeSessions) RestoreAll() error              { return nil }
func (f *FakeSessions) FlipRunningToWasRunning() error { return nil }
func (f *FakeSessions) RunMonitor(context.Context)     {}

// DriveSend records one FakeDrive.Send call (the name, the delivered message and the mid-turn opt-in).
type DriveSend struct {
	Name    string
	Message string
	MidTurn bool
}

// FakeDrive is a scripted runtime.Drive for the server-layer headless-route tests: it drives the HTTP
// framing (status codes, problem+json, SSE) and error mapping without a real engine or subprocess.
// Each method returns its scripted value / error and records what it received; StreamResponse and
// StreamRawResponse emit the scripted events then close (or, with StreamHold, stay open until ctx is
// done so a test can observe keepalives / a client-disconnect / a shutdown drain). The cross-kind
// DISPATCH itself (headless vs interactive) is unit-tested against a real drive.Coordinator, not
// this fake.
type FakeDrive struct {
	CreateSnap contracts.StatusSnapshot
	CreateErr  error
	CreateReqs []contracts.HeadlessCreateRequest

	SendErr   error
	SendCalls []DriveSend

	StreamEvents []runtime.StreamEvent
	StreamErr    error
	StreamHold   bool
	StreamName   string
	StreamWaitMs *int
	StreamOffset int
	// StreamOpened is the stream the handler opened: "condensed" (StreamResponse) or "raw"
	// (StreamRawResponse); empty when it opened none.
	StreamOpened string

	LogResp  contracts.SessionLogResponse
	LogErr   error
	LogCalls []string
	LogHead  int
	LogTail  int

	InterruptErr   error
	InterruptCalls []string

	StatusSnap   contracts.StatusSnapshot
	StatusErr    error
	StatusName   string
	StatusWaitMs *int

	EndErr   error
	EndCalls []string

	ListResp contracts.SessionListResponse
	// ListLocalResp is the localhost cross-kind list (the most-recently-active-first one)
	// GET /local/sessions returns; ListResp is the surface-③ one. They are separate fields so a
	// test can prove the two routes read different lists.
	ListLocalResp contracts.SessionListResponse
}

func (f *FakeDrive) Create(req contracts.HeadlessCreateRequest) (contracts.StatusSnapshot, error) {
	f.CreateReqs = append(f.CreateReqs, req)
	if f.CreateErr != nil {
		return contracts.StatusSnapshot{}, f.CreateErr
	}
	return f.CreateSnap, nil
}

func (f *FakeDrive) Send(name, message string, midTurn bool) error {
	f.SendCalls = append(f.SendCalls, DriveSend{Name: name, Message: message, MidTurn: midTurn})
	return f.SendErr
}

func (f *FakeDrive) StreamResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan runtime.StreamEvent, error) {
	f.StreamOpened = "condensed"
	return f.stream(ctx, name, waitMs, offset)
}

func (f *FakeDrive) StreamRawResponse(ctx context.Context, name string, waitMs *int, offset int) (<-chan runtime.StreamEvent, error) {
	f.StreamOpened = "raw"
	return f.stream(ctx, name, waitMs, offset)
}

func (f *FakeDrive) stream(ctx context.Context, name string, waitMs *int, offset int) (<-chan runtime.StreamEvent, error) {
	f.StreamName = name
	f.StreamWaitMs = waitMs
	f.StreamOffset = offset
	if f.StreamErr != nil {
		return nil, f.StreamErr
	}
	out := make(chan runtime.StreamEvent)
	events := f.StreamEvents
	hold := f.StreamHold
	go func() {
		defer close(out)
		for _, ev := range events {
			select {
			case out <- ev:
			case <-ctx.Done():
				return
			}
		}
		if hold {
			<-ctx.Done() // stay open until the handler ends it (disconnect / shutdown)
		}
	}()
	return out, nil
}

func (f *FakeDrive) GetLog(name string, head, tail int) (contracts.SessionLogResponse, error) {
	f.LogCalls = append(f.LogCalls, name)
	f.LogHead, f.LogTail = head, tail
	if f.LogErr != nil {
		return contracts.SessionLogResponse{}, f.LogErr
	}
	return f.LogResp, nil
}

func (f *FakeDrive) Interrupt(name string) error {
	f.InterruptCalls = append(f.InterruptCalls, name)
	return f.InterruptErr
}

func (f *FakeDrive) Status(_ context.Context, name string, waitMs *int) (contracts.StatusSnapshot, error) {
	f.StatusName = name
	f.StatusWaitMs = waitMs
	if f.StatusErr != nil {
		return contracts.StatusSnapshot{}, f.StatusErr
	}
	return f.StatusSnap, nil
}

func (f *FakeDrive) End(name string) error {
	f.EndCalls = append(f.EndCalls, name)
	return f.EndErr
}

func (f *FakeDrive) List() contracts.SessionListResponse      { return f.ListResp }
func (f *FakeDrive) ListLocal() contracts.SessionListResponse { return f.ListLocalResp }

// FakeNotifier is a scripted runtime.Notifier for server/MCP/SSE tests. It records every
// forwarded value (Forwards) and maintains an in-memory subscriber registry like the real hub:
// Subscribe returns a buffered channel registered on the fake, Forward fans out to connected
// subscribers with a non-blocking send (best-effort drop on a full/absent subscriber) and returns
// how many took it, and Unsubscribe removes it. Its subscriber channels are buffered like the
// hub's, so a test can fill one and drive the dropped-forward path. Tests inspect Forwards for
// the produced shapes and read a subscribed channel to assert delivery. Safe for concurrent use.
type FakeNotifier struct {
	mu          sync.Mutex
	Forwards    []contracts.AgentNotificationForward
	subscribers map[chan contracts.AgentNotificationForward]struct{}
}

// NewFakeNotifier builds an empty FakeNotifier.
func NewFakeNotifier() *FakeNotifier {
	return &FakeNotifier{subscribers: map[chan contracts.AgentNotificationForward]struct{}{}}
}

func (f *FakeNotifier) Forward(v contracts.AgentNotificationForward) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Forwards = append(f.Forwards, v)
	n := 0
	for ch := range f.subscribers {
		select {
		case ch <- v:
			n++
		default:
		}
	}
	return n
}

func (f *FakeNotifier) Subscribe() chan contracts.AgentNotificationForward {
	ch := make(chan contracts.AgentNotificationForward, 8)
	f.mu.Lock()
	if f.subscribers == nil {
		f.subscribers = map[chan contracts.AgentNotificationForward]struct{}{}
	}
	f.subscribers[ch] = struct{}{}
	f.mu.Unlock()
	return ch
}

func (f *FakeNotifier) Unsubscribe(ch chan contracts.AgentNotificationForward) {
	f.mu.Lock()
	delete(f.subscribers, ch)
	f.mu.Unlock()
}

func (f *FakeNotifier) SubscriberCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.subscribers)
}

// ShutdownC satisfies runtime.Notifier's widened shutdown-drain seam. The fake returns nil (a nil
// channel blocks forever in select, i.e. never drains) — tests that exercise the drain use a real hub.
func (f *FakeNotifier) ShutdownC() <-chan struct{} { return nil }

// ForwardsSnapshot returns a copy of the recorded forwards (safe to read concurrently).
func (f *FakeNotifier) ForwardsSnapshot() []contracts.AgentNotificationForward {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]contracts.AgentNotificationForward, len(f.Forwards))
	copy(out, f.Forwards)
	return out
}

// FakeOpenSignaler is a scripted runtime.OpenSignaler for the open-session SSE / isolation tests. It
// mirrors FakeNotifier: it records every forwarded Signal (Forwards) and maintains an in-memory
// subscriber registry like the real opensession.Hub — including each subscriber's DECLARED window
// id, so DeliverableCount answers under the same opensession.Accepts rule the hub applies — so tests
// inspect Forwards for the emitted shapes and read a subscribed channel to assert delivery (and
// isolation from /notifications, WK-05). Safe for concurrent use.
type FakeOpenSignaler struct {
	mu       sync.Mutex
	Forwards []opensession.Signal
	// subscribers maps each subscriber channel to the window id it declared (empty = declared none).
	subscribers map[chan opensession.Signal]string
}

// NewFakeOpenSignaler builds an empty FakeOpenSignaler.
func NewFakeOpenSignaler() *FakeOpenSignaler {
	return &FakeOpenSignaler{subscribers: map[chan opensession.Signal]string{}}
}

func (f *FakeOpenSignaler) Forward(s opensession.Signal) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Forwards = append(f.Forwards, s)
	for ch := range f.subscribers {
		select {
		case ch <- s:
		default:
		}
	}
}

func (f *FakeOpenSignaler) Subscribe(windowId string) chan opensession.Signal {
	ch := make(chan opensession.Signal, 8)
	f.mu.Lock()
	if f.subscribers == nil {
		f.subscribers = map[chan opensession.Signal]string{}
	}
	f.subscribers[ch] = windowId
	f.mu.Unlock()
	return ch
}

func (f *FakeOpenSignaler) Unsubscribe(ch chan opensession.Signal) {
	f.mu.Lock()
	delete(f.subscribers, ch)
	f.mu.Unlock()
}

// DeliverableCount mirrors the real hub: only subscribers that would ACCEPT s are counted, so a
// manager test can drive the routing-aware deliverability read through the fake.
func (f *FakeOpenSignaler) DeliverableCount(s opensession.Signal) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	n := 0
	for _, windowId := range f.subscribers {
		if opensession.Accepts(s, windowId) {
			n++
		}
	}
	return n
}

func (f *FakeOpenSignaler) SubscriberCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.subscribers)
}

// ShutdownC satisfies runtime.OpenSignaler's widened shutdown-drain seam. The fake returns nil (a nil
// channel blocks forever in select, i.e. never drains) — tests that exercise the drain use a real hub.
func (f *FakeOpenSignaler) ShutdownC() <-chan struct{} { return nil }

// ForwardsSnapshot returns a copy of the recorded signals (safe to read concurrently).
func (f *FakeOpenSignaler) ForwardsSnapshot() []opensession.Signal {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]opensession.Signal, len(f.Forwards))
	copy(out, f.Forwards)
	return out
}

// FakeCwds is a scripted runtime.CwdLister: Cwds returns the (non-nil) Report verbatim. Set Report
// per test for custom candidate lists. The factory defaults a FakeCwds so the existing MakeRuntime*
// call sites keep compiling untouched; the localhost-route tests that need custom candidates
// set rt.Cwds = &internaltest.FakeCwds{...} after construction (Runtime.Cwds is a public field).
type FakeCwds struct {
	Report contracts.SessionCwdsResponse
}

func (f *FakeCwds) Cwds() contracts.SessionCwdsResponse { return f.Report }

// FakeProjects is a scripted runtime.Projects for the surface-③ project-route tests: Run returns
// RunResult unless RunErr is set (set RunErr to projects.ErrUnknownVerb / ErrUnknownComponent to
// drive the 404 mapping, or a plain error to drive the 500 malformed-manifest mapping) and records
// the verb + selector each call received so a test asserts the handler forwarded them. The multi-repo fan-out itself is unit-tested against a real
// projects.Service, not this fake.
type FakeProjects struct {
	RunResult   contracts.ProjectCommandResult
	RunErr      error
	RunVerbs    []string
	RunProjects []*string
}

func (f *FakeProjects) Run(verb string, project *string) (contracts.ProjectCommandResult, error) {
	f.RunVerbs = append(f.RunVerbs, verb)
	f.RunProjects = append(f.RunProjects, project)
	if f.RunErr != nil {
		return contracts.ProjectCommandResult{}, f.RunErr
	}
	return f.RunResult, nil
}

// FakeViewers is a scripted runtime.Viewers: it records every snapshot Claim received (one entry per
// report, in arrival order), so the localhost viewer-report route test asserts the decoded PIDs
// reached the presence seam. The factory defaults one, so every MakeRuntime* call site keeps
// compiling and the route is drivable; a test that wants to inspect the claims injects its own
// (rt.Viewers is a public field). The claim table's own semantics — union, adoption, the grace
// window — are unit-tested against the real session.ViewerPresence, not this fake.
type FakeViewers struct {
	Claims [][]int
}

func (f *FakeViewers) Claim(pids []int) { f.Claims = append(f.Claims, pids) }

// FakeEnvUse is a scripted runtime.EnvUse: Activity returns Report. The factory defaults one reading
// not in use with nothing recorded, so every /status call site is drivable; the monitor's own
// semantics are unit-tested against envuse.Monitor, not this fake.
type FakeEnvUse struct {
	Report contracts.EnvActivity
}

func (f *FakeEnvUse) Activity() contracts.EnvActivity { return f.Report }

// MakeRuntime builds a Runtime from opts with fake capabilities matching the tunnel flag.
func MakeRuntime(opts SettingsOpts) *runtime.Runtime {
	return MakeRuntimeWith(opts, &FakeSessions{})
}

// MakeRuntimeWith builds a Runtime from opts with the given Sessions fake (and the default
// fake claude-code + code-tunnel capabilities + a fresh FakeNotifier + a fresh FakeOpenSignaler).
func MakeRuntimeWith(opts SettingsOpts, sessions runtime.Sessions) *runtime.Runtime {
	return MakeRuntimeWithNotifier(opts, sessions, NewFakeNotifier())
}

// MakeRuntimeWithNotifier builds a Runtime from opts with the given Sessions fake and the given
// Notifier (so MCP/SSE tests inject a recording FakeNotifier and inspect it). The open-session
// signaler is a fresh FakeOpenSignaler.
func MakeRuntimeWithNotifier(opts SettingsOpts, sessions runtime.Sessions, notifier runtime.Notifier) *runtime.Runtime {
	return MakeRuntimeWithHubs(opts, sessions, notifier, NewFakeOpenSignaler())
}

// MakeRuntimeWithHubs builds a Runtime from opts with the given Sessions fake, Notifier, and
// OpenSignaler (so the open-session SSE + WK-05 isolation tests inject both recording hubs and
// inspect them).
func MakeRuntimeWithHubs(opts SettingsOpts, sessions runtime.Sessions, notifier runtime.Notifier, openSession runtime.OpenSignaler) *runtime.Runtime {
	cfg := MakeConfig(opts)
	tunnel := &FakeCodeTunnel{
		IsEnabled: opts.Tunnel,
		Report:    contracts.TunnelStatus{State: contracts.TunnelStateInactive},
	}
	rt := runtime.New(cfg, tunnel, sessions, notifier, openSession, &FakeCwds{Report: contracts.SessionCwdsResponse{Cwds: []string{}}})
	// Default the cross-kind drive coordinator over the SAME Sessions fake + an empty headless engine,
	// so the unified GET /sessions / DELETE /sessions/{name} behave identically to the interactive-only
	// list/stop when no headless session exists (server tests that drive only interactive stay green).
	// A test that needs scripted headless behaviour overrides rt.Drive with a FakeDrive.
	authority := session.NewNameAuthority()
	rt.Drive = drive.New(sessions, headless.NewEngine(cfg, authority), authority)
	// Default the env-wide project coordinator over the config's repo dirs (empty by default, so the
	// fan-out touches no real filesystem/subprocess and Run answers its success status for the
	// route-inventory probe). A test that needs scripted behaviour overrides rt.Projects with a
	// FakeProjects.
	rt.Projects = projects.New(cfg)
	// Default the viewer-presence seam so the localhost POST /local/viewers route is drivable from
	// every existing call site; a test that inspects the claims injects its own FakeViewers.
	rt.Viewers = &FakeViewers{}
	// Default the sshd capability so every route/status call site is drivable; a test that inspects
	// the pushes or scripts a rejection injects its own FakeSshd.
	rt.Sshd = &FakeSshd{IsEnabled: opts.Sshd, Report: contracts.SshdStatus{State: contracts.SshdStateDisabled}}
	// Default the web editor so /status and the editor's token route are drivable; a test that
	// scripts it injects its own FakeEditor.
	rt.Editor = &FakeEditor{Report: contracts.EditorStatus{State: contracts.EditorStateStarting}, EditorToken: "editor-token"}
	// Default the HTTPS ports so /status and the certificate's route are drivable; a test that
	// inspects the pushes or scripts a rejection injects its own FakeHttps.
	rt.Https = &FakeHttps{IsEnabled: len(opts.HttpsPorts) > 0, Report: contracts.HttpsStatus{State: contracts.HttpsStateDisabled}}
	// Default the environment's use so /status is drivable; a test that scripts it injects its own.
	rt.EnvUse = &FakeEnvUse{}
	return rt
}

// UseStateDir points the worker's private state dir (where runtime-state.json lives) at dir for the
// duration of the test, restoring the prior value on cleanup. Tests use it so the registry is read
// and written under a t.TempDir() and never touch the real /var/lib/kubecoder-worker.
func UseStateDir(t *testing.T, dir string) {
	t.Helper()
	prev := session.SetStateDir(dir)
	t.Cleanup(func() { session.SetStateDir(prev) })
}

// SeedRegistry points the private state dir at dir (restored on cleanup) and writes a RuntimeState
// to runtime-state.json there (the worker-equivalent of staging a registry file for a test).
func SeedRegistry(t *testing.T, dir string, state contracts.RuntimeState) {
	t.Helper()
	UseStateDir(t, dir)
	if err := session.WriteRegistry(state); err != nil {
		t.Fatalf("SeedRegistry: %v", err)
	}
}

// StageReport stores a started-session report in the shared report holder the way the SessionStart
// hook's loopback POST would (so a test can drive the report fold).
func StageReport(holder *session.ReportHolder, name string, report session.Report) {
	holder.Put(name, report)
}
