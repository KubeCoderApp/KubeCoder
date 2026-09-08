package envdescribecli

import (
	"bytes"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/pvginkel/KubeCoder/worker/internal/cliproblem"
	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// fakeEnvReadClient is a scripted controllerclient.EnvReadClient: it returns a canned EnvResponse and
// records the env-id it received and whether it was called at all.
type fakeEnvReadClient struct {
	resp     controllerclient.EnvResponse
	calls    int
	gotEnvId string
}

func (f *fakeEnvReadClient) SelfRead(envId string) controllerclient.EnvResponse {
	f.calls++
	f.gotEnvId = envId
	return f.resp
}

func strptr(s string) *string { return &s }

// modeValue returns the value on the rundown's `mode:` header line. Grepping the whole rundown for
// the mode word cannot pin it: a recovery env's issue title and detail carry "recovery" too, so a
// header naming the wrong mode would satisfy the grep.
func modeValue(t *testing.T, rundown string) string {
	t.Helper()
	for _, line := range strings.Split(rundown, "\n") {
		if rest, ok := strings.CutPrefix(line, "mode:"); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("rundown has no mode: line; got:\n%s", rundown)
	return ""
}

// sshOpenURL is the controller's https `ssh/open` redirect as the snapshot surfaces it (D089) — never
// the raw vscode:// deep link behind it.
const sshOpenURL = "https://kubecoder.home/environments/env-abc/ssh/open"

// fullEnv is the self-read half of the join used across the render tests: a postgres service (matched
// by an instruction section for its ports), an unmatched minio service, an application port, the DNS
// name, capabilities, status, and the memory limit.
func fullEnv() controllerclient.Environment {
	return controllerclient.Environment{
		Name:   strptr("my-env"),
		Status: "running",
		Mode:   "normal",
		Services: []controllerclient.ServiceStatus{
			{Name: "postgres", State: "ready", ExposedPorts: []controllerclient.ExposedPort{{Port: 5432, Type: "tcp"}}},
			{Name: "minio", State: "ready", ExposedPorts: []controllerclient.ExposedPort{{Port: 9000, Type: "http", URL: "http://my-env.home:9000"}}},
		},
		Ports:     []controllerclient.Port{{Name: "web", Port: 5000, Type: "http", URL: "http://my-env.home:5000"}},
		Endpoints: controllerclient.Endpoints{DNSName: "my-env.home"},
		Capabilities: controllerclient.Capabilities{
			CodeTunnel: controllerclient.TunnelCapability{State: "active", URL: "https://kubecoder.home/tunnel"},
			Github:     controllerclient.GithubCapability{Level: "rw"},
			Samba:      controllerclient.SambaCapability{Enabled: true},
			Sshd:       controllerclient.SshdCapability{State: "running", URL: sshOpenURL},
		},
		MemoryLimit: "8Gi",
	}
}

// depsFor builds a Deps with the env-level instructions + sections joined against the given self-read.
func depsFor(env controllerclient.Environment, instructions string, sections []contracts.InstructionSection) (Deps, *fakeEnvReadClient, *bytes.Buffer, *bytes.Buffer) {
	fc := &fakeEnvReadClient{resp: controllerclient.EnvResponse{Status: controllerclient.EnvReadOK, Env: env}}
	var out, errb bytes.Buffer
	d := Deps{
		EnvId:               "env-abc",
		Instructions:        instructions,
		InstructionSections: sections,
		Client:              fc,
		Out:                 &out,
		Err:                 &errb,
	}
	return d, fc, &out, &errb
}

// The join renders BOTH halves in one human view: the env-level instructions, each section's name +
// verbatim blurb, the section's ports (joined from the self-read service of the same name), plus the
// self-read facts (services with state, application ports, dns name, capabilities, status, memory).
func TestJoinRendersBothHalvesHuman(t *testing.T) {
	d, fc, out, _ := depsFor(fullEnv(), "This env builds the DesignAssistant backend.", []contracts.InstructionSection{
		{Name: "postgres", Instructions: "Postgres 16. Login with dev/dev123."},
		{Name: "esp-idf", Instructions: "ESP-IDF firmware toolchain."},
	})

	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if fc.calls != 1 || fc.gotEnvId != "env-abc" {
		t.Errorf("self-read called %d times with %q; want 1 with env-abc", fc.calls, fc.gotEnvId)
	}
	s := out.String()
	for _, want := range []string{
		"This env builds the DesignAssistant backend.", // env-level instructions (local half)
		"postgres", "Postgres 16. Login with dev/dev123.", // section name + blurb
		"5432/tcp",                               // section ports joined from the postgres service
		"esp-idf", "ESP-IDF firmware toolchain.", // a tool section with no service ports
		"minio", "ready", // self-read service + state
		"web", "5000/http", // application port
		"my-env.home",                        // endpoints.dnsName
		"rw", "active", "enabled", "running", // capabilities: github / code-tunnel / samba / sshd
		"running", // status
		"8Gi",     // memory limit
	} {
		if !strings.Contains(s, want) {
			t.Errorf("human view missing %q; got:\n%s", want, s)
		}
	}
}

// --output=json emits kc's OWN projected view (asserted by its projected keys), and NOT a raw
// Environment dump: repoDirs / packages / cpuLimit / storage are absent.
func TestJSONIsProjectedViewNotRawEnvironment(t *testing.T) {
	d, _, out, _ := depsFor(fullEnv(), "env blurb", []contracts.InstructionSection{
		{Name: "postgres", Instructions: "Postgres 16."},
	})

	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	raw := out.String()

	var view struct {
		EnvId        string `json:"envId"`
		Name         string `json:"name"`
		Status       string `json:"status"`
		Mode         string `json:"mode"`
		MemoryLimit  string `json:"memoryLimit"`
		DNSName      string `json:"dnsName"`
		Instructions string `json:"instructions"`
		Capabilities struct {
			Github     string `json:"github"`
			CodeTunnel struct {
				State string `json:"state"`
				URL   string `json:"url"`
			} `json:"codeTunnel"`
			Samba bool `json:"samba"`
			Sshd  struct {
				State string `json:"state"`
				URL   string `json:"url"`
			} `json:"sshd"`
		} `json:"capabilities"`
		Sections []struct {
			Name         string `json:"name"`
			Instructions string `json:"instructions"`
			Ports        []struct {
				Port int    `json:"port"`
				Type string `json:"type"`
			} `json:"ports"`
		} `json:"sections"`
		Services []struct {
			Name  string `json:"name"`
			State string `json:"state"`
		} `json:"services"`
		Ports []struct {
			Name string `json:"name"`
			Port int    `json:"port"`
		} `json:"ports"`
	}
	if err := json.Unmarshal([]byte(raw), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, raw)
	}

	if view.EnvId != "env-abc" || view.Status != "running" || view.Mode != "normal" || view.MemoryLimit != "8Gi" || view.DNSName != "my-env.home" {
		t.Errorf("projected header wrong: %+v", view)
	}
	if view.Instructions != "env blurb" {
		t.Errorf("projected instructions = %q, want env blurb", view.Instructions)
	}
	if view.Capabilities.Github != "rw" || !view.Capabilities.Samba || view.Capabilities.CodeTunnel.State != "active" ||
		view.Capabilities.Sshd.State != "running" || view.Capabilities.Sshd.URL != sshOpenURL {
		t.Errorf("projected capabilities wrong: %+v", view.Capabilities)
	}
	if len(view.Sections) != 1 || view.Sections[0].Name != "postgres" || len(view.Sections[0].Ports) != 1 || view.Sections[0].Ports[0].Port != 5432 {
		t.Errorf("projected section (joined ports) wrong: %+v", view.Sections)
	}
	if len(view.Services) != 2 || view.Ports[0].Name != "web" {
		t.Errorf("projected services/ports wrong: services=%+v ports=%+v", view.Services, view.Ports)
	}

	// It is kc's projection, not a raw Environment: excluded/never-present keys must be absent.
	for _, banned := range []string{"repoDirs", "packages", "cpuLimit", "cpu", "storage", "loadBalancerIP", "secrets", "credentials"} {
		if strings.Contains(raw, banned) {
			t.Errorf("projected JSON leaks raw/excluded key %q; got:\n%s", banned, raw)
		}
	}
}

// The ssh transport renders beside github / code-tunnel / samba in BOTH forms, reporting the state the
// snapshot carries rather than a hard-coded one: `running` with the controller's https ssh/open link,
// every other state on its own, and `(none)` for a snapshot that carries no sshd block at all.
func TestSshdTransportRendersFromTheSnapshot(t *testing.T) {
	cases := []struct {
		name     string
		sshd     controllerclient.SshdCapability
		wantLine string
		wantURL  string
	}{
		{"running", controllerclient.SshdCapability{State: "running", URL: sshOpenURL}, "  sshd:         running — " + sshOpenURL + "\n", sshOpenURL},
		{"awaiting identity", controllerclient.SshdCapability{State: "awaiting-identity"}, "  sshd:         awaiting-identity\n", ""},
		{"failed", controllerclient.SshdCapability{State: "failed"}, "  sshd:         failed\n", ""},
		{"disabled", controllerclient.SshdCapability{State: "disabled"}, "  sshd:         disabled\n", ""},
		{"absent from the snapshot", controllerclient.SshdCapability{}, "  sshd:         (none)\n", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			env := fullEnv()
			env.Capabilities.Sshd = tc.sshd
			d, _, out, _ := depsFor(env, "", nil)
			if code := Run(d, false); code != 0 {
				t.Fatalf("human exit = %d, want 0", code)
			}
			if !strings.Contains(out.String(), tc.wantLine) {
				t.Errorf("human capabilities block missing %q; got:\n%s", tc.wantLine, out.String())
			}

			d2, _, out2, _ := depsFor(env, "", nil)
			if code := Run(d2, true); code != 0 {
				t.Fatalf("json exit = %d, want 0", code)
			}
			var view struct {
				Capabilities struct {
					Sshd struct {
						State string `json:"state"`
						URL   string `json:"url"`
					} `json:"sshd"`
				} `json:"capabilities"`
			}
			if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
				t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
			}
			if view.Capabilities.Sshd.State != tc.sshd.State || view.Capabilities.Sshd.URL != tc.wantURL {
				t.Errorf("projected sshd = %+v, want state %q url %q", view.Capabilities.Sshd, tc.sshd.State, tc.wantURL)
			}
		})
	}
}

