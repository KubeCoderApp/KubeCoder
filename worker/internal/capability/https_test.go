package capability

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"io"
	"math/big"
	mathrand "math/rand/v2"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

// The host the tests' environment is reached at. Every client here dials the worker's listener
// whatever the URL says, so the program sees the Host a browser would send.
const httpsTestHost = "acme-widgets-a3efb1.envs.example.com"

// httpsTestDeadline bounds every wait for something that is meant to come.
const httpsTestDeadline = 10 * time.Second

// -- a CA like the controller's, made as the test runs --

// signer is a certificate with its key.
type signer struct {
	cert *x509.Certificate
	key  *ecdsa.PrivateKey
}

// testCA is a root, and the certificate below it that signs the environments'.
type testCA struct{ root, signing signer }

func certificateOf(t *testing.T, template *x509.Certificate, by *signer) signer {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	serial, err := rand.Int(rand.Reader, big.NewInt(1<<62))
	if err != nil {
		t.Fatal(err)
	}
	template.SerialNumber = serial
	parent, signingKey := template, key
	if by != nil {
		parent, signingKey = by.cert, by.key
	}
	der, err := x509.CreateCertificate(rand.Reader, template, parent, &key.PublicKey, signingKey)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return signer{cert, key}
}

func newTestCA(t *testing.T) testCA {
	t.Helper()
	template := func(name string) *x509.Certificate {
		return &x509.Certificate{
			Subject:               pkix.Name{CommonName: name},
			NotBefore:             time.Now().Add(-time.Hour),
			NotAfter:              time.Now().Add(24 * time.Hour),
			IsCA:                  true,
			BasicConstraintsValid: true,
			KeyUsage:              x509.KeyUsageCertSign,
		}
	}
	root := certificateOf(t, template("root"), nil)
	return testCA{root: root, signing: certificateOf(t, template("signing"), &root)}
}

// own makes an environment's certificate for hosts that ends at notAfter.
func (ca testCA) own(t *testing.T, notAfter time.Time, hosts ...string) signer {
	t.Helper()
	template := &x509.Certificate{
		NotBefore:   time.Now().Add(-time.Hour),
		NotAfter:    notAfter,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	for _, host := range hosts {
		if ip := net.ParseIP(host); ip != nil {
			template.IPAddresses = append(template.IPAddresses, ip)
		} else {
			template.DNSNames = append(template.DNSNames, host)
		}
	}
	return certificateOf(t, template, &ca.signing)
}

// pushOf is the controller's push of own, with the given certificates after it in the chain.
func pushOf(t *testing.T, own signer, chain ...*x509.Certificate) contracts.HttpsCertificate {
	t.Helper()
	key, err := x509.MarshalPKCS8PrivateKey(own.key)
	if err != nil {
		t.Fatal(err)
	}
	var certs bytes.Buffer
	for _, cert := range append([]*x509.Certificate{own.cert}, chain...) {
		_ = pem.Encode(&certs, &pem.Block{Type: "CERTIFICATE", Bytes: cert.Raw})
	}
	return contracts.HttpsCertificate{
		PrivateKey:       string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: key})),
		CertificateChain: certs.String(),
	}
}

// push is a whole certificate for host, as the controller sends it.
func (ca testCA) push(t *testing.T, notAfter time.Time, host string) contracts.HttpsCertificate {
	t.Helper()
	return pushOf(t, ca.own(t, notAfter, host), ca.signing.cert)
}

// -- harness --

// httpsPort is one port of a running Https, as its callers see it.
type httpsPort struct {
	t       *testing.T
	https   *Https
	ca      testCA
	port    int
	addr    string // where the worker listens for it
	changes chan struct{}
}

type httpsOptions struct {
	port          int // the program's number, which the tests without a program choose
	headerTimeout time.Duration
	uncertified   bool
}

