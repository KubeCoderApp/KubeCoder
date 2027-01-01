package capability

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/pem"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/internaltest"
)

// -- key material --

// makeHostKey returns a fresh ed25519 host key in the OpenSSH private-key PEM the controller pushes,
// plus a signer over it.
func makeHostKey(t *testing.T) (string, ssh.Signer) {
	t.Helper()
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate key: %v", err)
	}
	block, err := ssh.MarshalPrivateKey(priv, "")
	if err != nil {
		t.Fatalf("marshal key: %v", err)
	}
	signer, err := ssh.NewSignerFromKey(priv)
	if err != nil {
		t.Fatalf("signer: %v", err)
	}
	return string(pem.EncodeToMemory(block)), signer
}

// signHostCert signs subject's public key as a host certificate valid until notAfter, the way the
// controller's step-ca call does.
func signHostCert(t *testing.T, subject ssh.Signer, principal string, notAfter time.Time) string {
	t.Helper()
	_, caPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate ca key: %v", err)
	}
	ca, err := ssh.NewSignerFromKey(caPriv)
	if err != nil {
		t.Fatalf("ca signer: %v", err)
	}
	cert := &ssh.Certificate{
		Key:             subject.PublicKey(),
		CertType:        ssh.HostCert,
		KeyId:           principal,
		ValidPrincipals: []string{principal},
		ValidAfter:      uint64(time.Now().Add(-time.Minute).Unix()),
		ValidBefore:     uint64(notAfter.Unix()),
	}
	if err := cert.SignCert(rand.Reader, ca); err != nil {
		t.Fatalf("sign cert: %v", err)
	}
	return string(ssh.MarshalAuthorizedKey(cert))
}

// -- harness --

// fakeSshdProc is a scripted sshdProc: it serves the log lines the test scripts, records SIGHUPs and
// stays "running" until the test closes it.
type fakeSshdProc struct {
	mu      sync.Mutex
	log     *io.PipeReader
	w       *io.PipeWriter
	hups    int
	running bool
	pid     int
}

func newFakeSshdProc() *fakeSshdProc {
	r, w := io.Pipe()
	return &fakeSshdProc{log: r, w: w, running: true}
}

func (p *fakeSshdProc) Log() io.Reader { return p.log }
func (p *fakeSshdProc) Running() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.running
}
func (p *fakeSshdProc) Hup() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.hups++
	return nil
}
func (p *fakeSshdProc) Pid() int { return p.pid }

func (p *fakeSshdProc) hupCount() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.hups
}

// say writes one log line the supervisor's reader will pick up.
func (p *fakeSshdProc) say(line string) { _, _ = io.WriteString(p.w, line+"\n") }

// exit ends the log stream, which is how the supervisor learns the child is gone.
func (p *fakeSshdProc) exit() {
	p.mu.Lock()
	p.running = false
	p.mu.Unlock()
	_ = p.w.Close()
}

// newTestSshd builds an Sshd over a t.TempDir() volume with a fixed environment and no real sleeps.
func newTestSshd(t *testing.T, env []string) *Sshd {
	t.Helper()
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Sshd: true, SshdDir: t.TempDir()})
	s := NewSshd(cfg)
	s.environ = func() []string { return env }
	s.sleep = func(ctx context.Context, _ time.Duration) bool { return ctx.Err() == nil }
	return s
}

// waitForState polls the capability's status until it reports state, failing the test on timeout.
func waitForState(t *testing.T, s *Sshd, state contracts.SshdState) contracts.SshdStatus {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if status := s.Status(); status.State == state {
			return status
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("state = %q, want %q", s.Status().State, state)
	return contracts.SshdStatus{}
}

// scriptedProcs installs a spawn seam that hands each start a fresh fakeSshdProc, delivered on the
// returned channel. The release func ends every child it made, so a cancelled supervisor is never
// left blocked reading one.
func scriptedProcs(s *Sshd) (<-chan *fakeSshdProc, func()) {
	procs := make(chan *fakeSshdProc, 16)
	var mu sync.Mutex
	var live []*fakeSshdProc
	s.spawn = func(string) (sshdProc, error) {
		p := newFakeSshdProc()
		mu.Lock()
		live = append(live, p)
		mu.Unlock()
		procs <- p
		return p, nil
	}
	return procs, func() {
		mu.Lock()
		defer mu.Unlock()
		for _, p := range live {
			p.exit()
		}
	}
}

// supervise starts Run over s's installed spawn seam and registers the cleanup that cancels it,
// releases any child it is blocked reading, and waits for it to return. Without the wait a
// t.TempDir() removal races the supervisor's next render.
func supervise(t *testing.T, s *Sshd, release func()) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { s.Run(ctx); close(done) }()
	t.Cleanup(func() {
		cancel()
		if release != nil {
			release()
		}
		select {
		case <-done:
		case <-time.After(2 * time.Second):
			t.Error("the sshd supervisor did not stop")
		}
	})
}