// Fleet reach renders beside github in BOTH forms, from the snapshot's RESOLVED leaf — this command
// is one of the two places the ruling puts the fact in front of the agent (slice 213). An env that
// asked on a deployment that cannot provide arrives false and must read `disabled` here, so the
// rundown never claims reach the pod does not have.
func TestFleetAdminRendersFromTheSnapshot(t *testing.T) {
	for _, tc := range []struct {
		name     string
		enabled  bool
		wantLine string
	}{
		{"granted", true, "  fleet-admin:  enabled\n"},
		{"not granted", false, "  fleet-admin:  disabled\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := fullEnv()
			env.Capabilities.FleetAdmin = controllerclient.FleetAdminCapability{Enabled: tc.enabled}
			d, _, out, _ := depsFor(env, "", nil)
			if code := Run(d, false); code != 0 {
				t.Fatalf("human exit = %d, want 0", code)
			}
			if !strings.Contains(out.String(), tc.wantLine) {
				t.Errorf("human capabilities block missing %q; got:\n%s", tc.wantLine, out.String())
			}

			d2, _, out2, _ := depsFor(env, "", nil)
			if code := Run(d2, true); code != 0 {
				t.Fatalf("json exit = %d, want 0", code)
			}
			// The projection flattens to a bare bool, on `samba`'s footing.
			var view struct {
				Capabilities struct {
					FleetAdmin bool `json:"fleetAdmin"`
				} `json:"capabilities"`
			}
			if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
				t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
			}
			if view.Capabilities.FleetAdmin != tc.enabled {
				t.Errorf("projected fleetAdmin = %v, want %v", view.Capabilities.FleetAdmin, tc.enabled)
			}
		})
	}
}