// runHttps runs an Https with one port and, unless opts says otherwise, a certificate for
// httpsTestHost that is good for a day.
func runHttps(t *testing.T, opts httpsOptions) *httpsPort {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	h := NewHttps(&config.Config{Env: contracts.WorkerEnvConfig{
		HttpsPorts: []contracts.WorkerHttpsPort{{Port: opts.port, PodPort: contracts.HttpsPortFirst}},
	}})
	h.listen = func(int) (net.Listener, error) { return ln, nil }
	if opts.headerTimeout != 0 {
		h.headerTimeout = opts.headerTimeout
	}
	p := &httpsPort{t: t, https: h, ca: newTestCA(t), port: opts.port, addr: ln.Addr().String(), changes: make(chan struct{}, 16)}
	h.statusSignal = func() { p.changes <- struct{}{} }
	startHttps(t, h)
	if !opts.uncertified {
		p.certify(p.ca.push(t, time.Now().Add(24*time.Hour), httpsTestHost))
	}
	return p
}

// startHttps runs h for the test's length.
func startHttps(t *testing.T, h *Https) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		h.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		<-done
	})
}

// certify pushes a certificate and waits for the poke that it causes.
func (p *httpsPort) certify(push contracts.HttpsCertificate) {
	p.t.Helper()
	if err := p.https.SetCertificate(push); err != nil {
		p.t.Fatalf("push: %v", err)
	}
	p.awaitChange()
}

func (p *httpsPort) awaitChange() {
	p.t.Helper()
	select {
	case <-p.changes:
	case <-time.After(httpsTestDeadline):
		p.t.Fatal("no status-changed poke")
	}
}

// client is a browser that has the root installed, and nothing but it. It follows no redirect.
func (p *httpsPort) client() *http.Client {
	roots := x509.NewCertPool()
	roots.AddCert(p.ca.root.cert)
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "tcp", p.addr)
		},
		TLSClientConfig:    &tls.Config{RootCAs: roots},
		DisableCompression: true,
	}
	p.t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{
		Transport:     transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

// url is an address of the port as the environment's card has it.
func (p *httpsPort) url(scheme, target string) string {
	return fmt.Sprintf("%s://%s:%d%s", scheme, httpsTestHost, p.port, target)
}

// get fetches target over scheme and returns the answer with its body.
func (p *httpsPort) get(scheme, target string) (*http.Response, string) {
	p.t.Helper()
	res, err := p.client().Get(p.url(scheme, target))
	if err != nil {
		p.t.Fatal(err)
	}
	defer res.Body.Close()
	body, err := io.ReadAll(res.Body)
	if err != nil {
		p.t.Fatal(err)
	}
	return res, string(body)
}

// program serves handler as the environment's program, in plain HTTP on addr, and returns its port.
func program(t *testing.T, addr string, handler http.HandlerFunc) int {
	t.Helper()
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewUnstartedServer(handler)
	_ = srv.Listener.Close()
	srv.Listener = ln
	srv.Start()
	t.Cleanup(srv.Close)
	return ln.Addr().(*net.TCPAddr).Port
}

// unusedPort is a number that nothing listens on.
func unusedPort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	return ln.Addr().(*net.TCPAddr).Port
}

// assertNotRemembered checks that the worker's own answer leaves nothing that outlasts the setting.
func assertNotRemembered(t *testing.T, res *http.Response) {
	t.Helper()
	if got := res.Header.Values("Strict-Transport-Security"); len(got) != 0 {
		t.Errorf("Strict-Transport-Security = %q on an answer of the worker's own", got)
	}
}

// -- what the program gets --