// -- capability gating --

func TestSshdDisabledWithoutAContractBlock(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{SshdDir: t.TempDir()})
	s := NewSshd(cfg)
	if s.Enabled() {
		t.Errorf("Enabled() = true, want false without an sshd block")
	}
	if got := s.Status().State; got != contracts.SshdStateDisabled {
		t.Errorf("state = %q, want disabled", got)
	}
	// Run must return at once rather than parking on the identity wait.
	done := make(chan struct{})
	go func() { s.Run(context.Background()); close(done) }()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Run did not return for a capability that is not composed")
	}
}

func TestSshdComposedStartsAwaitingIdentity(t *testing.T) {
	s := newTestSshd(t, nil)
	if !s.Enabled() {
		t.Fatalf("Enabled() = false, want true with an sshd block")
	}
	if got := s.Status().State; got != contracts.SshdStateAwaitingIdentity {
		t.Errorf("state = %q, want awaiting-identity before the first push", got)
	}
	if s.Status().Url != nil {
		t.Errorf("url = %v, want nil while not running", *s.Status().Url)
	}
}

// -- rendering --

func TestSshdRenderConfigFollowsTheContract(t *testing.T) {
	s := newTestSshd(t, []string{"PATH=/usr/bin"})
	if err := s.renderConfig(); err != nil {
		t.Fatalf("renderConfig: %v", err)
	}
	got := readFile(t, s.path(sshdConfigFile))

	dir := s.cfg.SshdDir
	for _, want := range []string{
		"Port 44522\n",
		"HostKey " + filepath.Join(dir, "ssh_host_key") + "\n",
		"AuthorizedKeysFile " + filepath.Join(dir, "authorized_keys") + "\n",
		"UsePAM no\n",
		"AllowUsers ubuntu\n",
		"PubkeyAuthentication yes\n",
		"PasswordAuthentication no\n",
		"KbdInteractiveAuthentication no\n",
		// Ruling 4: an autonomous agent runs as this uid, so the operator's agent keys never reach it.
		"AllowAgentForwarding no\n",
		// VS Code port forwarding to localhost services needs this one.
		"AllowTcpForwarding yes\n",
		"PermitUserEnvironment no\n",
		// WinSCP over SFTP, in-process so it works unprivileged.
		"Subsystem sftp internal-sftp\n",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("sshd_config is missing %q\n---\n%s", want, got)
		}
	}
	// No certificate delivered yet, so the daemon must not be pointed at a file that is not there.
	if strings.Contains(got, "HostCertificate") {
		t.Errorf("sshd_config carries HostCertificate with no certificate on the volume\n---\n%s", got)
	}
	// The config carries the session environment, including GH_TOKEN — it is not world-readable.
	info, err := os.Stat(s.path(sshdConfigFile))
	if err != nil {
		t.Fatalf("stat config: %v", err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Errorf("sshd_config mode = %v, want 0600", info.Mode().Perm())
	}
}

func TestSshdRenderConfigNamesTheCertificateOnceDelivered(t *testing.T) {
	s := newTestSshd(t, nil)
	key, signer := makeHostKey(t)
	cert := signHostCert(t, signer, "ns-proj-abc123.home", time.Now().Add(168*time.Hour))
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &cert}); err != nil {
		t.Fatalf("SetHostIdentity: %v", err)
	}
	if err := s.renderConfig(); err != nil {
		t.Fatalf("renderConfig: %v", err)
	}
	want := "HostCertificate " + filepath.Join(s.cfg.SshdDir, "ssh_host_key-cert.pub") + "\n"
	if got := readFile(t, s.path(sshdConfigFile)); !strings.Contains(got, want) {
		t.Errorf("sshd_config is missing %q\n---\n%s", want, got)
	}
}