// A D147 blurb carrying an operator-authored dev credential appears VERBATIM (Option A), in both human
// and JSON, and nothing ESO-sourced is introduced.
func TestBlurbCredentialAppearsVerbatim(t *testing.T) {
	const cred = "Login with admin / s3cr3t-P@ss."
	d, _, out, _ := depsFor(fullEnv(), "", []contracts.InstructionSection{
		{Name: "postgres", Instructions: "Postgres 16. " + cred},
	})
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), cred) {
		t.Errorf("human view must print the blurb credential verbatim; got:\n%s", out.String())
	}

	d2, _, out2, _ := depsFor(fullEnv(), "", []contracts.InstructionSection{
		{Name: "postgres", Instructions: "Postgres 16. " + cred},
	})
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	if !strings.Contains(out2.String(), cred) {
		t.Errorf("json view must carry the blurb credential verbatim; got:\n%s", out2.String())
	}
}

// The memory limit is surfaced; a CPU limit is nowhere in the output (slice.md §3 #4).
func TestMemoryInCPUOut(t *testing.T) {
	d, _, out, _ := depsFor(fullEnv(), "", nil)
	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "8Gi") {
		t.Errorf("memory limit must be surfaced; got:\n%s", out.String())
	}
	if strings.Contains(out.String(), "cpu") || strings.Contains(out.String(), "Cpu") || strings.Contains(out.String(), "CPU") {
		t.Errorf("no CPU limit may appear; got:\n%s", out.String())
	}
}