func TestHttpsPassesTheRequestOnAsTheBrowserSentIt(t *testing.T) {
	seen := make(chan *http.Request, 1)
	port := program(t, "127.0.0.1:0", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		r.Body = io.NopCloser(bytes.NewReader(body))
		seen <- r
		w.Header().Add("Set-Cookie", "a=1")
		w.Header().Add("Set-Cookie", "b=2")
		w.Header().Set("Strict-Transport-Security", "max-age=1")
		w.Header()["Content-Type"] = nil
		w.WriteHeader(http.StatusTeapot)
		_, _ = io.WriteString(w, "<html>the program's page")
	})
	p := runHttps(t, httpsOptions{port: port})

	target := "/a%2Fb//c?empty=&odd;query&%zz"
	req, err := http.NewRequest(http.MethodPost, p.url("https", "/"), strings.NewReader("the body"))
	if err != nil {
		t.Fatal(err)
	}
	req.URL.Opaque = "//" + req.URL.Host + target
	req.Header = http.Header{
		"Cookie":            {"session=abc; theme=dark"},
		"Origin":            {"https://" + req.Host},
		"Forwarded":         {"for=192.0.2.1"},
		"X-Forwarded-Host":  {"elsewhere.example.com"},
		"X-Forwarded-For":   {"192.0.2.1", "192.0.2.2"},
		"X-Forwarded-Proto": {"http"},
	}
	res, err := p.client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(res.Body)
	res.Body.Close()

	got := <-seen
	gotBody, _ := io.ReadAll(got.Body)
	if got.Method != http.MethodPost || got.RequestURI != target || string(gotBody) != "the body" {
		t.Errorf("the program got %s %s with %q, want POST %s with \"the body\"", got.Method, got.RequestURI, gotBody, target)
	}
	if want := fmt.Sprintf("%s:%d", httpsTestHost, port); got.Host != want {
		t.Errorf("Host = %q, want %q", got.Host, want)
	}
	for name, want := range map[string][]string{
		"Cookie":           {"session=abc; theme=dark"},
		"Origin":           {"https://" + req.Host},
		"Forwarded":        {"for=192.0.2.1"},
		"X-Forwarded-Host": {"elsewhere.example.com"},
		// The worker's own, in the place of what the caller sent under these two names.
		"X-Forwarded-For":   {"127.0.0.1"},
		"X-Forwarded-Proto": {"https"},
	} {
		if !reflect.DeepEqual(got.Header[name], want) {
			t.Errorf("%s = %q, want %q", name, got.Header[name], want)
		}
	}

	if res.StatusCode != http.StatusTeapot || string(body) != "<html>the program's page" {
		t.Errorf("answer = %d %q, want the program's", res.StatusCode, body)
	}
	if got := res.Header.Values("Set-Cookie"); !reflect.DeepEqual(got, []string{"a=1", "b=2"}) {
		t.Errorf("Set-Cookie = %q, want both of the program's", got)
	}
	if got := res.Header.Get("Strict-Transport-Security"); got != "max-age=1" {
		t.Errorf("Strict-Transport-Security = %q, want the program's own", got)
	}
	if got, ok := res.Header["Content-Type"]; ok {
		t.Errorf("Content-Type = %q, and the program sent none", got)
	}
}

// A request without the two headers gets no X-Forwarded-Host from the worker either.
func TestHttpsAddsTwoForwardingHeadersAlone(t *testing.T) {
	headers := make(chan http.Header, 1)
	port := program(t, "127.0.0.1:0", func(_ http.ResponseWriter, r *http.Request) { headers <- r.Header })
	p := runHttps(t, httpsOptions{port: port})

	p.get("https", "/")
	got := <-headers
	for _, name := range []string{"Forwarded", "X-Forwarded-Host"} {
		if values, ok := got[name]; ok {
			t.Errorf("the program got %s: %q, which nobody sent", name, values)
		}
	}
}

func TestHttpsFindsTheProgramWhereverItListens(t *testing.T) {
	for name, addr := range map[string]string{
		"IPv4 loopback": "127.0.0.1:0",
		"IPv6 loopback": "[::1]:0",
		"all addresses": ":0",
	} {
		t.Run(name, func(t *testing.T) {
			port := program(t, addr, func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "here") })
			p := runHttps(t, httpsOptions{port: port})
			if res, body := p.get("https", "/"); res.StatusCode != http.StatusOK || body != "here" {
				t.Errorf("answer = %d %q, want the program's", res.StatusCode, body)
			}
		})
	}
}

func TestHttpsAnswers502NamingThePortWhereNoProgramListens(t *testing.T) {
	p := runHttps(t, httpsOptions{port: unusedPort(t)})
	res, body := p.get("https", "/")
	res.Body = io.NopCloser(strings.NewReader(body))
	assertGateProblem(t, res, http.StatusBadGateway, contracts.ProblemTypeProgramUnreachable)
	if !strings.Contains(body, strconv.Itoa(p.port)) {
		t.Errorf("the answer doesn't name port %d: %s", p.port, body)
	}
	assertNotRemembered(t, res)
}

