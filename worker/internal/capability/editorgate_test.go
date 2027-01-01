package capability

import (
	"bufio"
	"bytes"
	"crypto/sha1"
	"encoding/base64"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
)

const gateTestToken = "4f1c9a2e7b3d5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4"

// -- harness --

// standInBehindAGate starts a serving stand-in on a socket and the gate in front of it on a loopback
// port, and returns the gate's address and the stand-in.
func standInBehindAGate(t *testing.T, headerTimeout time.Duration) (string, *standInEditor) {
	t.Helper()
	socket := filepath.Join(t.TempDir(), "editor.sock")
	p := startStandIn(standInServes, socket, nil, nil)
	t.Cleanup(func() {
		p.exit()
		<-p.settled
	})
	go func() { _, _ = io.Copy(io.Discard, p.Output()) }()
	<-p.settled
	return gateOn(t, socket, headerTimeout), p
}

// gateOn serves the gate for socket on a loopback port and returns its address.
func gateOn(t *testing.T, socket string, headerTimeout time.Duration) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := newEditorGateServer(gateTestToken, socket, headerTimeout)
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() { _ = srv.Close() })
	return ln.Addr().String()
}

// captureEditorLogs records every log line for the test's length.
func captureEditorLogs(t *testing.T) *syncBuffer {
	t.Helper()
	logs := &syncBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return logs
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// webSocket opens a WebSocket through the gate at addr the way a browser behind Pilot's proxy does,
// with the given extra headers, and returns the connection, its reader and the answer to the upgrade.
func webSocket(t *testing.T, addr, target string, header http.Header) (net.Conn, *bufio.Reader, *http.Response, string) {
	t.Helper()
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	key := base64.StdEncoding.EncodeToString([]byte("a-sixteen-byte-k"))
	req, err := http.NewRequest(http.MethodGet, "http://"+addr+target, nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Host = "pilot.example:8443"
	req.Header = header.Clone()
	req.Header.Set("Connection", "Upgrade")
	req.Header.Set("Upgrade", "websocket")
	req.Header.Set("Sec-WebSocket-Key", key)
	req.Header.Set("Sec-WebSocket-Version", "13")
	if err := req.Write(conn); err != nil {
		t.Fatal(err)
	}
	reader := bufio.NewReader(conn)
	res, err := http.ReadResponse(reader, req)
	if err != nil {
		t.Fatal(err)
	}
	return conn, reader, res, key
}

// echoes writes msg on the WebSocket and reads it back.
func echoes(t *testing.T, conn net.Conn, reader *bufio.Reader, msg string) {
	t.Helper()
	if _, err := io.WriteString(conn, msg); err != nil {
		t.Fatalf("write %q: %v", msg, err)
	}
	_ = conn.SetReadDeadline(time.Now().Add(2 * time.Second))
	got := make([]byte, len(msg))
	if _, err := io.ReadFull(reader, got); err != nil {
		t.Fatalf("read the echo of %q: %v", msg, err)
	}
	if string(got) != msg {
		t.Errorf("echo = %q, want %q", got, msg)
	}
}

// assertGateProblem checks res is the gate's problem+json answer of the given status and type.
func assertGateProblem(t *testing.T, res *http.Response, status int, typ contracts.ProblemType) {
	t.Helper()
	defer res.Body.Close()
	if res.StatusCode != status {
		t.Fatalf("status = %d, want %d", res.StatusCode, status)
	}
	if ct := res.Header.Get("Content-Type"); ct != "application/problem+json" {
		t.Errorf("content type = %q, want application/problem+json", ct)
	}
	var doc contracts.Problem
	if err := json.NewDecoder(res.Body).Decode(&doc); err != nil {
		t.Fatalf("decode the problem: %v", err)
	}
	if doc.Type != string(typ) || doc.Status != status {
		t.Errorf("problem = %+v, want type %q, status %d", doc, typ, status)
	}
}

// -- the check and the refusal --

func TestEditorGateRefusesARequestWithoutTheToken(t *testing.T) {
	addr, p := standInBehindAGate(t, editorGateHeaderTimeout)
	for _, tc := range []struct {
		name   string
		header http.Header
		query  string
	}{
		{name: "no header", header: http.Header{}},
		{name: "a wrong token", header: http.Header{EditorTokenHeader: {"0" + gateTestToken[1:]}}},
		{name: "an empty token", header: http.Header{EditorTokenHeader: {""}}},
		{name: "the token and another", header: http.Header{EditorTokenHeader: {gateTestToken, "other"}}},
		{name: "the token as a bearer", header: http.Header{"Authorization": {"Bearer " + gateTestToken}}},
		{name: "the token in the query", header: http.Header{}, query: "?tkn=" + gateTestToken},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req, err := http.NewRequest(http.MethodGet, "http://"+addr+"/code/ns-proj-abc123/"+tc.query, nil)
			if err != nil {
				t.Fatal(err)
			}
			req.Header = tc.header
			res, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			assertGateProblem(t, res, http.StatusUnauthorized, contracts.ProblemTypeEditorTokenRefused)
		})
	}
	if accepted, _, _, _ := p.counts(); accepted != 0 {
		t.Errorf("the editor accepted %d connections from a gate that refused everything", accepted)
	}
}