// An env with no instructions and empty services/ports/issues renders empty sections, not errors:
// human prints `(none)`, JSON emits `[]` (non-nil slices), exit 0.
func TestEmptyFieldsRenderEmptyNotError(t *testing.T) {
	empty := controllerclient.Environment{Name: nil, Status: "stopped", Mode: "normal"}
	d, _, out, _ := depsFor(empty, "", nil)
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "(none)") {
		t.Errorf("empty sections must render (none); got:\n%s", out.String())
	}
	if !strings.Contains(out.String(), "issues:\n  (none)") {
		t.Errorf("an empty issues channel must render its own (none); got:\n%s", out.String())
	}
	// A null display name falls back to the env-id on the header.
	if !strings.Contains(out.String(), "env-abc") {
		t.Errorf("a null name must fall back to the env-id; got:\n%s", out.String())
	}

	d2, _, out2, _ := depsFor(empty, "", nil)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	if !strings.Contains(out2.String(), `"sections": []`) || !strings.Contains(out2.String(), `"services": []`) ||
		!strings.Contains(out2.String(), `"ports": []`) || !strings.Contains(out2.String(), `"issues": []`) {
		t.Errorf("empty projected slices must render []; got:\n%s", out2.String())
	}
}

// A recovery env (D205): the rundown names the mode in its header and carries the controller's
// refusal through the issues channel (D165) — severity, title, detail verbatim, in both views.
func TestRecoveryModeAndItsRefusalRender(t *testing.T) {
	const refusal = "services.web.port: value is not a valid integer"
	recovery := controllerclient.Environment{
		Name:   strptr("my-env"),
		Status: "running",
		Mode:   "recovery",
		Issues: []controllerclient.Issue{{
			Severity: "error",
			Title:    "The environment is in recovery mode",
			Detail:   "KubeCoder refused this environment's configuration: " + refusal + ". Fix .kubecoder/config.yaml, then restart the environment.",
		}},
	}

	d, _, out, _ := depsFor(recovery, "", nil)
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	s := out.String()
	if got := modeValue(t, s); got != "recovery" {
		t.Errorf("header mode line = %q, want recovery; got:\n%s", got, s)
	}
	for _, want := range []string{
		"[error]", "The environment is in recovery mode",
		refusal, ".kubecoder/config.yaml",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("human view missing %q; got:\n%s", want, s)
		}
	}

	d2, _, out2, _ := depsFor(recovery, "", nil)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	var view struct {
		Mode   string `json:"mode"`
		Status string `json:"status"`
		Issues []struct {
			Severity string `json:"severity"`
			Title    string `json:"title"`
			Detail   string `json:"detail"`
		} `json:"issues"`
	}
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	if view.Mode != "recovery" || view.Status != "running" {
		t.Errorf("projected mode/status = %q/%q, want recovery/running", view.Mode, view.Status)
	}
	if len(view.Issues) != 1 || view.Issues[0].Severity != "error" ||
		view.Issues[0].Title != "The environment is in recovery mode" ||
		!strings.Contains(view.Issues[0].Detail, refusal) {
		t.Errorf("projected issues wrong: %+v", view.Issues)
	}
}