// A program may close a connection as soon as it has answered on it, so no request goes out on one
// that carried another. This one closes it at the next byte, which a POST can't be tried again after.
func TestHttpsGivesEachRequestAConnectionOfItsOwn(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				reader := bufio.NewReader(conn)
				req, err := http.ReadRequest(reader)
				if err != nil {
					return
				}
				_, _ = io.Copy(io.Discard, req.Body)
				_, _ = io.WriteString(conn, "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
				_, _ = reader.ReadByte()
			}()
		}
	}()
	p := runHttps(t, httpsOptions{port: ln.Addr().(*net.TCPAddr).Port})
	client := p.client()
	for i := range 3 {
		res, err := client.Post(p.url("https", "/"), "text/plain", io.MultiReader(strings.NewReader("body")))
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(res.Body)
		res.Body.Close()
		if res.StatusCode != http.StatusOK || string(body) != "ok" {
			t.Errorf("answer %d = %d %q, want the program's", i+1, res.StatusCode, body)
		}
	}
}

// -- as it comes --

// An answer arrives as the program writes it, one with a length that is known from the start too.
func TestHttpsPassesAnAnswerOnAsItIsWritten(t *testing.T) {
	for name, length := range map[string]string{"chunked": "", "with a length": "6"} {
		t.Run(name, func(t *testing.T) {
			read := make(chan struct{})
			port := program(t, "127.0.0.1:0", func(w http.ResponseWriter, _ *http.Request) {
				if length != "" {
					w.Header().Set("Content-Length", length)
				}
				_, _ = io.WriteString(w, "one")
				_ = http.NewResponseController(w).Flush()
				<-read
				_, _ = io.WriteString(w, "two")
			})
			p := runHttps(t, httpsOptions{port: port})
			ctx, cancel := context.WithTimeout(context.Background(), httpsTestDeadline)
			defer cancel()
			req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.url("https", "/"), nil)
			if err != nil {
				t.Fatal(err)
			}
			res, err := p.client().Do(req)
			if err != nil {
				close(read)
				t.Fatal(err)
			}
			defer res.Body.Close()
			first := make([]byte, 3)
			_, err = io.ReadFull(res.Body, first)
			close(read)
			if err != nil || string(first) != "one" {
				t.Fatalf("the first part = %q, %v, before the program wrote the second", first, err)
			}
			if rest, err := io.ReadAll(res.Body); err != nil || string(rest) != "two" {
				t.Errorf("the second part = %q, %v", rest, err)
			}
		})
	}
}

// The program answers while the upload is still coming, and each part of both goes through at once.
func TestHttpsPassesAnUploadOnWhileItIsAnswered(t *testing.T) {
	port := program(t, "127.0.0.1:0", func(w http.ResponseWriter, r *http.Request) {
		answer := http.NewResponseController(w)
		_ = answer.EnableFullDuplex()
		part := make([]byte, 16)
		for {
			n, err := r.Body.Read(part)
			_, _ = w.Write(bytes.ToUpper(part[:n]))
			_ = answer.Flush()
			if err != nil {
				return
			}
		}
	})
	p := runHttps(t, httpsOptions{port: port})
	ctx, cancel := context.WithTimeout(context.Background(), httpsTestDeadline)
	defer cancel()
	upload, sender := io.Pipe()
	context.AfterFunc(ctx, func() { _ = upload.CloseWithError(ctx.Err()) })
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.url("https", "/"), upload)
	if err != nil {
		t.Fatal(err)
	}
	sent := make(chan error, 1)
	go func() { _, err := io.WriteString(sender, "one"); sent <- err }()
	res, err := p.client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	for _, part := range []string{"one", "two", "six"} {
		if part != "one" {
			go func() { _, err := io.WriteString(sender, part); sent <- err }()
		}
		if err := <-sent; err != nil {
			t.Fatalf("send %q: %v", part, err)
		}
		got := make([]byte, len(part))
		if _, err := io.ReadFull(res.Body, got); err != nil || string(got) != strings.ToUpper(part) {
			t.Fatalf("after %q the answer's next part = %q, %v", part, got, err)
		}
	}
	_ = sender.Close()
}

