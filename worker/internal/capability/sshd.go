package capability

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/crypto/ssh"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

const (
	// sshdBinary is spawned by ABSOLUTE path: sshd re-execs argv[0] on SIGHUP, so a relative one
	// would break the host-identity re-read.
	sshdBinary = "/usr/sbin/sshd"
	// sshdUser is the only login sshd accepts and the authority the Remote-SSH deep link carries. The
	// daemon runs unprivileged as uid 1000, so it can only spawn sessions as itself anyway.
	sshdUser = "ubuntu"
	// sshdListeningPrefix is sshd's own `-e` startup banner ("Server listening on 0.0.0.0 port
	// 44522."), the signal that the daemon is accepting connections. Verified against OpenSSH 10.0p2.
	sshdListeningPrefix = "Server listening on "
)

// The files the worker renders into the capability's volume.
const (
	sshdConfigFile         = "sshd_config"
	sshdAuthorizedKeysFile = "authorized_keys"
	sshdHostKeyFile        = "ssh_host_key"
	// sshdHostCertFile carries the `-cert.pub` suffix OpenSSH's HostCertificate expects beside the
	// key it certifies.
	sshdHostCertFile = "ssh_host_key-cert.pub"
)

// The restart backoff bounds. A child that reached its listening banner resets the delay to the
// minimum, so a long-lived daemon that crashes once comes straight back.
const (
	sshdRestartBackoffMin = 1 * time.Second
	sshdRestartBackoffMax = 30 * time.Second
)

// setEnvDenied are the variables the session owns and the worker must not overwrite out of its own
// process environment. `SSH_*` is denied by prefix, not by this table.
var setEnvDenied = map[string]bool{"PWD": true, "OLDPWD": true, "SHLVL": true, "_": true, "TERM": true}

// sshdProc is an abstract handle over the spawned sshd child so the supervision loop is testable
// without a real daemon.
type sshdProc interface {
	// Log returns sshd's `-e` output — the only place it reports listening and failure.
	Log() io.Reader
	// Running reports whether the process is still alive.
	Running() bool
	// Hup sends SIGHUP, which makes sshd re-exec itself and re-read its config, host key and host
	// certificate WITHOUT touching the sessions its forked children own.
	Hup() error
	// Pid is the listener's process id, which a SIGHUP re-exec keeps: every connection is its child.
	Pid() int
}

// Sshd is the unprivileged OpenSSH daemon the worker supervises inside the dev container. It renders
// sshd_config and authorized_keys from the input contract and writes the host identity the
// controller pushes, all into the dev-container-only memory-backed volume — `~/.ssh` is never
// consulted and nothing CA-related lives in the pod.
//
// There is no start/stop pair: the capability is deployment-wide, so the daemon runs for as long as
// the pod does and the supervisor restarts it on exit. It is not a setup step and never gates
// /readyz.
type Sshd struct {
	cfg *config.Config

	// opMu serializes the render -> spawn -> setProc sequence against a concurrent host-identity push
	// (write -> render -> SIGHUP), so a push can never signal a process the supervisor is replacing
	// and sshd never reads a half-rendered config. It is DISTINCT from s.mu (the short field guard);
	// lock order is always opMu -> mu (mu never acquires opMu).
	opMu   sync.Mutex
	mu     sync.Mutex
	status contracts.SshdStatus
	proc   sshdProc

	// identity is the "a host identity landed" poke — buffered 1, filled non-blockingly by
	// SetHostIdentity and drained by the supervisor's awaiting-identity wait, so the controller's
	// first push starts the daemon without a polling loop.
	identity chan struct{}

	// seams (overridable in tests)
	spawn   func(configPath string) (sshdProc, error)
	sleep   func(ctx context.Context, d time.Duration) bool
	environ func() []string

	// statusSignal is the worker-status freshness poke (status-changed) fired from inside set(), the
	// sshd half of the whole-/status signal (D126). Coupling it to the sole status writer means every
	// transition pokes the controller without a call at each site. It defaults to a no-op so NewSshd's
	// signature stays stable; main.go wires the shared closure via SetStatusSignal.
	statusSignal func()
	// loginSignal fires on every authentication sshd logs, so a session too short for a sampled count
	// to see still reaches the environment's use. It defaults to a no-op; main.go wires it via
	// SetLoginSignal.
	loginSignal func()
	// procRoot is the process filesystem OpenSessions reads; tests point it at a fixture tree.
	procRoot string
}

