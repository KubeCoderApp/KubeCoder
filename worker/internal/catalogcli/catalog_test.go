package catalogcli

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/cliproblem"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// fakeCatalogClient is a scripted controllerclient.CatalogClient: it returns a canned CatalogResponse
// and records whether it was called (the precondition test asserts it is NOT dialed).
type fakeCatalogClient struct {
	resp  controllerclient.CatalogResponse
	calls int
}

func (f *fakeCatalogClient) Catalog() controllerclient.CatalogResponse {
	f.calls++
	return f.resp
}

func newDeps(c controllerclient.CatalogClient) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{Client: c, Out: &out, Err: &errb}, &out, &errb
}

func sampleView() controllerclient.CatalogView {
	return controllerclient.CatalogView{
		Services: []controllerclient.CatalogEntry{
			{Name: "postgres", Description: "Postgres 16 relational database.", Ports: []controllerclient.CatalogPort{{Port: 5432, Type: "tcp/udp"}}},
			{Name: "minio", Description: "Object storage.", Ports: []controllerclient.CatalogPort{{Port: 9000, Type: "http"}}},
		},
		Toolchains: []controllerclient.CatalogEntry{
			{Name: "esp-idf", Description: "ESP-IDF firmware toolchain.", Ports: []controllerclient.CatalogPort{}},
		},
		Secrets:  []string{"github-rw", "openai-api-key"},
		Profiles: []string{"claude-dev"},
	}
}

// A 200 renders the human catalog: each section heading, every name, its description, and its ports;
// exit 0, nothing on Err.
func TestCatalogHumanRender(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, errb := newDeps(fc)

	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	for _, want := range []string{
		"services:", "postgres", "Postgres 16 relational database.", "5432/tcp/udp",
		"minio", "9000/http",
		"toolchains:", "esp-idf", "ESP-IDF firmware toolchain.",
		"secrets:", "github-rw", "openai-api-key",
		"profiles:", "claude-dev",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("human render missing %q; got:\n%s", want, s)
		}
	}
	if errb.Len() != 0 {
		t.Errorf("Err should be empty on success; got: %s", errb.String())
	}
}

// A toolchain with no ports renders no `ports:` fragment on its line (formatPorts returns "").
func TestCatalogHumanRenderNoPorts(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	Run(d, false)

	for _, ln := range strings.Split(out.String(), "\n") {
		if strings.Contains(ln, "esp-idf") && strings.Contains(ln, "ports:") {
			t.Errorf("esp-idf has no ports; its line must carry no `ports:` fragment; got: %q", ln)
		}
	}
}

// R2 (slice 098): the name column is measured in RUNES. `café-db` is the section's widest name at 7
// columns but its widest at 8 bytes, so byte measurement pads the column one wider than any name
// renders and pushes every description one column right of the offset asserted here.
func TestCatalogHumanRenderAlignsMultiByteNames(t *testing.T) {
	v := sampleView()
	v.Services = []controllerclient.CatalogEntry{
		{Name: "café-db", Description: "the multi-byte one"},
		{Name: "pg", Description: "the ascii one"},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	// Two leading spaces of indent + the name column padded to `café-db` (7 runes, 8 bytes) + two.
	const descAt = 11
	for _, c := range []struct{ name, desc string }{
		{"café-db", "the multi-byte one"},
		{"pg", "the ascii one"},
	} {
		line := entryLine(t, out.String(), c.name)
		row := []rune(line)
		if len(row) < descAt || string(row[descAt:]) != c.desc {
			t.Errorf("description must start at rune offset %d on every entry row; row %q", descAt, line)
		}
	}
}

// entryLine returns the single rendered line for the named catalog entry, failing when absent.
func entryLine(t *testing.T, rendered, name string) string {
	t.Helper()
	for _, ln := range strings.Split(rendered, "\n") {
		if strings.HasPrefix(ln, "  "+name) {
			return ln
		}
	}
	t.Fatalf("no line for entry %q in:\n%s", name, rendered)
	return ""
}

// An empty section renders `(none)` rather than a blank line.
func TestCatalogHumanRenderEmptySections(t *testing.T) {
	empty := controllerclient.CatalogView{
		Services: []controllerclient.CatalogEntry{}, Toolchains: []controllerclient.CatalogEntry{},
		Secrets: []string{}, Profiles: []string{},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: empty}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if strings.Count(out.String(), "(none)") != 4 {
		t.Errorf("want `(none)` under each of the four empty sections; got:\n%s", out.String())
	}
}

// --output=json emits the catalog projection as a two-space-indented JSON object that round-trips
// back to the same fields (the `kc project list` idiom).
func TestCatalogJSONRender(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)

	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "\n  \"services\"") {
		t.Errorf("json output must be two-space indented; got:\n%s", out.String())
	}
	var got controllerclient.CatalogView
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("json output does not decode: %v\n%s", err, out.String())
	}
	if len(got.Services) != 2 || got.Services[0].Name != "postgres" || got.Services[0].Ports[0].Port != 5432 {
		t.Errorf("decoded json = %+v, want the sample services", got.Services)
	}
	if len(got.Secrets) != 2 || got.Profiles[0] != "claude-dev" {
		t.Errorf("decoded json secrets/profiles = %v / %v", got.Secrets, got.Profiles)
	}
}

