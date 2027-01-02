package capability

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
)

const (
	// httpsHeaderTimeout bounds what a caller takes for its first byte, its TLS handshake and a
	// request's headers. Nothing else of these ports times out.
	httpsHeaderTimeout = 30 * time.Second
	// tlsHandshakeRecord is the first byte of a TLS client, which no HTTP method begins with.
	tlsHandshakeRecord = 0x16
	// A number that can't be listened on is tried again on sshd's backoff.
	httpsListenBackoffMin = sshdRestartBackoffMin
	httpsListenBackoffMax = sshdRestartBackoffMax
)

// listenOnPod binds podPort on every address of the pod.
func listenOnPod(podPort int) (net.Listener, error) {
	return net.Listen("tcp", fmt.Sprintf("0.0.0.0:%d", podPort))
}

// -- the way in --

// servePort serves one port until ctx is cancelled. HTTPS and plain HTTP come in on the same number,
// so each connection goes to one of two servers by what its caller sends first. A number that can't
// be listened on costs this port alone, for as long as something else in the pod has it.
func (h *Https) servePort(ctx context.Context, port contracts.WorkerHttpsPort) {
	secure, plain := newHandedConns(), newHandedConns()
	secureServer := &http.Server{Handler: h.passOn(port.Port), ReadHeaderTimeout: h.headerTimeout}
	plainServer := &http.Server{Handler: h.leadToHttps(port.Port), ReadHeaderTimeout: h.headerTimeout}
	defer secureServer.Close()
	defer plainServer.Close()
	go func() { _ = secureServer.Serve(secure) }()
	go func() { _ = plainServer.Serve(plain) }()

	backoff := httpsListenBackoffMin
	for {
		ln, err := h.listen(port.PodPort)
		if err == nil {
			backoff = httpsListenBackoffMin
			err = h.accept(ctx, ln, secure, plain)
		}
		if ctx.Err() != nil {
			return
		}
		slog.Error("a port has no HTTPS: the worker can't listen for it",
			"port", port.Port, "podPort", port.PodPort, "error", err)
		if !h.sleep(ctx, backoff) {
			return
		}
		backoff = min(backoff*2, httpsListenBackoffMax)
	}
}

// accept hands on ln's connections until ln fails or ctx is cancelled.
func (h *Https) accept(ctx context.Context, ln net.Listener, secure, plain *handedConns) error {
	defer ln.Close()
	defer context.AfterFunc(ctx, func() { _ = ln.Close() })()
	for {
		conn, err := ln.Accept()
		if err != nil {
			return err
		}
		go h.handOn(conn, secure, plain)
	}
}

// handOn reads a connection's first byte and hands the connection, that byte included, to the server
// for it.
func (h *Https) handOn(raw net.Conn, secure, plain *handedConns) {
	conn := &httpsConn{Conn: raw, first: make([]byte, 1), closed: h.forget}
	_ = raw.SetReadDeadline(time.Now().Add(h.headerTimeout))
	if _, err := io.ReadFull(raw, conn.first); err != nil {
		_ = raw.Close()
		return
	}
	_ = raw.SetReadDeadline(time.Time{})
	if conn.first[0] != tlsHandshakeRecord {
		plain.hand(conn)
		return
	}
	h.mu.Lock()
	h.open[conn] = struct{}{}
	h.mu.Unlock()
	secure.hand(tls.Server(conn, h.tlsConfig))
}

func (h *Https) forget(conn *httpsConn) {
	h.mu.Lock()
	defer h.mu.Unlock()
	delete(h.open, conn)
}

// newTLSConfig serves whatever certificate is held when a connection opens. It speaks HTTP/1.1 alone,
// as the program does. Session tickets are off: a resumed session keeps the certificate it began
// with, and never asks for the one held now.
func (h *Https) newTLSConfig() *tls.Config {
	return &tls.Config{
		GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
			cert := h.certificate()
			if cert == nil {
				return nil, errors.New("there is no certificate to serve")
			}
			return cert.serving, nil
		},
		NextProtos:             []string{"http/1.1"},
		SessionTicketsDisabled: true,
	}
}

// httpsConn is a connection whose first byte has been read, which it gives back before the rest.
type httpsConn struct {
	net.Conn
	first  []byte
	closed func(*httpsConn)
}

func (c *httpsConn) Read(p []byte) (int, error) {
	if len(c.first) > 0 {
		n := copy(p, c.first)
		c.first = c.first[n:]
		return n, nil
	}
	return c.Conn.Read(p)
}

func (c *httpsConn) Close() error {
	c.closed(c)
	return c.Conn.Close()
}

// handedConns is the net.Listener of a server whose connections are accepted elsewhere and handed to
// it.
type handedConns struct {
	conns chan net.Conn
	done  chan struct{}
}

