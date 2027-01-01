package catalogcli

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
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
		Services: []controllerclient.CatalogService{
			{Name: "postgres", Description: "Postgres 16 relational database.", Ports: []controllerclient.CatalogPort{{Port: 5432, Type: "tcp/udp"}},
				MemoryLimit: "1Gi"},
			{Name: "minio", Description: "Object storage.", Ports: []controllerclient.CatalogPort{{Port: 9000, Type: "http"}},
				MemoryLimit: "512Mi"},
		},
		Toolchains: []controllerclient.CatalogToolchain{
			{Name: "esp-idf", Description: "ESP-IDF firmware toolchain.", Ports: []controllerclient.CatalogPort{},
				MemoryLimit: "4Gi", HomeOverlays: []string{".ccache", ".espressif"}},
		},
		Secrets:           []string{"github-rw", "jenkins-token", "openai-api-key"},
		DeploymentSecrets: map[string][]string{"jenkins-token": {"JENKINS_API_TOKEN", "JENKINS_TOKEN"}},
		Profiles:          []string{"claude-dev"},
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
		"services:", "postgres", "Postgres 16 relational database.", "5432/tcp/udp", "memory limit: 1Gi",
		"minio", "9000/http", "memory limit: 512Mi",
		"toolchains:", "esp-idf", "ESP-IDF firmware toolchain.",
		"memory limit: 4Gi", "home overlays: .ccache, .espressif",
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

// A toolchain with no ports renders no `ports:` row in its block (portRows returns none).
func TestCatalogHumanRenderNoPorts(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	Run(d, false)

	for _, row := range entryBlock(t, out.String(), "esp-idf") {
		if strings.HasPrefix(row, "    ports:") {
			t.Errorf("esp-idf has no ports; its block must carry no ports row; got: %q", row)
		}
	}
}

// An empty section renders `(none)` rather than a blank line.
func TestCatalogHumanRenderEmptySections(t *testing.T) {
	empty := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{}, Toolchains: []controllerclient.CatalogToolchain{},
		Secrets: []string{}, DeploymentSecrets: map[string][]string{}, Profiles: []string{},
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
	if len(got.Secrets) != 3 || got.Profiles[0] != "claude-dev" {
		t.Errorf("decoded json secrets/profiles = %v / %v", got.Secrets, got.Profiles)
	}
}

// An empty catalog under --output=json emits `[]` for every section and `{}` for the
// deployment-wide secrets, never `null`.
func TestCatalogJSONEmptyIsBrackets(t *testing.T) {
	empty := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{}, Toolchains: []controllerclient.CatalogToolchain{},
		Secrets: []string{}, DeploymentSecrets: map[string][]string{}, Profiles: []string{},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: empty}}
	d, out, _ := newDeps(fc)
	Run(d, true)
	if strings.Contains(out.String(), "null") {
		t.Errorf("empty sections must encode to [], not null; got:\n%s", out.String())
	}
	if !strings.Contains(out.String(), `"deploymentSecrets": {}`) {
		t.Errorf("no deployment-wide secret must encode to {}; got:\n%s", out.String())
	}
}

// sectionRows returns the rendered rows of one names-only section: its heading row plus every row
// under it up to the blank line that closes it.
func sectionRows(t *testing.T, rendered, heading string) []string {
	t.Helper()
	lines := strings.Split(rendered, "\n")
	for i, ln := range lines {
		if ln != heading {
			continue
		}
		rows := []string{ln}
		for _, next := range lines[i+1:] {
			if next == "" {
				break
			}
			rows = append(rows, next)
		}
		return rows
	}
	t.Fatalf("no %q section in:\n%s", heading, rendered)
	return nil
}