// A precondition failure (Deps{LoadErr}) returns 1, prints to Err, and NEVER dials the controller.
func TestPreconditionLoadErrRunsNothing(t *testing.T) {
	fc := &fakeEnvReadClient{}
	var errb bytes.Buffer
	d := Deps{
		LoadErr: "kc env describe is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)",
		Client:  fc,
		Err:     &errb,
	}
	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN") {
		t.Errorf("precondition message missing the missing var; got:\n%s", errb.String())
	}
	if fc.calls != 0 {
		t.Errorf("a precondition failure must not dial the controller; calls = %d", fc.calls)
	}
}

// The controller failure modes each yield exit 1 with a distinct diagnostic and print nothing to Out.
func TestControllerFailureModes(t *testing.T) {
	cases := []struct {
		name string
		resp controllerclient.EnvResponse
		want string
	}{
		{"transport", controllerclient.EnvResponse{Status: controllerclient.EnvReadTransport, Err: errors.New("dial tcp: refused")}, "unreachable"},
		{"unauthenticated", controllerclient.EnvResponse{Status: controllerclient.EnvReadUnauthenticated, HTTPStatus: 403}, "not authenticated"},
		// A document-less 503 reads as unreachable, the same as a dial failure — the exit stays 1.
		{"unavailable", controllerclient.EnvResponse{Status: controllerclient.EnvReadUnavailable, HTTPStatus: 503},
			"kc env describe: controller unreachable: " + cliproblem.Unavailable + "\n"},
		// The controller's own words, not a status code (#478) — and the code only when it sent none.
		{"other", controllerclient.EnvResponse{
			Status: controllerclient.EnvReadOther,
			Problem: controllerclient.Problem{
				Document: true,
				Type:     "not-found",
				Title:    "this environment no longer exists",
				Detail:   "it was deleted; nothing here will come back",
			},
			HTTPStatus: 404,
		}, "kc env describe: this environment no longer exists\nit was deleted; nothing here will come back\n"},
		{"other without a problem document", controllerclient.EnvResponse{Status: controllerclient.EnvReadOther, HTTPStatus: 500},
			"kc env describe: the controller answered 500\n"},
		{"malformed 200", controllerclient.EnvResponse{Status: controllerclient.EnvReadOther, HTTPStatus: 200, Err: errors.New("decode environment: unexpected EOF")},
			"kc env describe: the controller's answer could not be read: decode environment: unexpected EOF\n"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fc := &fakeEnvReadClient{resp: tc.resp}
			var out, errb bytes.Buffer
			d := Deps{EnvId: "env-abc", Client: fc, Out: &out, Err: &errb}
			if code := Run(d, false); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if !strings.Contains(errb.String(), tc.want) {
				t.Errorf("stderr missing %q; got:\n%s", tc.want, errb.String())
			}
			if out.Len() != 0 {
				t.Errorf("a failed self-read must print nothing to stdout; got:\n%s", out.String())
			}
		})
	}
}

// preconditionError requires all THREE preconditions and names each missing piece (never the secret
// value) — the same three-way rule statuscli uses.
func TestPreconditionNamesEachMissingPiece(t *testing.T) {
	if msg := preconditionError(&config.Config{
		Env:             contracts.WorkerEnvConfig{EnvId: "env-abc"},
		ControllerURL:   "http://controller",
		SelfActionToken: "tok",
	}); msg != "" {
		t.Errorf("all preconditions present must yield no LoadErr; got %q", msg)
	}

	msg := preconditionError(&config.Config{})
	for _, want := range []string{"env-id", "KUBECODER_CONTROLLER_URL", "KUBECODER_ENV_TOKEN"} {
		if !strings.Contains(msg, want) {
			t.Errorf("precondition message must name %q; got %q", want, msg)
		}
	}
	if strings.Contains(msg, "tok") {
		t.Errorf("the message must never print the token value; got %q", msg)
	}
}

// sectionBody returns the indented blurb lines rendered under the named `tools & services` section,
// excluding that section's `ports:` line.
func sectionBody(t *testing.T, rundown, name string) []string {
	t.Helper()
	lines := strings.Split(rundown, "\n")
	for i, ln := range lines {
		if ln != "  "+name {
			continue
		}
		var body []string
		for _, next := range lines[i+1:] {
			if !strings.HasPrefix(next, "    ") || strings.HasPrefix(next, "    ports:") {
				break
			}
			body = append(body, next)
		}
		return body
	}
	t.Fatalf("no `tools & services` entry for %q in:\n%s", name, rundown)
	return nil
}