// The key request is refused like any other: it reaches the gate only from a caller that is not
// Pilot's proxy.
func TestEditorGateRefusesTheKeyRequestWithoutTheToken(t *testing.T) {
	addr, p := standInBehindAGate(t, editorGateHeaderTimeout)
	res, err := http.Post("http://"+addr+"/code/ns-proj-abc123/_vscode-cli/mint-key", "application/octet-stream", nil)
	if err != nil {
		t.Fatal(err)
	}
	assertGateProblem(t, res, http.StatusUnauthorized, contracts.ProblemTypeEditorTokenRefused)
	if got := p.seen(); len(got) != 0 {
		t.Errorf("the editor saw %d requests, want none", len(got))
	}
}

func TestEditorGateRefusesAWebSocketUpgradeWithoutTheToken(t *testing.T) {
	addr, p := standInBehindAGate(t, editorGateHeaderTimeout)
	for name, header := range map[string]http.Header{
		"no header":     {},
		"a wrong token": {EditorTokenHeader: {"wrong"}},
	} {
		t.Run(name, func(t *testing.T) {
			_, _, res, _ := webSocket(t, addr, "/code/ns-proj-abc123/?reconnectionToken=r1&reconnection=false&skipWebSocketFrames=false", header)
			assertGateProblem(t, res, http.StatusUnauthorized, contracts.ProblemTypeEditorTokenRefused)
		})
	}
	if accepted, _, _, _ := p.counts(); accepted != 0 {
		t.Errorf("the editor accepted %d connections, want none", accepted)
	}
}

// -- what passes --

// A request with the token reaches the editor without the header and otherwise as sent — the method,
// the request target with its empty `tkn=` and a query Go itself would not parse, Host, the cookies,
// the body, and the forwarding headers the caller sent or did not — and the editor's answer comes back
// as it sent it, its two policies, its framing header and both cookies included.
func TestEditorGatePassesARequestUnchangedButTheToken(t *testing.T) {
	for _, tc := range []struct {
		name       string
		forwarding http.Header
		builtFrom  string
	}{
		{name: "Host alone", forwarding: http.Header{}, builtFrom: "pilot.example:8443"},
		{name: "the caller's forwarding headers", forwarding: http.Header{
			"X-Forwarded-Host":  {"pilot.example"},
			"X-Forwarded-For":   {"10.1.2.3"},
			"X-Forwarded-Proto": {"https"},
		}, builtFrom: "pilot.example"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			addr, p := standInBehindAGate(t, editorGateHeaderTimeout)
			target := "/code/ns-proj-abc123/static/a%2Fb.js?tkn=&reconnectionToken=r1;odd"
			req, err := http.NewRequest(http.MethodPost, "http://"+addr+target, strings.NewReader("the body"))
			if err != nil {
				t.Fatal(err)
			}
			req.Host = "pilot.example:8443"
			req.Header = tc.forwarding.Clone()
			req.Header.Set(EditorTokenHeader, gateTestToken)
			req.Header.Set("Cookie", "vscode-cli-secret-half=half; vscode-secret-key-path=/code/ns-proj-abc123/_vscode-cli/mint-key")
			res, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			body, _ := io.ReadAll(res.Body)
			res.Body.Close()

			seen := p.seen()
			if len(seen) != 1 {
				t.Fatalf("the editor saw %d requests, want 1", len(seen))
			}
			got := seen[0]
			if got.method != http.MethodPost || got.requestURI != target || got.host != "pilot.example:8443" || got.body != "the body" {
				t.Errorf("the editor saw %s %s Host %s body %q, want POST %s Host pilot.example:8443 body \"the body\"",
					got.method, got.requestURI, got.host, got.body, target)
			}
			if values, ok := got.header[EditorTokenHeader]; ok {
				t.Errorf("the editor saw %s: %q", EditorTokenHeader, values)
			}
			if got.header.Get("Cookie") != req.Header.Get("Cookie") {
				t.Errorf("cookie = %q, want %q", got.header.Get("Cookie"), req.Header.Get("Cookie"))
			}
			for _, name := range forwardingHeaders {
				if !reflect.DeepEqual(got.header[name], tc.forwarding[name]) {
					t.Errorf("%s = %q, want %q as the caller sent it", name, got.header[name], tc.forwarding[name])
				}
			}

			if res.StatusCode != http.StatusOK || string(body) != standInPage {
				t.Errorf("answer = %d %q, want the editor's 200 page", res.StatusCode, body)
			}
			policies := res.Header.Values("Content-Security-Policy")
			if len(policies) != 2 || !strings.Contains(policies[0], "http://"+tc.builtFrom+";") || policies[1] != "frame-ancestors 'self'" {
				t.Errorf("policies = %q, want the editor's two, its addresses built from %s", policies, tc.builtFrom)
			}
			if got := res.Header.Get("X-Frame-Options"); got != "SAMEORIGIN" {
				t.Errorf("X-Frame-Options = %q, want SAMEORIGIN", got)
			}
			if got := res.Header.Values("Set-Cookie"); !reflect.DeepEqual(got, serveWebCookies) {
				t.Errorf("cookies = %q, want %q", got, serveWebCookies)
			}
		})
	}
}