func TestHttpsPassesALargeUpload(t *testing.T) {
	const size = 32 << 20
	port := program(t, "127.0.0.1:0", func(w http.ResponseWriter, r *http.Request) {
		sum := sha256.New()
		n, _ := io.Copy(sum, r.Body)
		_, _ = fmt.Fprintf(w, "%d %x", n, sum.Sum(nil))
	})
	p := runHttps(t, httpsOptions{port: port})
	sent := sha256.New()
	upload := io.TeeReader(io.LimitReader(mathrand.NewChaCha8([32]byte{}), size), sent)
	res, err := p.client().Post(p.url("https", "/"), "application/octet-stream", upload)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	got, _ := io.ReadAll(res.Body)
	if want := fmt.Sprintf("%d %x", size, sent.Sum(nil)); string(got) != want {
		t.Errorf("the program got %s, want %s", got, want)
	}
}

// echoProgram is a program with a WebSocket that sends back what it gets.
func echoProgram(t *testing.T) int {
	t.Helper()
	return program(t, "127.0.0.1:0", func(w http.ResponseWriter, r *http.Request) {
		ws, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer ws.CloseNow()
		for {
			kind, msg, err := ws.Read(r.Context())
			if err != nil || ws.Write(r.Context(), kind, msg) != nil {
				return
			}
		}
	})
}

// openWebSocket opens the port's WebSocket as a page of its own would.
func (p *httpsPort) openWebSocket() *websocket.Conn {
	p.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), httpsTestDeadline)
	defer cancel()
	ws, _, err := websocket.Dial(ctx, p.url("wss", "/ws"), &websocket.DialOptions{
		HTTPClient: p.client(),
		HTTPHeader: http.Header{"Origin": {p.url("https", "")}},
	})
	if err != nil {
		p.t.Fatalf("open the WebSocket: %v", err)
	}
	p.t.Cleanup(func() { _ = ws.CloseNow() })
	return ws
}

func assertWebSocketEchoes(t *testing.T, ws *websocket.Conn, msg string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), httpsTestDeadline)
	defer cancel()
	if err := ws.Write(ctx, websocket.MessageText, []byte(msg)); err != nil {
		t.Fatalf("send %q: %v", msg, err)
	}
	if _, got, err := ws.Read(ctx); err != nil || string(got) != msg {
		t.Fatalf("the echo of %q = %q, %v", msg, got, err)
	}
}

// A WebSocket goes through, and stays open over gaps that are longer than what a caller gets for a
// request's headers.
func TestHttpsHoldsAWebSocket(t *testing.T) {
	p := runHttps(t, httpsOptions{port: echoProgram(t), headerTimeout: 200 * time.Millisecond})
	ws := p.openWebSocket()
	for _, msg := range []string{"first", "after a gap"} {
		assertWebSocketEchoes(t, ws, msg)
		time.Sleep(500 * time.Millisecond)
	}
	assertWebSocketEchoes(t, ws, "last")
}

// -- plain HTTP on the same number --

func TestHttpsLeadsAPlainRequestToHttps(t *testing.T) {
	asked := make(chan string, 1)
	programPort := program(t, "127.0.0.1:0", func(_ http.ResponseWriter, r *http.Request) { asked <- r.RequestURI })
	for _, tc := range []struct {
		name, host, location string
		port                 int
	}{
		{"the number in the address", "env.example.com:5000", "https://env.example.com:5000/a%2Fb?c=d&e", 5000},
		{"an address", "192.0.2.37:5000", "https://192.0.2.37:5000/a%2Fb?c=d&e", 5000},
		{"port 80, whose number a caller leaves out", "env.example.com", "https://env.example.com:80/a%2Fb?c=d&e", 80},
		{"the program is there", "env.example.com:5000", fmt.Sprintf("https://env.example.com:%d/a%%2Fb?c=d&e", programPort), programPort},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := runHttps(t, httpsOptions{port: tc.port})
			for _, method := range []string{http.MethodGet, http.MethodPost} {
				req, err := http.NewRequest(method, "http://"+tc.host+"/a%2Fb?c=d&e", nil)
				if err != nil {
					t.Fatal(err)
				}
				res, err := p.client().Do(req)
				if err != nil {
					t.Fatal(err)
				}
				res.Body.Close()
				// 307 keeps the method, and a browser stores it only if it is told to.
				if res.StatusCode != http.StatusTemporaryRedirect || res.Header.Get("Location") != tc.location {
					t.Errorf("%s = %d to %q, want 307 to %q", method, res.StatusCode, res.Header.Get("Location"), tc.location)
				}
				if got := res.Header.Get("Cache-Control"); got != "no-store" {
					t.Errorf("Cache-Control = %q, want no-store", got)
				}
				assertNotRemembered(t, res)
			}
		})
	}
	select {
	case target := <-asked:
		t.Errorf("the program got %s in plain", target)
	default:
	}
}