func TestSshdSetEnvIsOneLine(t *testing.T) {
	s := newTestSshd(t, []string{
		"PATH=/toolchain/bin:/usr/bin",
		"GH_TOKEN=ghp_secret",
		"KUBECODER_ENV_ID=ns-proj-abc123",
		`QUOTED=he said "hi"`,
		`BACKSLASH=a\b`,
		"SPACEY=a b c",
		// sshd owns these for the session; the worker's copies must not override them.
		"SSH_AUTH_SOCK=/tmp/agent",
		"SSH_CLIENT=1.2.3.4",
		"PWD=/work",
		"OLDPWD=/",
		"SHLVL=2",
		"_=/usr/bin/env",
		"TERM=xterm",
		// A value that cannot ride a config line at all.
		"MULTILINE=first\nsecond",
	})
	if err := s.renderConfig(); err != nil {
		t.Fatalf("renderConfig: %v", err)
	}
	got := readFile(t, s.path(sshdConfigFile))

	var setEnv []string
	for _, line := range strings.Split(got, "\n") {
		if strings.HasPrefix(line, "SetEnv ") {
			setEnv = append(setEnv, line)
		}
	}
	// sshd honours only the FIRST SetEnv directive, so a second line would silently drop everything
	// on it.
	if len(setEnv) != 1 {
		t.Fatalf("SetEnv line count = %d, want exactly 1\n---\n%s", len(setEnv), got)
	}
	line := setEnv[0]
	for _, want := range []string{
		`PATH="/toolchain/bin:/usr/bin"`,
		`GH_TOKEN="ghp_secret"`,
		`KUBECODER_ENV_ID="ns-proj-abc123"`,
		`QUOTED="he said \"hi\""`,
		`BACKSLASH="a\\b"`,
		`SPACEY="a b c"`,
	} {
		if !strings.Contains(line, want) {
			t.Errorf("SetEnv line is missing %q\n---\n%s", want, line)
		}
	}
	for _, unwanted := range []string{"SSH_AUTH_SOCK", "SSH_CLIENT", "PWD=", "OLDPWD", "SHLVL", "TERM=", "MULTILINE"} {
		if strings.Contains(line, unwanted) {
			t.Errorf("SetEnv line carries %q, which the session owns\n---\n%s", unwanted, line)
		}
	}
	// The config must stay one line per directive: a rendered newline would truncate it.
	if strings.Contains(line, "second") {
		t.Errorf("a multi-line value reached the config\n---\n%s", line)
	}
}

func TestSshdRenderAuthorizedKeysFromTheContract(t *testing.T) {
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{
		Sshd:     true,
		SshdDir:  t.TempDir(),
		SshdKeys: []string{"ssh-ed25519 AAAA1 pieter@workstation", "  ssh-ed25519 AAAA2 pieter@laptop  "},
	})
	s := NewSshd(cfg)
	if err := s.renderAuthorizedKeys(); err != nil {
		t.Fatalf("renderAuthorizedKeys: %v", err)
	}
	want := "ssh-ed25519 AAAA1 pieter@workstation\nssh-ed25519 AAAA2 pieter@laptop\n"
	if got := readFile(t, s.path(sshdAuthorizedKeysFile)); got != want {
		t.Errorf("authorized_keys = %q, want %q", got, want)
	}
}

// -- the host-identity push --

func TestSshdSetHostIdentityWritesTheVolume(t *testing.T) {
	s := newTestSshd(t, nil)
	key, signer := makeHostKey(t)
	notAfter := time.Now().Add(168 * time.Hour).Truncate(time.Second)
	cert := signHostCert(t, signer, "ns-proj-abc123.home", notAfter)

	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &cert}); err != nil {
		t.Fatalf("SetHostIdentity: %v", err)
	}
	if got := readFile(t, s.path(sshdHostKeyFile)); got != key {
		t.Errorf("host key on the volume differs from the pushed one")
	}
	if got := readFile(t, s.path(sshdHostCertFile)); got != cert {
		t.Errorf("host certificate on the volume differs from the pushed one")
	}
	for _, name := range []string{sshdHostKeyFile, sshdHostCertFile} {
		info, err := os.Stat(s.path(name))
		if err != nil {
			t.Fatalf("stat %s: %v", name, err)
		}
		if info.Mode().Perm() != 0o600 {
			t.Errorf("%s mode = %v, want 0600", name, info.Mode().Perm())
		}
	}
	if got := s.certNotAfter(); got == nil || !got.Equal(notAfter.UTC()) {
		t.Errorf("certNotAfter = %v, want %v", got, notAfter.UTC())
	}
}