// NewSshd builds an Sshd for the given config wired to the production seams. A config that carries no
// sshd block yields a permanently `disabled` capability whose Run returns at once.
func NewSshd(cfg *config.Config) *Sshd {
	s := &Sshd{
		cfg:          cfg,
		status:       contracts.SshdStatus{State: contracts.SshdStateDisabled},
		identity:     make(chan struct{}, 1),
		sleep:        sleepUntil,
		environ:      os.Environ,
		statusSignal: func() {},
		loginSignal:  func() {},
		procRoot:     "/proc",
	}
	if s.Enabled() {
		s.status.State = contracts.SshdStateAwaitingIdentity
	}
	s.spawn = s.osSpawn
	return s
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewSshd). In-package tests set the field directly.
func (s *Sshd) SetStatusSignal(signal func()) {
	s.statusSignal = signal
}

// SetLoginSignal wires the callback fired on each authentication sshd logs (called once from main.go
// after NewSshd). It runs on the supervisor's log reader.
func (s *Sshd) SetLoginSignal(signal func()) {
	s.loginSignal = signal
}

// Enabled reports whether the env carries an sshd capability.
func (s *Sshd) Enabled() bool { return s.cfg.Env.Sshd != nil }

// Status returns the current sshd status under the lock.
func (s *Sshd) Status() contracts.SshdStatus {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.status
}