// Slice 232: a secret every environment already receives carries, beside its name, every variable
// it arrives as — all of them when one key is mapped under several — while a secret the deployment
// does not deliver stays a bare name.
func TestCatalogMarksDeploymentSecrets(t *testing.T) {
	v := controllerclient.CatalogView{
		Secrets: []string{"github-rw", "jenkins-token", "youtrack-api-key"},
		DeploymentSecrets: map[string][]string{
			"jenkins-token":    {"JENKINS_API_TOKEN", "JENKINS_TOKEN"},
			"youtrack-api-key": {"YOUTRACK_TOKEN"},
		},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{
		"secrets:",
		"  github-rw",
		"  jenkins-token (in every environment as JENKINS_API_TOKEN, JENKINS_TOKEN)",
		"  youtrack-api-key (in every environment as YOUTRACK_TOKEN)",
	}
	if got := sectionRows(t, out.String(), "secrets:"); !reflect.DeepEqual(got, want) {
		t.Errorf("each deployment-wide secret carries its variables beside its name;\ngot  %q\nwant %q", got, want)
	}
}

// The whole path from the wire for the slice-232 marker: the controller's /catalog body, every
// deployment-wide variable included, reaches the screen beside its secret's name, and --output=json
// hands back that body verbatim — deploymentSecrets as the controller sent it.
func TestCatalogDeploymentSecretsFromTheWire(t *testing.T) {
	body := `{"services":[],"toolchains":[],` +
		`"secrets":["github-rw","jenkins-token"],` +
		`"deploymentSecrets":{"jenkins-token":["JENKINS_API_TOKEN","JENKINS_TOKEN"]},` +
		`"profiles":["claude-dev"]}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}))
	defer srv.Close()

	d, out, _ := newDeps(controllerclient.New(srv.URL, ""))
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "\n  jenkins-token (in every environment as JENKINS_API_TOKEN, JENKINS_TOKEN)\n") {
		t.Errorf("the wire's deploymentSecrets must mark jenkins-token; got:\n%s", out.String())
	}

	d, out, _ = newDeps(controllerclient.New(srv.URL, ""))
	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var sent, printed any
	if err := json.Unmarshal([]byte(body), &sent); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(out.Bytes(), &printed); err != nil {
		t.Fatalf("json output does not decode: %v\n%s", err, out.String())
	}
	if !reflect.DeepEqual(printed, sent) {
		t.Errorf("--output=json must be the controller's projection verbatim;\ngot  %v\nwant %v", printed, sent)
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

// entryBlock returns the rendered rows of one catalog entry: the `  <name>` row plus the rows
// stacked under it at four columns.
func entryBlock(t *testing.T, rendered, name string) []string {
	t.Helper()
	lines := strings.Split(rendered, "\n")
	for i, ln := range lines {
		if ln != "  "+name {
			continue
		}
		block := []string{ln}
		for _, next := range lines[i+1:] {
			if !strings.HasPrefix(next, "    ") {
				break
			}
			block = append(block, next)
		}
		return block
	}
	t.Fatalf("no rows for entry %q in:\n%s", name, rendered)
	return nil
}

// R1a/R1b: an entry is a stacked block, not a row — `  <name>` / `    <description>` /
// `    ports: …`, the shape `kc env describe`'s `tools & services` prints, with the ports on a row of
// their own rather than trailing the description. A service's block carries its sidecar's memory
// limit (slice 252), the row a toolchain's block has.
func TestCatalogEntryIsAStackedBlock(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{"  postgres", "    Postgres 16 relational database.", "    ports: 5432/tcp/udp", "    memory limit: 1Gi"}
	if got := entryBlock(t, out.String(), "postgres"); !reflect.DeepEqual(got, want) {
		t.Errorf("an entry must render as a stacked block;\ngot  %q\nwant %q", got, want)
	}
}

// R3: a toolchain's block carries the memory ceiling its sidecar runs under and the home paths it
// already supplies — stacked under the description in the same block shape, so a repo author can tell
// from the catalog what selecting the entry brings.
func TestCatalogToolchainCarriesItsLimitAndOverlays(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{
		"  esp-idf",
		"    ESP-IDF firmware toolchain.",
		"    memory limit: 4Gi",
		"    home overlays: .ccache, .espressif",
	}
	if got := entryBlock(t, out.String(), "esp-idf"); !reflect.DeepEqual(got, want) {
		t.Errorf("a toolchain block carries its limit and overlays;\ngot  %q\nwant %q", got, want)
	}
}

// A toolchain supplying no home overlay renders no overlays row, while its memory limit takes a row
// unconditionally — the controller carries one for every toolchain.
func TestCatalogToolchainWithoutOverlays(t *testing.T) {
	v := controllerclient.CatalogView{
		Toolchains: []controllerclient.CatalogToolchain{{Name: "go", Description: "The Go toolchain.", MemoryLimit: "2Gi"}},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{"  go", "    The Go toolchain.", "    memory limit: 2Gi"}
	if got := entryBlock(t, out.String(), "go"); !reflect.DeepEqual(got, want) {
		t.Errorf("a toolchain with no overlays renders no overlays row;\ngot  %q\nwant %q", got, want)
	}
}

// --output=json stays the controller's projection verbatim, which is why the two sections decode into
// separate shapes: the memory limit appears on both, each with its own projection's value, and the home
// overlays on a toolchain and NOWHERE on a service.
func TestCatalogJSONKeepsTheTwoSectionsApart(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var doc struct {
		Services   []map[string]any `json:"services"`
		Toolchains []map[string]any `json:"toolchains"`
	}
	if err := json.Unmarshal(out.Bytes(), &doc); err != nil {
		t.Fatalf("json output does not decode: %v\n%s", err, out.String())
	}
	if _, ok := doc.Services[0]["homeOverlays"]; ok {
		t.Errorf("a service must carry no homeOverlays key; got %v", doc.Services[0])
	}
	if _, ok := doc.Toolchains[0]["homeOverlays"]; !ok {
		t.Errorf("a toolchain must carry homeOverlays; got %v", doc.Toolchains[0])
	}
	if doc.Services[0]["memoryLimit"] != "1Gi" || doc.Services[1]["memoryLimit"] != "512Mi" {
		t.Errorf("services' memoryLimit = %v/%v, want the projection's own values",
			doc.Services[0]["memoryLimit"], doc.Services[1]["memoryLimit"])
	}
	if doc.Toolchains[0]["memoryLimit"] != "4Gi" {
		t.Errorf("toolchain memoryLimit = %v, want the projection's own value", doc.Toolchains[0]["memoryLimit"])
	}
}

// A service whose sidecar mounts the env's `/work` (slice 246) says so on a row of its block, after
// its ports and memory limit; a service that does not carries no such row, and --output=json keeps the
// flag on every service and on no toolchain.
func TestCatalogServiceMountingWorkSaysSo(t *testing.T) {
	v := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{
			{Name: "sync", Description: "Store sync daemon.", Ports: []controllerclient.CatalogPort{{Port: 8080, Type: "http"}},
				MemoryLimit: "1Gi", MountWork: true},
			{Name: "redis", Description: "Key-value store.", MemoryLimit: "256Mi"},
		},
		Toolchains: []controllerclient.CatalogToolchain{{Name: "go", Description: "The Go toolchain.", MemoryLimit: "2Gi"}},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	human := out.String()
	want := []string{"  sync", "    Store sync daemon.", "    ports: 8080/http", "    memory limit: 1Gi", "    mounts /work read-write"}
	if got := entryBlock(t, human, "sync"); !reflect.DeepEqual(got, want) {
		t.Errorf("a service mounting /work says so;\ngot  %q\nwant %q", got, want)
	}
	if got := entryBlock(t, human, "redis"); !reflect.DeepEqual(got, []string{"  redis", "    Key-value store.", "    memory limit: 256Mi"}) {
		t.Errorf("a service mounting no /work carries no mount row; got %q", got)
	}

	fc2 := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d2, out2, _ := newDeps(fc2)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var doc struct {
		Services   []map[string]any `json:"services"`
		Toolchains []map[string]any `json:"toolchains"`
	}
	if err := json.Unmarshal(out2.Bytes(), &doc); err != nil {
		t.Fatalf("json output does not decode: %v\n%s", err, out2.String())
	}
	if doc.Services[0]["mountWork"] != true || doc.Services[1]["mountWork"] != false {
		t.Errorf("services' mountWork = %v/%v, want true/false", doc.Services[0]["mountWork"], doc.Services[1]["mountWork"])
	}
	if _, ok := doc.Toolchains[0]["mountWork"]; ok {
		t.Errorf("a toolchain must carry no mountWork key; got %v", doc.Toolchains[0])
	}
}

// R1f, an accepted cost of the restack: a short entry keeps its description on a row of its own under
// the name and is NOT special-cased back onto one.
func TestCatalogShortEntryKeepsItsDescriptionOnARowOfItsOwn(t *testing.T) {
	v := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{{Name: "redis", Description: "Key-value store.", MemoryLimit: "256Mi"}},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	want := []string{"  redis", "    Key-value store.", "    memory limit: 256Mi"}
	if got := entryBlock(t, out.String(), "redis"); !reflect.DeepEqual(got, want) {
		t.Errorf("a short entry keeps its description on a row of its own;\ngot  %q\nwant %q", got, want)
	}
}

// R1d: a blank line separates the four sections, as `kc env describe` has — the entries are blocks
// now, and the sections run together without one. The first section opens the output.
func TestCatalogSectionsAreSeparatedByABlankLine(t *testing.T) {
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: sampleView()}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	lines := strings.Split(strings.TrimRight(out.String(), "\n"), "\n")
	if lines[0] != "services:" {
		t.Errorf("the first section opens the output; got %q", lines[0])
	}
	for _, heading := range []string{"toolchains:", "secrets:", "profiles:"} {
		at := -1
		for i, ln := range lines {
			if ln == heading {
				at = i
			}
		}
		if at <= 0 {
			t.Fatalf("no %q section in:\n%s", heading, out.String())
		}
		if lines[at-1] != "" {
			t.Errorf("%q must follow a blank line; the row above it is %q", heading, lines[at-1])
		}
	}
}

// Card #874: a description longer than the row budget folds at word boundaries into rows stacked
// under the name, losing no text, and the ports and the memory limit still take the block's last two
// rows. The fold consults no terminal — this writer is a buffer.
func TestCatalogFoldsLongDescriptions(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("an object store running as a sidecar in this pod. ", 5))
	v := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{
			{Name: "minio", Description: long, Ports: []controllerclient.CatalogPort{{Port: 9000, Type: "http"}}, MemoryLimit: "512Mi"},
		},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	block := entryBlock(t, out.String(), "minio")
	if len(block) < 5 {
		t.Fatalf("a %d-column description must fold into several rows; got %q", utf8.RuneCountInString(long), block)
	}
	if got := block[len(block)-2:]; !reflect.DeepEqual(got, []string{"    ports: 9000/http", "    memory limit: 512Mi"}) {
		t.Errorf("the ports and the memory limit take rows of their own under the description; got %q", got)
	}
	var pieces []string
	for _, row := range block[1 : len(block)-2] {
		pieces = append(pieces, strings.TrimPrefix(row, "    "))
	}
	if joined := strings.Join(pieces, " "); joined != long {
		t.Errorf("the fold must preserve the description's words in order; got %q", joined)
	}
}

// Card #874's complaint, measured where the operator reads it: every rendered row of a catalog
// carrying a long description and a name as wide as a DNS or toolchain name may reach fits 80
// columns.
func TestCatalogRowsFitEightyColumns(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("an object store running as a sidecar in this pod. ", 5))
	v := sampleView()
	v.Services = append(v.Services, controllerclient.CatalogService{
		Name:        strings.Repeat("s", 63),
		Description: long,
		Ports:       []controllerclient.CatalogPort{{Port: 9000, Type: "http"}},
		MemoryLimit: "16Gi",
	})
	v.Toolchains = append(v.Toolchains, controllerclient.CatalogToolchain{
		Name:         strings.Repeat("t", 63),
		Description:  long,
		MemoryLimit:  "16Gi",
		HomeOverlays: []string{".cache/pip", ".local/share/pnpm/store", ".cargo/registry", ".gradle/caches", ".m2/repository"},
	})
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	for _, row := range strings.Split(out.String(), "\n") {
		if n := utf8.RuneCountInString(row); n > 80 {
			t.Errorf("rendered row is %d columns, want <= 80: %q", n, row)
		}
	}
}

// --output=json is untouched by the fold: the description is carried as its one authored string.
func TestCatalogJSONDescriptionIsUnfolded(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("an object store running as a sidecar in this pod. ", 5))
	v := controllerclient.CatalogView{
		Services: []controllerclient.CatalogService{{Name: "minio", Description: long}},
	}
	fc := &fakeCatalogClient{resp: controllerclient.CatalogResponse{Status: controllerclient.CatalogOK, View: v}}
	d, out, _ := newDeps(fc)
	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var got controllerclient.CatalogView
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("json output does not decode: %v\n%s", err, out.String())
	}
	if got.Services[0].Description != long {
		t.Errorf("json must carry the authored description unfolded; got %q", got.Services[0].Description)
	}
}