func TestSshdSetHostIdentityWithoutACertificateClearsTheOldOne(t *testing.T) {
	s := newTestSshd(t, nil)
	key, signer := makeHostKey(t)
	cert := signHostCert(t, signer, "ns-proj-abc123.home", time.Now().Add(168*time.Hour))
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &cert}); err != nil {
		t.Fatalf("first push: %v", err)
	}
	// A CA outage puts the controller back on a bare key; the stale certificate must not survive it.
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key}); err != nil {
		t.Fatalf("second push: %v", err)
	}
	if _, err := os.Stat(s.path(sshdHostCertFile)); !os.IsNotExist(err) {
		t.Errorf("stat certificate = %v, want not-exist after a bare-key push", err)
	}
	if got := s.certNotAfter(); got != nil {
		t.Errorf("certNotAfter = %v, want nil with no certificate in play", got)
	}
}

func TestSshdSetHostIdentityRejectsAnUnusableBody(t *testing.T) {
	key, signer := makeHostKey(t)
	good := signHostCert(t, signer, "ns-proj-abc123.home", time.Now().Add(168*time.Hour))
	garbage := "not a certificate"

	for _, tc := range []struct {
		name     string
		identity contracts.SshdHostIdentity
	}{
		{"empty key", contracts.SshdHostIdentity{}},
		{"unparseable key", contracts.SshdHostIdentity{PrivateKey: "-----BEGIN OPENSSH PRIVATE KEY-----\nnope\n"}},
		{"unparseable certificate", contracts.SshdHostIdentity{PrivateKey: key, Certificate: &garbage}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := newTestSshd(t, nil)
			// Seed a usable identity: the rejection must leave exactly it in place.
			if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &good}); err != nil {
				t.Fatalf("seed: %v", err)
			}
			if err := s.SetHostIdentity(tc.identity); err == nil {
				t.Fatalf("SetHostIdentity accepted %s", tc.name)
			}
			if got := readFile(t, s.path(sshdHostKeyFile)); got != key {
				t.Errorf("the rejected push moved the host key")
			}
			if got := readFile(t, s.path(sshdHostCertFile)); got != good {
				t.Errorf("the rejected push moved the certificate")
			}
		})
	}
}

func TestSshdSetHostIdentityHupsARunningDaemon(t *testing.T) {
	s := newTestSshd(t, nil)
	key, signer := makeHostKey(t)
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key}); err != nil {
		t.Fatalf("bare-key push: %v", err)
	}

	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	proc := <-procs
	proc.say("Server listening on 0.0.0.0 port 44522.")
	running := waitForState(t, s, contracts.SshdStateRunning)
	if running.CertificateNotAfter != nil {
		t.Errorf("certificateNotAfter = %v, want nil on a bare host key", running.CertificateNotAfter)
	}
	if running.Url == nil {
		t.Fatalf("url = nil while running")
	}

	// The certificate lands under the running daemon: it re-reads on SIGHUP, keeping live sessions.
	notAfter := time.Now().Add(168 * time.Hour).Truncate(time.Second)
	cert := signHostCert(t, signer, "ns-proj-abc123.home", notAfter)
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &cert}); err != nil {
		t.Fatalf("certificate push: %v", err)
	}
	if got := proc.hupCount(); got != 1 {
		t.Errorf("SIGHUPs = %d, want 1", got)
	}
	status := s.Status()
	if status.State != contracts.SshdStateRunning {
		t.Errorf("state = %q, want running (a re-read drops no session)", status.State)
	}
	if status.CertificateNotAfter == nil || !status.CertificateNotAfter.Equal(notAfter.UTC()) {
		t.Errorf("certificateNotAfter = %v, want %v", status.CertificateNotAfter, notAfter.UTC())
	}
	if got := readFile(t, s.path(sshdConfigFile)); !strings.Contains(got, "HostCertificate") {
		t.Errorf("the re-rendered config does not name the new certificate\n---\n%s", got)
	}
}

// -- supervision --