// Card #874: a blurb authored as ONE long line — the shape a `>-` chart scalar produces — folds under
// the section's four-space indent so every RENDERED row fits 80 columns, breaking at word boundaries
// and losing no text. The width is a fixed policy, not a measurement: this writer is a buffer, not a
// terminal, and it folds all the same.
func TestBlurbFoldsLongLinesAt80(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("PostgreSQL 18 runs as a sidecar in this pod. ", 8))
	d, _, out, _ := depsFor(fullEnv(), "", []contracts.InstructionSection{
		{Name: "postgres", Instructions: long},
	})
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	body := sectionBody(t, out.String(), "postgres")
	if len(body) < 2 {
		t.Fatalf("a %d-column blurb must fold; got %q", utf8.RuneCountInString(long), body)
	}
	var pieces []string
	for _, line := range body {
		if n := utf8.RuneCountInString(line); n > 80 {
			t.Errorf("rendered blurb row is %d columns, want <= 80: %q", n, line)
		}
		pieces = append(pieces, strings.TrimPrefix(line, "    "))
	}
	if joined := strings.Join(pieces, " "); joined != long {
		t.Errorf("the fold must preserve the blurb's words in order; got %q", joined)
	}
}

// R1c's one number for authors: a blurb wrapped by hand at 76 in the chart renders byte-identical to
// its source under the deepest indent either command prints at, including a line of exactly 76
// columns. Nothing is re-flowed.
func TestBlurbAlreadyWrappedRendersUnchanged(t *testing.T) {
	exactly76 := strings.Repeat("ab ", 24) + "abcd"
	if utf8.RuneCountInString(exactly76) != 76 {
		t.Fatalf("fixture is %d runes, want 76", utf8.RuneCountInString(exactly76))
	}
	blurb := "Postgres 16, reachable at localhost:5432.\n" + exactly76 + "\nConnect as `postgres`."

	d, _, out, _ := depsFor(fullEnv(), "", []contracts.InstructionSection{
		{Name: "postgres", Instructions: blurb},
	})
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	var want []string
	for _, line := range strings.Split(blurb, "\n") {
		want = append(want, "    "+line)
	}
	if got := sectionBody(t, out.String(), "postgres"); !reflect.DeepEqual(got, want) {
		t.Errorf("a hand-wrapped blurb must render unchanged;\ngot  %q\nwant %q", got, want)
	}
}

// The env-level instructions fold under their own two-space indent, on the same policy as the
// sections.
func TestEnvInstructionsFold(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("this environment builds the backend. ", 8))
	d, _, out, _ := depsFor(fullEnv(), long, nil)
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	var body []string
	lines := strings.Split(out.String(), "\n")
	for i, line := range lines {
		if line != "instructions:" {
			continue
		}
		for _, next := range lines[i+1:] {
			if !strings.HasPrefix(next, "  ") {
				break
			}
			body = append(body, strings.TrimPrefix(next, "  "))
		}
		break
	}
	if len(body) < 2 {
		t.Fatalf("the env-level instructions must fold into several lines; got %q", body)
	}
	for _, line := range body {
		if n := utf8.RuneCountInString("  " + line); n > 80 {
			t.Errorf("rendered env-instructions row is %d columns, want <= 80: %q", n, line)
		}
	}
	if joined := strings.Join(body, " "); joined != long {
		t.Errorf("the fold must preserve the words in order; got %q", joined)
	}
}

// --output=json is untouched by the fold: the blurb is carried as its one authored string, with no
// newline inserted.
func TestJSONBlurbIsUnfolded(t *testing.T) {
	long := strings.TrimSpace(strings.Repeat("PostgreSQL 18 runs as a sidecar in this pod. ", 8))
	d, _, out, _ := depsFor(fullEnv(), long, []contracts.InstructionSection{
		{Name: "postgres", Instructions: long},
	})
	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out.String())
	}
	if view.Instructions != long || len(view.Sections) != 1 || view.Sections[0].Instructions != long {
		t.Errorf("json must carry the authored text unfolded; got %q / %+v", view.Instructions, view.Sections)
	}
}