// -- the certificate --

// Without a certificate nothing of the program goes out: a plain request gets the notice, and there
// is no HTTPS to talk to.
func TestHttpsWithoutACertificateGivesOutNothingOfTheProgram(t *testing.T) {
	asked := make(chan string, 4)
	port := program(t, "127.0.0.1:0", func(_ http.ResponseWriter, r *http.Request) { asked <- r.RequestURI })
	p := runHttps(t, httpsOptions{port: port, uncertified: true})
	if got := p.https.Status(); got.State != contracts.HttpsStateAwaitingCertificate || got.Certificate != nil {
		t.Errorf("status = %+v, want awaiting-certificate", got)
	}
	assertNothingGoesOut(t, p)
	if len(asked) != 0 {
		t.Errorf("the program got %s", <-asked)
	}

	p.certify(p.ca.push(t, time.Now().Add(time.Hour), httpsTestHost))
	if res, _ := p.get("https", "/"); res.StatusCode != http.StatusOK {
		t.Errorf("answer with a certificate = %d, want the program's 200", res.StatusCode)
	}
}

func assertNothingGoesOut(t *testing.T, p *httpsPort) {
	t.Helper()
	res, body := p.get("http", "/")
	res.Body = io.NopCloser(strings.NewReader(body))
	assertGateProblem(t, res, http.StatusServiceUnavailable, contracts.ProblemTypeCertificateMissing)
	if !strings.Contains(body, "no HTTPS certificate") || !strings.Contains(body, "card") {
		t.Errorf("the notice = %s, want that there is no certificate, and the card", body)
	}
	assertNotRemembered(t, res)
	if res, err := p.client().Get(p.url("https", "/")); err == nil {
		res.Body.Close()
		t.Errorf("HTTPS answered %d without a certificate", res.StatusCode)
	}
}

// A certificate that has ended counts as none, for what is open as well, and the worker waits for
// another, which brings HTTPS back.
func TestHttpsCertificateThatEndsCountsAsNone(t *testing.T) {
	p := runHttps(t, httpsOptions{port: echoProgram(t)})
	ws := p.openWebSocket()
	p.certify(p.ca.push(t, time.Now().Add(2*time.Second), httpsTestHost))
	assertWebSocketEchoes(t, ws, "before the end")

	p.awaitChange()
	if got := p.https.Status(); got.State != contracts.HttpsStateAwaitingCertificate || got.Certificate != nil {
		t.Errorf("status after the end = %+v, want awaiting-certificate", got)
	}
	ctx, cancel := context.WithTimeout(context.Background(), httpsTestDeadline)
	defer cancel()
	if _, msg, err := ws.Read(ctx); err == nil || ctx.Err() != nil {
		t.Errorf("the WebSocket gave %q, %v after the certificate's end, want it cut", msg, err)
	}
	assertNothingGoesOut(t, p)

	p.certify(p.ca.push(t, time.Now().Add(time.Hour), httpsTestHost))
	assertWebSocketEchoes(t, p.openWebSocket(), "with another one")
}

