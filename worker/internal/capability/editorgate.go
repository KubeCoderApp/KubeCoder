package capability

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"os"
	"path/filepath"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/problem"
)

// EditorTokenHeader is the header a caller of the editor's gate sends the environment's editor token
// in, on every request and every WebSocket's opening.
const EditorTokenHeader = "X-Editor-Token"

// editorGateHeaderTimeout bounds reading a request's headers. Nothing else of the gate times out, and
// net/http clears a connection's deadlines when the proxy takes it over for a WebSocket, which the
// gate then holds for as long as either end keeps it.
const editorGateHeaderTimeout = 30 * time.Second

// forwardingHeaders are the headers httputil.ReverseProxy takes off an outbound request before its
// Rewrite runs. VS Code builds its addresses from X-Forwarded-Host, or else Host, so the gate puts
// back whatever the caller sent and adds none of its own.
var forwardingHeaders = []string{"Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto"}

// newEditorGate builds the gate in front of the editor's socket. A request, a WebSocket's upgrade
// included, passes only with exactly one EditorTokenHeader that equals token; anything else is
// refused with a 401 editor-token-refused problem, an answer VS Code never gives. What
// passes reaches the editor without the header and otherwise as sent: the method, the path and the
// query, Host, the cookies and the forwarding headers. The editor's answers come back as it sent
// them, and an upgrade is held until either end closes it. A socket that does not answer is 502
// editor-unreachable.
//
// Nothing of the token is logged.
func newEditorGate(token, socket string) http.Handler {
	proxy := &httputil.ReverseProxy{
		Rewrite: func(pr *httputil.ProxyRequest) {
			// The transport dials the socket whatever the host; the Host header stays the caller's.
			pr.Out.URL.Scheme = "http"
			pr.Out.URL.Host = "editor"
			pr.Out.URL.RawQuery = pr.In.URL.RawQuery
			for _, name := range forwardingHeaders {
				if values, ok := pr.In.Header[name]; ok {
					pr.Out.Header[name] = values
				}
			}
			pr.Out.Header.Del(EditorTokenHeader)
		},
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				var d net.Dialer
				return d.DialContext(ctx, "unix", socket)
			},
			// No Accept-Encoding of the transport's own, so an answer is never decompressed on the way.
			DisableCompression: true,
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			slog.Warn("the editor's gate could not reach the editor", "path", r.URL.Path, "error", err)
			problem.Write(w, problem.New(http.StatusBadGateway, contracts.ProblemTypeEditorUnreachable,
				"The editor did not answer through its gate"))
		},
	}
	want := []byte(token)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		values := r.Header.Values(EditorTokenHeader)
		if len(values) != 1 || subtle.ConstantTimeCompare([]byte(values[0]), want) != 1 {
			slog.Warn("the editor's gate refused a request", "remote", r.RemoteAddr, "path", r.URL.Path)
			problem.Write(w, problem.New(http.StatusUnauthorized, contracts.ProblemTypeEditorTokenRefused,
				"The editor's gate refused the request: it carries no valid "+EditorTokenHeader))
			return
		}
		proxy.ServeHTTP(w, r)
	})
}

// newEditorGateServer is the gate's server: it reads a request's headers within headerTimeout.
func newEditorGateServer(token, socket string, headerTimeout time.Duration) *http.Server {
	return &http.Server{Handler: newEditorGate(token, socket), ReadHeaderTimeout: headerTimeout}
}

// ensureEditorToken returns the environment's editor token from path, making it first when the file
// is absent: 32 random bytes, hex-encoded, written 0600 under a temporary name and renamed into
// place, so a crash never leaves a part-written token. An empty path or an empty file is an error.
func ensureEditorToken(path string) (string, error) {
	if path == "" {
		return "", errors.New("no CLI data folder to keep the editor's token in")
	}
	raw, err := os.ReadFile(path)
	if err == nil {
		if len(raw) == 0 {
			return "", fmt.Errorf("the editor's token file %s is empty", path)
		}
		return string(raw), nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	secret := make([]byte, 32)
	// crypto/rand.Read never returns an error.
	_, _ = rand.Read(secret)
	token := hex.EncodeToString(secret)
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+"-*")
	if err != nil {
		return "", err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.WriteString(token); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return "", err
	}
	if err := tmp.Close(); err != nil {
		return "", err
	}
	if err := os.Rename(tmp.Name(), path); err != nil {
		return "", err
	}
	slog.Info("made the editor's token", "path", path)
	return token, nil
}
