package capability

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"sync"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// Https ends the HTTPS of the environment's ports that ask for it, where the deployment has no HTTPS
// proxy. The environment's Service leads each of them to a number of the worker's own, which the
// input contract names, and the worker passes plain HTTP on to the program.
//
// One certificate does for all of them. The controller makes it and pushes it with its key, which
// stay in memory and are in no file, so a restarted worker waits for them again. Without one, and a
// certificate that has ended counts as none, nothing of a program goes out on these ports.
//
// It is not a setup step and never gates /readyz.
type Https struct {
	cfg       *config.Config
	tlsConfig *tls.Config

	mu sync.Mutex
	// held is the certificate last pushed, nil before the first and after its end.
	held *httpsCertificate
	// open are the HTTPS connections, which the certificate's end cuts.
	open map[*httpsConn]struct{}

	// pushed is the "a certificate landed" poke for the watch on its end — buffered 1 and filled
	// non-blockingly, like sshd's identity.
	pushed chan struct{}

	// seams (overridable in tests)
	listen        func(podPort int) (net.Listener, error)
	sleep         func(ctx context.Context, d time.Duration) bool
	headerTimeout time.Duration

	// statusSignal is the worker-status freshness poke (status-changed), fired when a certificate
	// comes and when it ends. It defaults to a no-op; main.go wires the shared closure via
	// SetStatusSignal.
	statusSignal func()
}

// httpsCertificate is a pushed certificate, ready to serve, with what /status says of it.
type httpsCertificate struct {
	serving *tls.Certificate
	status  contracts.HeldCertificate
}

func (c *httpsCertificate) ended() bool { return !time.Now().Before(c.status.NotAfter) }

// NewHttps builds an Https for the given config wired to the production seams. A config that names no
// such port yields a permanently `disabled` capability whose Run returns at once.
func NewHttps(cfg *config.Config) *Https {
	h := &Https{
		cfg:           cfg,
		open:          map[*httpsConn]struct{}{},
		pushed:        make(chan struct{}, 1),
		listen:        listenOnPod,
		sleep:         sleepUntil,
		headerTimeout: httpsHeaderTimeout,
		statusSignal:  func() {},
	}
	h.tlsConfig = h.newTLSConfig()
	return h
}

// SetStatusSignal wires the shared status-changed freshness closure (called once from main.go after
// NewHttps). In-package tests set the field directly.
func (h *Https) SetStatusSignal(signal func()) {
	h.statusSignal = signal
}

// Enabled reports whether the environment has a port whose HTTPS the worker ends.
func (h *Https) Enabled() bool { return len(h.cfg.Env.HttpsPorts) > 0 }

// Status returns whether the worker waits for a certificate, and what the one it holds is.
func (h *Https) Status() contracts.HttpsStatus {
	if !h.Enabled() {
		return contracts.HttpsStatus{State: contracts.HttpsStateDisabled}
	}
	held := h.certificate()
	if held == nil {
		return contracts.HttpsStatus{State: contracts.HttpsStateAwaitingCertificate}
	}
	return contracts.HttpsStatus{State: contracts.HttpsStateServing, Certificate: &held.status}
}

// certificate returns the certificate to serve, nil when there is none or it has ended.
func (h *Https) certificate() *httpsCertificate {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.held == nil || h.held.ended() {
		return nil
	}
	return h.held
}

// SetCertificate takes the controller's push. New connections get it from here on, and the open ones
// stay. One that cannot be served is refused whole, and the certificate held until then stays.
func (h *Https) SetCertificate(push contracts.HttpsCertificate) error {
	cert, err := parseHttpsCertificate(push)
	if err != nil {
		return err
	}
	h.mu.Lock()
	h.held = cert
	h.mu.Unlock()
	select {
	case h.pushed <- struct{}{}:
	default:
	}
	slog.Info("took an HTTPS certificate", "host", cert.status.Host, "notAfter", cert.status.NotAfter)
	h.statusSignal()
	return nil
}

// parseHttpsCertificate checks that a browser with the root can use the push — the key is the
// certificate's, and each certificate of the chain is signed by the next — and reads off it what
// /status reports.
func parseHttpsCertificate(push contracts.HttpsCertificate) (*httpsCertificate, error) {
	pair, err := tls.X509KeyPair([]byte(push.CertificateChain), []byte(push.PrivateKey))
	if err != nil {
		return nil, fmt.Errorf("the certificate and its key: %w", err)
	}
	chain := make([]*x509.Certificate, len(pair.Certificate))
	for i, der := range pair.Certificate {
		if chain[i], err = x509.ParseCertificate(der); err != nil {
			return nil, fmt.Errorf("certificate %d of the chain: %w", i+1, err)
		}
	}
	if len(chain) < 2 {
		return nil, errors.New("the chain lacks the certificate that signed the environment's own")
	}
	for i, cert := range chain[:len(chain)-1] {
		if err := cert.CheckSignatureFrom(chain[i+1]); err != nil {
			return nil, fmt.Errorf("certificate %d of the chain is not signed by the next: %w", i+1, err)
		}
	}
	own, last := chain[0], chain[len(chain)-1]
	hosts := append([]string{}, own.DNSNames...)
	for _, ip := range own.IPAddresses {
		hosts = append(hosts, ip.String())
	}
	if len(hosts) != 1 {
		return nil, fmt.Errorf("the certificate is for %d hosts, not for one", len(hosts))
	}
	if len(last.AuthorityKeyId) == 0 {
		return nil, errors.New("the chain does not name the root's key")
	}
	cert := &httpsCertificate{serving: &pair, status: contracts.HeldCertificate{
		Host:     hosts[0],
		NotAfter: own.NotAfter,
		Root:     hex.EncodeToString(last.AuthorityKeyId),
	}}
	if cert.ended() {
		return nil, fmt.Errorf("the certificate ended at %s", own.NotAfter)
	}
	return cert, nil
}

// Run serves the environment's HTTPS ports for the pod's life. It returns when ctx is cancelled, and
// immediately when there is no such port.
func (h *Https) Run(ctx context.Context) {
	if !h.Enabled() {
		return
	}
	for _, port := range h.cfg.Env.HttpsPorts {
		go h.servePort(ctx, port)
	}
	h.watchEnd(ctx)
}

// watchEnd drops the held certificate at its end, until ctx is cancelled.
func (h *Https) watchEnd(ctx context.Context) {
	for {
		h.mu.Lock()
		held := h.held
		h.mu.Unlock()
		var end <-chan time.Time
		if held != nil {
			end = time.After(time.Until(held.status.NotAfter))
		}
		select {
		case <-ctx.Done():
			return
		case <-h.pushed:
		case <-end:
			h.dropEnded()
		}
	}
}

// dropEnded lets go of a certificate that has ended and cuts the connections it was serving: a
// WebSocket or a streamed answer would otherwise go on past it. It changes nothing when another
// certificate has come in the meantime.
func (h *Https) dropEnded() {
	h.mu.Lock()
	if h.held == nil || !h.held.ended() {
		h.mu.Unlock()
		return
	}
	slog.Warn("the HTTPS certificate ended; waiting for another",
		"host", h.held.status.Host, "notAfter", h.held.status.NotAfter)
	h.held = nil
	cut := h.open
	h.open = map[*httpsConn]struct{}{}
	h.mu.Unlock()
	for conn := range cut {
		_ = conn.Close()
	}
	h.statusSignal()
}