// The upgrade passes with the token, both of a page's WebSockets open, the 101 comes back with the
// editor's headers, and each carries keep-alives both ways across idle gaps longer than the gate's
// header timeout.
func TestEditorGatePassesTheUpgradeAndHoldsTheWebSockets(t *testing.T) {
	addr, p := standInBehindAGate(t, 100*time.Millisecond)
	header := http.Header{
		EditorTokenHeader: {gateTestToken},
		"Cookie":          {"vscode-cli-secret-half=half"},
		"Origin":          {"https://pilot.example:8443"},
	}
	type ws struct {
		conn   net.Conn
		reader *bufio.Reader
	}
	var sockets []ws
	for i, target := range []string{
		"/code/ns-proj-abc123/?reconnectionToken=r1&reconnection=false&skipWebSocketFrames=false",
		"/code/ns-proj-abc123/?reconnectionToken=r2&reconnection=false&skipWebSocketFrames=false",
	} {
		conn, reader, res, key := webSocket(t, addr, target, header)
		if res.StatusCode != http.StatusSwitchingProtocols {
			t.Fatalf("WebSocket %d: status = %d, want 101", i, res.StatusCode)
		}
		accept := sha1.Sum([]byte(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
		if got, want := res.Header.Get("Sec-WebSocket-Accept"), base64.StdEncoding.EncodeToString(accept[:]); got != want {
			t.Errorf("WebSocket %d: Sec-WebSocket-Accept = %q, want %q", i, got, want)
		}
		if got := res.Header.Values("Set-Cookie"); !reflect.DeepEqual(got, serveWebCookies) {
			t.Errorf("WebSocket %d: cookies = %q, want %q", i, got, serveWebCookies)
		}
		if res.Header.Get("Content-Security-Policy") != "frame-ancestors 'self'" || res.Header.Get("X-Frame-Options") != "SAMEORIGIN" {
			t.Errorf("WebSocket %d: framing headers = %q", i, res.Header)
		}
		sockets = append(sockets, ws{conn, reader})
	}
	for i, got := range p.seen() {
		if _, ok := got.header[EditorTokenHeader]; ok {
			t.Errorf("upgrade %d reached the editor with %s", i, EditorTokenHeader)
		}
		if got.host != "pilot.example:8443" || !strings.Contains(got.requestURI, "reconnectionToken=r") {
			t.Errorf("upgrade %d reached the editor as Host %s %s", i, got.host, got.requestURI)
		}
	}

	for round := 0; round < 3; round++ {
		for i, s := range sockets {
			echoes(t, s.conn, s.reader, "keep-alive "+string(rune('a'+i))+string(rune('0'+round)))
		}
		time.Sleep(300 * time.Millisecond)
	}
}

// An editor that does not answer is the gate's own problem, which no answer of VS Code's is.
func TestEditorGateAnswersEditorUnreachableWhenTheSocketDoesNotAnswer(t *testing.T) {
	dir := t.TempDir()
	left := filepath.Join(dir, "left.sock")
	leaveSocket(t, left)
	for name, socket := range map[string]string{
		"no socket":           filepath.Join(dir, "none.sock"),
		"a socket left alone": left,
	} {
		t.Run(name, func(t *testing.T) {
			addr := gateOn(t, socket, editorGateHeaderTimeout)
			req, err := http.NewRequest(http.MethodGet, "http://"+addr+"/code/ns-proj-abc123/", nil)
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set(EditorTokenHeader, gateTestToken)
			res, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			assertGateProblem(t, res, http.StatusBadGateway, contracts.ProblemTypeEditorUnreachable)
		})
	}
}

// Nothing of the token is logged: neither the environment's token, admitted or made, nor a wrong
// value a caller sent.
func TestEditorGateLogsNothingOfTheToken(t *testing.T) {
	logs := captureEditorLogs(t)
	addr, _ := standInBehindAGate(t, editorGateHeaderTimeout)
	unreachable := gateOn(t, filepath.Join(t.TempDir(), "none.sock"), editorGateHeaderTimeout)
	const wrong = "a-wrong-token-value"
	for _, call := range []struct{ addr, token string }{{addr, gateTestToken}, {addr, wrong}, {unreachable, gateTestToken}} {
		req, err := http.NewRequest(http.MethodGet, "http://"+call.addr+"/code/ns-proj-abc123/", nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(EditorTokenHeader, call.token)
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.Copy(io.Discard, res.Body)
		res.Body.Close()
	}
	made, err := ensureEditorToken(filepath.Join(t.TempDir(), config.EditorTokenFilename))
	if err != nil {
		t.Fatal(err)
	}

	out := logs.String()
	for _, secret := range []string{gateTestToken, wrong, made} {
		if strings.Contains(out, secret) {
			t.Errorf("the log carries %q:\n%s", secret, out)
		}
	}
	if !strings.Contains(out, "refused a request") || !strings.Contains(out, "could not reach the editor") {
		t.Errorf("the log is missing the refusal or the unreachable editor:\n%s", out)
	}
}

// -- the token --

var hexToken = regexp.MustCompile(`^[0-9a-f]{64}$`)

// The token is made once, 0600, from 32 random bytes, and every later read — a restart, a new pod, a
// new release — gives the same one. A Reset empties the folder, and the next read makes a new one.
func TestEditorTokenIsMadeOnceAndKeptUntilAReset(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, config.EditorTokenFilename)
	first, err := ensureEditorToken(path)
	if err != nil {
		t.Fatal(err)
	}
	if !hexToken.MatchString(first) {
		t.Errorf("token = %q, want 64 hex digits", first)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Errorf("token file mode = %v, want 0600", mode)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 {
		t.Errorf("the folder holds %d entries, want the token file alone", len(entries))
	}

	again, err := ensureEditorToken(path)
	if err != nil || again != first {
		t.Errorf("second read = %q, %v, want the first token", again, err)
	}

	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	fresh, err := ensureEditorToken(path)
	if err != nil {
		t.Fatal(err)
	}
	if fresh == first || !hexToken.MatchString(fresh) {
		t.Errorf("token after a Reset = %q, want a new one", fresh)
	}
}

func TestEditorTokenThatCannotBeReadOrWrittenIsAnError(t *testing.T) {
	dir := t.TempDir()
	file := filepath.Join(dir, "a-file")
	if err := os.WriteFile(file, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	for name, path := range map[string]string{
		"no CLI data folder":           "",
		"a folder that is a file":      filepath.Join(file, config.EditorTokenFilename),
		"an empty token file":          file,
		"a folder that does not exist": filepath.Join(dir, "missing", config.EditorTokenFilename),
	} {
		t.Run(name, func(t *testing.T) {
			if token, err := ensureEditorToken(path); err == nil {
				t.Errorf("token = %q, want an error", token)
			}
		})
	}
}