// setState publishes a transition. `url` and `certificateNotAfter` are derived here rather than
// carried by the caller, so the deep link is present exactly while the state is `running` and the
// expiry always reflects the certificate currently on the volume.
func (s *Sshd) setState(state contracts.SshdState) {
	status := contracts.SshdStatus{State: state}
	if state == contracts.SshdStateRunning {
		url := s.deepLink()
		status.Url = &url
		status.CertificateNotAfter = s.certNotAfter()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.status = status
	// Fire the poke AFTER the status is set, under s.mu, so a re-reading controller always observes
	// the just-set transition. Best-effort and non-blocking, so firing under the lock never stalls
	// the supervisor.
	s.statusSignal()
}

// deepLink builds the Remote-SSH deep link the worker reports as sshd's `url`, over the same
// single-workspace-else-folder path rule as the tunnel's. Naming the user in the authority is what
// makes the link work with no client-side `Host` stanza.
func (s *Sshd) deepLink() string {
	return "vscode://vscode-remote/ssh-remote+" + sshdUser + "@" + s.cfg.Env.Sshd.Host + "/" +
		deepLinkPath(s.cfg) + "?windowId=_blank"
}

func (s *Sshd) path(name string) string { return filepath.Join(s.cfg.SshdDir, name) }

// -- host identity --

// SetHostIdentity writes the controller's push — the whole identity, every time — and brings sshd
// onto it: a running daemon re-reads key and certificate on SIGHUP without dropping live sessions, a
// daemon that has not started yet is started by the supervisor this poke releases. The write is
// all-or-nothing: a body that does not parse is rejected before anything on the volume moves, so the
// previous identity stays in place.
func (s *Sshd) SetHostIdentity(id contracts.SshdHostIdentity) error {
	key := []byte(id.PrivateKey)
	if _, err := ssh.ParsePrivateKey(key); err != nil {
		return fmt.Errorf("host private key does not parse: %w", err)
	}
	var cert []byte
	if id.Certificate != nil {
		cert = []byte(*id.Certificate)
		if _, err := parseHostCert(cert); err != nil {
			return fmt.Errorf("host certificate does not parse: %w", err)
		}
	}

	s.opMu.Lock()
	defer s.opMu.Unlock()

	if err := os.MkdirAll(s.cfg.SshdDir, 0o700); err != nil {
		return err
	}
	if err := writeSecret(s.path(sshdHostKeyFile), key); err != nil {
		return err
	}
	if cert == nil {
		if err := os.Remove(s.path(sshdHostCertFile)); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	} else if err := writeSecret(s.path(sshdHostCertFile), cert); err != nil {
		return err
	}

	proc := s.getProc()
	if proc == nil || !proc.Running() {
		s.pokeIdentity()
		return nil
	}
	// The HostCertificate line appears and disappears with the file, so the config is re-rendered
	// before the running daemon is told to re-read it.
	if err := s.renderConfig(); err != nil {
		return err
	}
	if err := proc.Hup(); err != nil {
		return err
	}
	// The banner does not fire a second transition, so a certificate that arrives under a running
	// daemon publishes its new expiry here.
	if s.Status().State == contracts.SshdStateRunning {
		s.setState(contracts.SshdStateRunning)
	}
	return nil
}

// pokeIdentity releases the supervisor's awaiting-identity wait. The channel is buffered 1 and the
// poke is a pure edge, so a full buffer already says what this call would.
func (s *Sshd) pokeIdentity() {
	select {
	case s.identity <- struct{}{}:
	default:
	}
}

// certNotAfter reads the delivered host certificate's expiry off the volume, returning nil when no
// certificate is in play — a bare host key is a running sshd, not a failure. A certificate signed
// with no expiry at all also reports nil.
func (s *Sshd) certNotAfter() *time.Time {
	raw, err := os.ReadFile(s.path(sshdHostCertFile))
	if err != nil {
		return nil
	}
	cert, err := parseHostCert(raw)
	if err != nil || cert.ValidBefore == ssh.CertTimeInfinity {
		return nil
	}
	notAfter := time.Unix(int64(cert.ValidBefore), 0).UTC()
	return &notAfter
}

// parseHostCert parses one OpenSSH certificate line
// (`ssh-ed25519-cert-v01@openssh.com AAAA… host`) into its certificate.
func parseHostCert(raw []byte) (*ssh.Certificate, error) {
	pub, _, _, _, err := ssh.ParseAuthorizedKey(raw)
	if err != nil {
		return nil, err
	}
	cert, ok := pub.(*ssh.Certificate)
	if !ok {
		return nil, errors.New("not an SSH certificate")
	}
	return cert, nil
}

// writeSecret writes data 0600 through a same-directory temp file and a rename, so neither a reader
// nor an sshd re-reading on SIGHUP can observe a half-written key.
func writeSecret(path string, data []byte) error {
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// -- rendering --

// renderConfig writes sshd_config from the input contract and the worker's own environment.
func (s *Sshd) renderConfig() error {
	if err := os.MkdirAll(s.cfg.SshdDir, 0o700); err != nil {
		return err
	}
	var b strings.Builder
	fmt.Fprintf(&b, "Port %d\n", s.cfg.Env.Sshd.Port)
	fmt.Fprintf(&b, "HostKey %s\n", s.path(sshdHostKeyFile))
	if _, err := os.Stat(s.path(sshdHostCertFile)); err == nil {
		fmt.Fprintf(&b, "HostCertificate %s\n", s.path(sshdHostCertFile))
	}
	b.WriteString("PidFile none\n")
	b.WriteString("UsePAM no\n")
	fmt.Fprintf(&b, "AllowUsers %s\n", sshdUser)
	b.WriteString("PubkeyAuthentication yes\n")
	b.WriteString("PasswordAuthentication no\n")
	b.WriteString("KbdInteractiveAuthentication no\n")
	fmt.Fprintf(&b, "AuthorizedKeysFile %s\n", s.path(sshdAuthorizedKeysFile))
	b.WriteString("StrictModes no\n")
	b.WriteString("AllowAgentForwarding no\n")
	b.WriteString("AllowTcpForwarding yes\n")
	b.WriteString("X11Forwarding no\n")
	b.WriteString("PermitUserEnvironment no\n")
	b.WriteString(s.setEnvLine())
	b.WriteString("Subsystem sftp internal-sftp\n")
	b.WriteString("ClientAliveInterval 30\n")
	b.WriteString("ClientAliveCountMax 3\n")
	b.WriteString("UseDNS no\n")
	b.WriteString("PrintMotd no\n")
	b.WriteString("PrintLastLog no\n")
	return writeSecret(s.path(sshdConfigFile), []byte(b.String()))
}

// setEnvLine renders the worker's own environment as sshd's SetEnv line, so an SSH login, the
// Remote-SSH server bootstrap, its extension host, its terminals and sftp all get KUBECODER_*,
// GH_TOKEN, the toolchain PATH and the profile env — the environment a tunnel terminal inherits for
// free — instead of sshd's sanitised default.
//
// Everything rides ONE line: sshd honours only the FIRST SetEnv directive in a config file, so a
// second line would silently drop every variable on it (verified against OpenSSH 10.0p2, which also
// takes a line this long and these escapes). Values are double-quoted with `\` and `"` escaped,
// which is sshd's own config-token quoting; a value carrying a newline cannot be expressed on a
// config line at all and is dropped rather than corrupting the file.
func (s *Sshd) setEnvLine() string {
	environ := s.environ()
	pairs := make([]string, 0, len(environ))
	for _, kv := range environ {
		name, value, found := strings.Cut(kv, "=")
		if !found || name == "" || strings.HasPrefix(name, "SSH_") || setEnvDenied[name] {
			continue
		}
		if strings.ContainsAny(value, "\n\r") {
			slog.Warn("dropping multi-line variable from the sshd session environment", "name", name)
			continue
		}
		pairs = append(pairs, name+"="+quoteSetEnv(value))
	}
	if len(pairs) == 0 {
		return ""
	}
	sort.Strings(pairs)
	return "SetEnv " + strings.Join(pairs, " ") + "\n"
}

func quoteSetEnv(value string) string {
	return `"` + strings.NewReplacer(`\`, `\\`, `"`, `\"`).Replace(value) + `"`
}

// renderAuthorizedKeys writes the operator's public keys from the input contract. They are the whole
// user-auth story — pubkey only, no PAM, no passwords — and they replace the default
// AuthorizedKeysFile, so `~/.ssh` is never consulted.
func (s *Sshd) renderAuthorizedKeys() error {
	if err := os.MkdirAll(s.cfg.SshdDir, 0o700); err != nil {
		return err
	}
	var b strings.Builder
	for _, key := range s.cfg.Env.Sshd.AuthorizedKeys {
		if line := strings.TrimSpace(key); line != "" {
			b.WriteString(line)
			b.WriteString("\n")
		}
	}
	return writeSecret(s.path(sshdAuthorizedKeysFile), []byte(b.String()))
}

// -- supervision --

// Run supervises sshd for the pod's life: it waits for a host identity (the controller's first push,
// or the one a container restart left on the volume), renders the config, spawns the daemon and
// restarts it with backoff whenever it exits. It returns when ctx is cancelled, and immediately when
// the capability is not composed.
func (s *Sshd) Run(ctx context.Context) {
	if !s.Enabled() {
		return
	}
	backoff := sshdRestartBackoffMin
	for {
		if !s.awaitIdentity(ctx) {
			return
		}
		reachedRunning, err := s.runOnce()
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			slog.Error("sshd failed to start", "error", err)
		} else {
			slog.Warn("sshd exited; restarting")
		}
		s.setState(contracts.SshdStateFailed)
		if reachedRunning {
			backoff = sshdRestartBackoffMin
		}
		if !s.sleep(ctx, backoff) {
			return
		}
		backoff = min(backoff*2, sshdRestartBackoffMax)
	}
}

// awaitIdentity blocks until a host key is on the volume. The volume survives a container restart,
// so a restarted worker usually finds one already there and never waits — no new push is needed to
// bring sshd back. It reports false when ctx was cancelled first.
func (s *Sshd) awaitIdentity(ctx context.Context) bool {
	for {
		if _, err := os.Stat(s.path(sshdHostKeyFile)); err == nil {
			return true
		}
		s.setState(contracts.SshdStateAwaitingIdentity)
		select {
		case <-ctx.Done():
			return false
		case <-s.identity:
		}
	}
}

// runOnce renders and runs one sshd child to completion, reporting whether it ever reached `running`
// — the signal that resets the restart backoff.
func (s *Sshd) runOnce() (bool, error) {
	proc, err := s.startProc()
	if err != nil {
		return false, err
	}
	reachedRunning := s.readOutput(proc)
	s.setProc(nil)
	return reachedRunning, nil
}

// startProc runs the serialized render -> spawn -> setProc -> set(starting) sequence under opMu, so a
// host-identity push cannot interleave with it.
func (s *Sshd) startProc() (sshdProc, error) {
	s.opMu.Lock()
	defer s.opMu.Unlock()

	if err := s.renderAuthorizedKeys(); err != nil {
		return nil, err
	}
	if err := s.renderConfig(); err != nil {
		return nil, err
	}
	slog.Info("starting sshd", "port", s.cfg.Env.Sshd.Port, "host", s.cfg.Env.Sshd.Host)
	proc, err := s.spawn(s.path(sshdConfigFile))
	if err != nil {
		return nil, err
	}
	s.setProc(proc)
	s.setState(contracts.SshdStateStarting)
	return proc, nil
}

// readOutput drains sshd's log into the worker log until the child exits, flipping the status to
// running on the listening banner and firing the login signal on each authentication — the session
// processes sshd forks share its stderr, so their lines arrive here too. It reports whether that
// banner was ever seen. A SIGHUP re-exec prints the banner again; only the first flips the state,
// and the identity push that caused the re-exec is what republishes the certificate expiry.
func (s *Sshd) readOutput(proc sshdProc) bool {
	reachedRunning := false
	reader := bufio.NewReader(proc.Log())
	for {
		raw, err := reader.ReadString('\n')
		if line := strings.TrimRight(raw, " \t\r\n"); line != "" {
			slog.Info("sshd output", "line", line)
			if !reachedRunning && strings.HasPrefix(line, sshdListeningPrefix) {
				reachedRunning = true
				s.setState(contracts.SshdStateRunning)
			}
			if strings.HasPrefix(line, sshdAcceptedPrefix) {
				s.loginSignal()
			}
		}
		if err != nil {
			break
		}
	}
	return reachedRunning
}

// getProc/setProc guard the s.proc field against the Go memory model — it is written by the
// supervisor goroutine and read by SetHostIdentity from an HTTP handler. The lock is held ONLY
// around the bare field access, never across a spawn, a signal or a read.
func (s *Sshd) getProc() sshdProc {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.proc
}

func (s *Sshd) setProc(p sshdProc) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.proc = p
}

// sleepUntil sleeps for d and reports whether it completed — false when ctx was cancelled first. It
// is the production restart-backoff seam.
func sleepUntil(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

// osSshdProc adapts an *exec.Cmd to sshdProc.
type osSshdProc struct {
	cmd  *exec.Cmd
	log  io.Reader
	done chan struct{}
}

func (p *osSshdProc) Log() io.Reader { return p.log }
func (p *osSshdProc) Running() bool {
	select {
	case <-p.done:
		return false
	default:
		return true
	}
}
func (p *osSshdProc) Hup() error { return p.cmd.Process.Signal(syscall.SIGHUP) }
func (p *osSshdProc) Pid() int   { return p.cmd.Process.Pid }

// sshdArgs builds the daemon's argv: no fork into the background (-D) and the log on stderr (-e)
// rather than syslog, which the pod has none of. Pure, so the flags are unit-tested directly — the
// spawner seam's func(configPath) signature never receives the argv.
func sshdArgs(configPath string) []string {
	return []string{"-D", "-e", "-f", configPath}
}

// osSpawn starts the daemon. Wait closes the parent's pipe end when the child exits, which is what
// ends readOutput even if a forked session child still holds the write end open.
func (s *Sshd) osSpawn(configPath string) (sshdProc, error) {
	cmd := exec.Command(sshdBinary, sshdArgs(configPath)...)
	// sshd -e logs to stderr; stdout carries nothing, so it stays at /dev/null.
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	p := &osSshdProc{cmd: cmd, log: stderr, done: make(chan struct{})}
	go func() {
		_ = cmd.Wait()
		close(p.done)
	}()
	return p, nil
}