// A request on a connection from before the certificate's end gets the notice, also when the
// connection was not cut yet.
func TestHttpsRefusesARequestAfterTheEndOnAnOpenConnection(t *testing.T) {
	port := program(t, "127.0.0.1:0", func(http.ResponseWriter, *http.Request) {})
	p := runHttps(t, httpsOptions{port: port})
	client := p.client()
	for _, want := range []int{http.StatusOK, http.StatusServiceUnavailable} {
		res, err := client.Get(p.url("https", "/"))
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.Copy(io.Discard, res.Body)
		res.Body.Close()
		if res.StatusCode != want {
			t.Errorf("answer = %d, want %d", res.StatusCode, want)
		}
		p.https.mu.Lock()
		p.https.held = nil
		p.https.mu.Unlock()
	}
}

// Another certificate is taken while the worker runs: new connections get it, a caller that was there
// before among them, and the open ones stay.
func TestHttpsTakesAnotherCertificateWhileConnectionsStay(t *testing.T) {
	p := runHttps(t, httpsOptions{port: echoProgram(t)})
	ws := p.openWebSocket()
	assertWebSocketEchoes(t, ws, "under the first")

	served := func(transport *http.Transport, host string) *x509.Certificate {
		t.Helper()
		config := transport.TLSClientConfig.Clone()
		config.ServerName = host
		conn, err := tls.Dial("tcp", p.addr, config)
		if err != nil {
			t.Fatalf("connect as %s: %v", host, err)
		}
		defer conn.Close()
		// A session ticket comes with the first read.
		_ = conn.SetReadDeadline(time.Now().Add(50 * time.Millisecond))
		_, _ = conn.Read(make([]byte, 1))
		return conn.ConnectionState().PeerCertificates[0]
	}
	browser := p.client().Transport.(*http.Transport)
	browser.TLSClientConfig.ClientSessionCache = tls.NewLRUClientSessionCache(8)
	first := served(browser, httpsTestHost)

	second := p.ca.push(t, time.Now().Add(48*time.Hour), httpsTestHost)
	p.certify(second)
	if got := served(browser, httpsTestHost); got.SerialNumber.Cmp(first.SerialNumber) == 0 {
		t.Error("a new connection still gets the first certificate")
	}
	assertWebSocketEchoes(t, ws, "after the second came")

	// An address in the place of the name.
	p.certify(p.ca.push(t, time.Now().Add(time.Hour), "192.0.2.37"))
	if got := served(browser, "192.0.2.37"); len(got.IPAddresses) != 1 {
		t.Errorf("the certificate for an address has %v", got.IPAddresses)
	}
	assertWebSocketEchoes(t, ws, "after the third came")
}

// /status says of a held certificate for what host it is, until when and from which root.
func TestHttpsStatusSaysWhichCertificateIsHeld(t *testing.T) {
	p := runHttps(t, httpsOptions{port: 5000, uncertified: true})
	notAfter := time.Now().Add(time.Hour).UTC().Truncate(time.Second)
	for _, host := range []string{httpsTestHost, "10.1.2.3"} {
		p.certify(p.ca.push(t, notAfter, host))
		got := p.https.Status()
		want := contracts.HeldCertificate{
			Host:     host,
			NotAfter: notAfter,
			Root:     hex.EncodeToString(p.ca.root.cert.SubjectKeyId),
		}
		if got.State != contracts.HttpsStateServing || got.Certificate == nil || *got.Certificate != want {
			t.Errorf("status = %s %+v, want serving %+v", got.State, got.Certificate, want)
		}
	}
}