func TestSshdRunWaitsForTheFirstPush(t *testing.T) {
	s := newTestSshd(t, nil)
	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	select {
	case <-procs:
		t.Fatal("sshd spawned before any host identity was pushed")
	case <-time.After(50 * time.Millisecond):
	}
	if got := s.Status().State; got != contracts.SshdStateAwaitingIdentity {
		t.Errorf("state = %q, want awaiting-identity", got)
	}

	key, _ := makeHostKey(t)
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key}); err != nil {
		t.Fatalf("SetHostIdentity: %v", err)
	}
	var proc *fakeSshdProc
	select {
	case proc = <-procs:
	case <-time.After(2 * time.Second):
		t.Fatal("the push did not start sshd")
	}
	proc.say("Server listening on 0.0.0.0 port 44522.")
	status := waitForState(t, s, contracts.SshdStateRunning)
	want := "vscode://vscode-remote/ssh-remote+ubuntu@ns-proj-abc123.home/work/proj?windowId=_blank"
	if status.Url == nil || *status.Url != want {
		t.Errorf("url = %v, want %q", status.Url, want)
	}
}

func TestSshdRunStartsFromAnIdentityLeftOnTheVolume(t *testing.T) {
	// A container restart leaves the memory-backed volume in place, so the worker comes back without
	// waiting for a new push.
	s := newTestSshd(t, nil)
	key, _ := makeHostKey(t)
	if err := os.WriteFile(s.path(sshdHostKeyFile), []byte(key), 0o600); err != nil {
		t.Fatalf("seed host key: %v", err)
	}
	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	proc := <-procs
	proc.say("Server listening on 0.0.0.0 port 44522.")
	waitForState(t, s, contracts.SshdStateRunning)
}

func TestSshdRunRestartsTheChildOnExit(t *testing.T) {
	s := newTestSshd(t, nil)
	key, _ := makeHostKey(t)
	if err := os.WriteFile(s.path(sshdHostKeyFile), []byte(key), 0o600); err != nil {
		t.Fatalf("seed host key: %v", err)
	}
	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	first := <-procs
	first.say("Server listening on 0.0.0.0 port 44522.")
	waitForState(t, s, contracts.SshdStateRunning)
	first.exit()

	select {
	case second := <-procs:
		second.say("Server listening on 0.0.0.0 port 44522.")
		waitForState(t, s, contracts.SshdStateRunning)
	case <-time.After(2 * time.Second):
		t.Fatal("sshd was not restarted after its child exited")
	}
}

func TestSshdRunBacksOffOnRepeatedSpawnFailure(t *testing.T) {
	s := newTestSshd(t, nil)
	key, _ := makeHostKey(t)
	if err := os.WriteFile(s.path(sshdHostKeyFile), []byte(key), 0o600); err != nil {
		t.Fatalf("seed host key: %v", err)
	}
	var mu sync.Mutex
	var delays []time.Duration
	attempts := make(chan struct{}, 1)
	s.spawn = func(string) (sshdProc, error) {
		// Non-blocking, so the supervisor keeps looping (and backing off) whether or not the test is
		// still reading — a blocked spawn would deadlock the cleanup's wait.
		select {
		case attempts <- struct{}{}:
		default:
		}
		return nil, os.ErrPermission
	}
	s.sleep = func(ctx context.Context, d time.Duration) bool {
		mu.Lock()
		delays = append(delays, d)
		mu.Unlock()
		return ctx.Err() == nil
	}
	supervise(t, s, nil)

	for i := 0; i < 4; i++ {
		select {
		case <-attempts:
		case <-time.After(2 * time.Second):
			t.Fatalf("spawn attempt %d never came", i+1)
		}
	}
	waitForState(t, s, contracts.SshdStateFailed)

	mu.Lock()
	defer mu.Unlock()
	if len(delays) < 3 {
		t.Fatalf("backoff delays = %v, want at least 3", delays)
	}
	if delays[0] != sshdRestartBackoffMin {
		t.Errorf("first backoff = %v, want %v", delays[0], sshdRestartBackoffMin)
	}
	if delays[1] <= delays[0] || delays[2] <= delays[1] {
		t.Errorf("backoff did not grow across failures: %v", delays[:3])
	}
}

func TestSshdRunStopsOnContextCancel(t *testing.T) {
	s := newTestSshd(t, nil)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { s.Run(ctx); close(done) }()
	waitForState(t, s, contracts.SshdStateAwaitingIdentity)
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Run did not return on context cancel")
	}
}

func TestSshdStartProcReportsStarting(t *testing.T) {
	s := newTestSshd(t, nil)
	proc := newFakeSshdProc()
	defer proc.exit()
	s.spawn = func(string) (sshdProc, error) { return proc, nil }

	if _, err := s.startProc(); err != nil {
		t.Fatalf("startProc: %v", err)
	}
	status := s.Status()
	if status.State != contracts.SshdStateStarting {
		t.Errorf("state = %q, want starting", status.State)
	}
	if status.Url != nil {
		t.Errorf("url = %q, want nil before the daemon is listening", *status.Url)
	}
}