// An empty catalog under --output=json emits `[]` for every section, never `null`.
func TestCatalogJSONEmptyIsBrackets(t *testing.T) {
	empty := controllerclient.CatalogView{
		Services: []controllerclient.CatalogEntry{}, Toolchains: []controllerclient.CatalogEntry{},
		Secrets: []string{}, Profiles: []string{},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: empty}}
	d, out, _ := newDeps(fc)
	Run(d, true)
	if strings.Contains(out.String(), "null") {
		t.Errorf("empty sections must encode to [], not null; got:\n%s", out.String())
	}
}

// A transport failure returns 1 with a controller-unreachable stderr message; nothing on Out.
func TestCatalogTransport(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{
		Status: controllerclient.CatalogTransport, Err: errors.New("dial tcp: connection refused"),
	}}
	d, out, errb := newDeps(fc)

	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "unreachable") || !strings.Contains(errb.String(), "connection refused") {
		t.Errorf("transport message missing the cause; got:\n%s", errb.String())
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a failure; got: %s", out.String())
	}
}

// A 503 that carried no problem document keeps `kc catalog`'s exit 1 — the command has no 5 arm —
// and names the answer as unreachable rather than quoting a status the controller never composed.
func TestCatalogUnavailableReadsAsUnreachable(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{
		Status: controllerclient.CatalogUnavailable, HTTPStatus: 503,
	}}
	d, out, errb := newDeps(fc)

	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if got := errb.String(); got != "controller unreachable: "+cliproblem.Unavailable+"\n" {
		t.Errorf("stderr = %q, want the unreachable line naming the bare 503", got)
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a failure; got: %s", out.String())
	}
}

// A non-2xx or a malformed 200 (both CatalogOther) returns 1, printing the controller's own words
// when it sent a problem document (#478), the bare status when it did not, and the decode error
// when its body could not be read.
func TestCatalogOtherStatus(t *testing.T) {
	cases := []struct {
		name string
		resp controllerclient.CatalogResponse
		want string
	}{
		{"problem document", controllerclient.CatalogResponse{
			Status: controllerclient.CatalogOther,
			Problem: controllerclient.Problem{
				Document: true,
				Type:     "secret-catalog-unavailable",
				Title:    "the secret catalog is unavailable",
				Detail:   "try again shortly",
			},
			HTTPStatus: 503,
		}, "kc catalog: the secret catalog is unavailable\ntry again shortly\n"},
		{"no problem document", controllerclient.CatalogResponse{
			Status: controllerclient.CatalogOther, HTTPStatus: 500,
		}, "kc catalog: the controller answered 500\n"},
		// A malformed 200 is explained by the decode error that actually occurred; the 200 it
		// arrived with is a success code and explains nothing.
		{"malformed 200", controllerclient.CatalogResponse{
			Status: controllerclient.CatalogOther, HTTPStatus: 200,
			Err: errors.New("decode catalog: invalid character 'n' looking for beginning of value"),
		}, "kc catalog: the controller's answer could not be read: decode catalog: invalid character 'n' looking for beginning of value\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fc := &fakeCatalogClient{resp: tc.resp}
			d, _, errb := newDeps(fc)

			if code := Run(d, false); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if errb.String() != tc.want {
				t.Errorf("stderr = %q, want %q", errb.String(), tc.want)
			}
		})
	}
}

// The whole path from the wire to the operator's screen: a controller answering 200 with a body the
// client cannot decode ends with the decode error on stderr and the 200 nowhere in it. The client's
// own coverage stops at "Err is non-nil"; this is the half that says what the operator reads.
func TestMalformed200IsExplainedByTheDecodeErrorNotTheStatus(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`not json`))
	}))
	defer srv.Close()

	d, out, errb := newDeps(controllerclient.New(srv.URL, ""))
	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if got := errb.String(); !strings.HasPrefix(got, "kc catalog: the controller's answer could not be read: decode catalog: ") {
		t.Errorf("stderr = %q, want the decode error as the explanation", got)
	}
	if strings.Contains(errb.String(), "200") {
		t.Errorf("stderr = %q, want the success status offered as no part of the failure", errb.String())
	}
	if out.Len() != 0 {
		t.Errorf("Out should be empty on a failure; got: %s", out.String())
	}
}

// A precondition failure (Deps{LoadErr}) returns 1, prints the message to Err, and NEVER dials the
// client.
func TestCatalogPreconditionLoadErr(t *testing.T) {
	fc := &fakeCatalogClient{}
	var errb bytes.Buffer
	d := Deps{LoadErr: "kc catalog is not configured for this pod: KUBECODER_CONTROLLER_URL unset (broken or outdated pod)", Client: fc, Err: &errb}

	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_CONTROLLER_URL") {
		t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
	}
	if fc.calls != 0 {
		t.Errorf("client dialed %d times on a precondition failure; want 0", fc.calls)
	}
}

// preconditionError is TOKEN-LESS: a config with the controller URL set but the self-action token
// UNSET is OK (kc catalog works without the token), while a missing URL names KUBECODER_CONTROLLER_URL.
func TestCatalogPreconditionIsTokenless(t *testing.T) {
	ok := preconditionError(&config.Config{ControllerURL: "http://controller", SelfActionToken: ""})
	if ok != "" {
		t.Errorf("catalog must work with the self-action token unset; got LoadErr %q", ok)
	}

	missing := preconditionError(&config.Config{ControllerURL: ""})
	if !strings.Contains(missing, "KUBECODER_CONTROLLER_URL") {
		t.Errorf("a missing controller URL must name KUBECODER_CONTROLLER_URL; got %q", missing)
	}
}