// A push that a browser with the root could not use is refused whole: the certificate held until then
// goes on serving, and nobody is poked.
func TestHttpsRefusesAPushItCannotServe(t *testing.T) {
	p := runHttps(t, httpsOptions{port: 5000})
	before := *p.https.Status().Certificate
	later := time.Now().Add(time.Hour)
	own := p.ca.own(t, later, httpsTestHost)
	whole := pushOf(t, own, p.ca.signing.cert)
	strangers := newTestCA(t)

	for name, push := range map[string]contracts.HttpsCertificate{
		"nothing":               {},
		"no key":                {CertificateChain: whole.CertificateChain},
		"no PEM":                {PrivateKey: whole.PrivateKey, CertificateChain: "not PEM"},
		"another key":           {PrivateKey: pushOf(t, strangers.signing).PrivateKey, CertificateChain: whole.CertificateChain},
		"its own alone":         pushOf(t, own),
		"another's above it":    pushOf(t, own, strangers.signing.cert),
		"no host":               pushOf(t, p.ca.own(t, later), p.ca.signing.cert),
		"two hosts":             pushOf(t, p.ca.own(t, later, httpsTestHost, "10.1.2.3"), p.ca.signing.cert),
		"one that has ended":    p.ca.push(t, time.Now().Add(-time.Minute), httpsTestHost),
		"a root in the top one": pushOf(t, certificateOf(t, &x509.Certificate{DNSNames: []string{httpsTestHost}, NotAfter: later}, &p.ca.root), p.ca.root.cert),
	} {
		t.Run(name, func(t *testing.T) {
			if err := p.https.SetCertificate(push); err == nil {
				t.Fatal("the push was taken")
			}
			if got := p.https.Status(); got.Certificate == nil || *got.Certificate != before {
				t.Errorf("status = %+v, want the certificate from before", got)
			}
		})
	}
	if len(p.changes) != 0 {
		t.Errorf("%d pokes for refused pushes", len(p.changes))
	}
}

// -- the listeners --

// A number that is taken costs its port alone. The log names the port, and it has its HTTPS once the
// number is free.
func TestHttpsPortThatCannotBeListenedOnCostsThatPortAlone(t *testing.T) {
	logs := captureEditorLogs(t)
	holder, err := listenOnPod(0)
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Close()
	if addr := holder.Addr().(*net.TCPAddr); !addr.IP.IsUnspecified() {
		t.Errorf("the worker listens on %s, want every address of the pod", addr)
	}
	taken := holder.Addr().(*net.TCPAddr).Port
	other, err := listenOnPod(0)
	if err != nil {
		t.Fatal(err)
	}
	free := other.Addr().(*net.TCPAddr).Port
	programPort := program(t, "127.0.0.1:0", func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "here") })

	h := NewHttps(&config.Config{Env: contracts.WorkerEnvConfig{HttpsPorts: []contracts.WorkerHttpsPort{
		{Port: 7001, PodPort: taken},
		{Port: programPort, PodPort: free},
	}}})
	h.listen = func(podPort int) (net.Listener, error) {
		if podPort == free {
			return other, nil
		}
		return listenOnPod(podPort)
	}
	failed, again := make(chan struct{}), make(chan struct{})
	h.sleep = func(ctx context.Context, _ time.Duration) bool {
		failed <- struct{}{}
		select {
		case <-again:
			return true
		case <-ctx.Done():
			return false
		}
	}
	startHttps(t, h)
	ca := newTestCA(t)
	if err := h.SetCertificate(ca.push(t, time.Now().Add(time.Hour), httpsTestHost)); err != nil {
		t.Fatal(err)
	}

	<-failed
	if out := logs.String(); !strings.Contains(out, "port=7001") {
		t.Errorf("the log doesn't name port 7001:\n%s", out)
	}
	answers := func(port, podPort, want int) {
		t.Helper()
		p := &httpsPort{t: t, https: h, ca: ca, port: port, addr: net.JoinHostPort("127.0.0.1", strconv.Itoa(podPort))}
		deadline := time.Now().Add(httpsTestDeadline)
		for {
			res, err := p.client().Get(p.url("https", "/"))
			if err == nil {
				res.Body.Close()
				if res.StatusCode != want {
					t.Errorf("port %d answered %d, want %d", port, res.StatusCode, want)
				}
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("port %d never answered: %v", port, err)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	answers(programPort, free, http.StatusOK)

	_ = holder.Close()
	again <- struct{}{}
	answers(7001, taken, http.StatusBadGateway)
}

func TestHttpsWithoutSuchAPortIsDisabled(t *testing.T) {
	h := NewHttps(&config.Config{})
	if h.Enabled() || h.Status().State != contracts.HttpsStateDisabled {
		t.Errorf("enabled = %v, status = %+v, want disabled", h.Enabled(), h.Status())
	}
	h.Run(context.Background()) // returns at once
}