func TestSshdArgs(t *testing.T) {
	got := sshdArgs("/run/kubecoder-sshd/sshd_config")
	want := []string{"-D", "-e", "-f", "/run/kubecoder-sshd/sshd_config"}
	if strings.Join(got, " ") != strings.Join(want, " ") {
		t.Errorf("sshdArgs = %v, want %v", got, want)
	}
	// sshd re-execs argv[0] on SIGHUP, so the binary is named absolutely.
	if !filepath.IsAbs(sshdBinary) {
		t.Errorf("sshdBinary = %q, want an absolute path", sshdBinary)
	}
}

// -- status detail --

func TestSshdStatusSignalFiresOnEveryTransition(t *testing.T) {
	s := newTestSshd(t, nil)
	var mu sync.Mutex
	pokes := 0
	s.statusSignal = func() { mu.Lock(); pokes++; mu.Unlock() }
	key, _ := makeHostKey(t)
	if err := os.WriteFile(s.path(sshdHostKeyFile), []byte(key), 0o600); err != nil {
		t.Fatalf("seed host key: %v", err)
	}
	procs, release := scriptedProcs(s)
	supervise(t, s, release)

	proc := <-procs
	proc.say("Server listening on 0.0.0.0 port 44522.")
	waitForState(t, s, contracts.SshdStateRunning)

	mu.Lock()
	defer mu.Unlock()
	if pokes < 2 {
		t.Errorf("status pokes = %d, want at least one per transition (starting, running)", pokes)
	}
}

func TestSshdCertNotAfterIgnoresACertificateWithNoExpiry(t *testing.T) {
	s := newTestSshd(t, nil)
	key, signer := makeHostKey(t)
	cert := signHostCert(t, signer, "ns-proj-abc123.home", time.Now().Add(168*time.Hour))
	if err := s.SetHostIdentity(contracts.SshdHostIdentity{PrivateKey: key, Certificate: &cert}); err != nil {
		t.Fatalf("SetHostIdentity: %v", err)
	}
	forever := signHostCertForever(t, signer, "ns-proj-abc123.home")
	if err := os.WriteFile(s.path(sshdHostCertFile), []byte(forever), 0o600); err != nil {
		t.Fatalf("write forever cert: %v", err)
	}
	if got := s.certNotAfter(); got != nil {
		t.Errorf("certNotAfter = %v, want nil for a certificate that never expires", got)
	}
}

// signHostCertForever signs a host certificate with OpenSSH's no-expiry sentinel.
func signHostCertForever(t *testing.T, subject ssh.Signer, principal string) string {
	t.Helper()
	_, caPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatalf("generate ca key: %v", err)
	}
	ca, err := ssh.NewSignerFromKey(caPriv)
	if err != nil {
		t.Fatalf("ca signer: %v", err)
	}
	cert := &ssh.Certificate{
		Key:             subject.PublicKey(),
		CertType:        ssh.HostCert,
		KeyId:           principal,
		ValidPrincipals: []string{principal},
		ValidBefore:     ssh.CertTimeInfinity,
	}
	if err := cert.SignCert(rand.Reader, ca); err != nil {
		t.Fatalf("sign cert: %v", err)
	}
	return string(ssh.MarshalAuthorizedKey(cert))
}

func TestSshdDeepLinkPointsAtTheLoneWorkspaceFile(t *testing.T) {
	work := t.TempDir()
	project := filepath.Join(work, "proj")
	if err := os.MkdirAll(project, 0o755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(project, "Proj.code-workspace"), []byte("{}"), 0o644); err != nil {
		t.Fatalf("write workspace: %v", err)
	}
	cfg := internaltest.MakeConfig(internaltest.SettingsOpts{Sshd: true, SshdDir: t.TempDir(), WorkRoot: work})
	s := NewSshd(cfg)
	want := "vscode://vscode-remote/ssh-remote+ubuntu@ns-proj-abc123.home/" +
		filepath.Base(work) + "/proj/Proj.code-workspace?windowId=_blank"
	if got := s.deepLink(); got != want {
		t.Errorf("deepLink() = %q, want %q", got, want)
	}
}