func newHandedConns() *handedConns {
	return &handedConns{conns: make(chan net.Conn), done: make(chan struct{})}
}

func (l *handedConns) hand(conn net.Conn) {
	select {
	case l.conns <- conn:
	case <-l.done:
		_ = conn.Close()
	}
}

func (l *handedConns) Accept() (net.Conn, error) {
	select {
	case conn := <-l.conns:
		return conn, nil
	case <-l.done:
		return nil, net.ErrClosed
	}
}

// Close ends Accept. http.Server closes its listener exactly once.
func (l *handedConns) Close() error {
	close(l.done)
	return nil
}

func (l *handedConns) Addr() net.Addr { return &net.TCPAddr{} }

// -- what is answered --

// passOn is what answers a port's HTTPS: the program on port, in plain HTTP. The program gets the
// request as the browser sent it, Host and cookies included, with X-Forwarded-Proto and
// X-Forwarded-For set to what the worker itself saw. Its answer comes back as it sent it and when it
// sent it, and a WebSocket is held until either end closes it. Where no program answers it is a 502
// that names the port.
func (h *Https) passOn(port int) http.Handler {
	proxy := &httputil.ReverseProxy{
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.Out.URL.Scheme = "http"
			pr.Out.URL.Host = net.JoinHostPort("localhost", strconv.Itoa(port))
			// ReverseProxy takes off a query it can't parse, and the forwarding headers.
			pr.Out.URL.RawQuery = pr.In.URL.RawQuery
			for _, name := range []string{"Forwarded", "X-Forwarded-Host"} {
				if values, ok := pr.In.Header[name]; ok {
					pr.Out.Header[name] = values
				}
			}
			caller, _, _ := net.SplitHostPort(pr.In.RemoteAddr)
			pr.Out.Header.Set("X-Forwarded-For", caller)
			pr.Out.Header.Set("X-Forwarded-Proto", "https")
		},
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return dialProgram(ctx, port)
			},
			// A connection for each request: one that is kept may be closed by the program just as
			// the next request goes out on it, which would then fail.
			DisableKeepAlives: true,
			// No Accept-Encoding of the transport's own, so an answer is never decompressed on the way.
			DisableCompression: true,
		},
		FlushInterval: -1,
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			if r.Context().Err() == nil {
				slog.Warn("no program answered on a port", "port", port, "error", err)
			}
			problem.Write(w, problem.New(http.StatusBadGateway, contracts.ProblemTypeProgramUnreachable,
				fmt.Sprintf("No program answers on port %d in this environment", port)))
		},
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// A connection opened before the certificate's end can carry a request after it.
		if h.certificate() == nil {
			refuseWithoutCertificate(w, port)
			return
		}
		// net/http otherwise stops reading the request once the answer begins, and can add a
		// Content-Type of its own where the program sent none.
		_ = http.NewResponseController(w).EnableFullDuplex()
		w.Header()["Content-Type"] = nil
		proxy.ServeHTTP(w, r)
	})
}

// dialProgram connects to the program on port, which may listen on either loopback address alone.
func dialProgram(ctx context.Context, port int) (net.Conn, error) {
	var d net.Dialer
	var refused []error
	for _, loopback := range []string{"127.0.0.1", "::1"} {
		conn, err := d.DialContext(ctx, "tcp", net.JoinHostPort(loopback, strconv.Itoa(port)))
		if err == nil {
			return conn, nil
		}
		refused = append(refused, err)
	}
	return nil, errors.Join(refused...)
}

// leadToHttps is what answers a port's plain HTTP: the same host, path and query over HTTPS, always
// with the port's own number, which a caller on port 80 leaves out. The browser isn't to remember
// it, here or by a Strict-Transport-Security header, since the port is plain HTTP again once it no
// longer asks for HTTPS. Without a certificate there is no HTTPS to lead to, and the program must not
// answer in plain either.
func (h *Https) leadToHttps(port int) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		cert := h.certificate()
		if cert == nil {
			refuseWithoutCertificate(w, port)
			return
		}
		host := (&url.URL{Host: r.Host}).Hostname()
		if host == "" { // HTTP/1.0 has callers without a Host header
			host = cert.status.Host
		}
		w.Header().Set("Location", "https://"+net.JoinHostPort(host, strconv.Itoa(port))+r.URL.RequestURI())
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusTemporaryRedirect)
	})
}

// refuseWithoutCertificate writes the notice of a port that the worker has no certificate for.
func refuseWithoutCertificate(w http.ResponseWriter, port int) {
	problem.Write(w, problem.New(http.StatusServiceUnavailable, contracts.ProblemTypeCertificateMissing,
		fmt.Sprintf("There is no HTTPS certificate for port %d. The environment's card in KubeCoder says why.", port)))
}
