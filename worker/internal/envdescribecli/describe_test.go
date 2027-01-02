package envdescribecli

import (
	"bytes"
	"encoding/json"
	"errors"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// fakeEnvReadClient is a scripted Client: it returns a canned EnvResponse and records the env-id it
// received and whether it was called at all; the image-drift read answers drift, counted the same way.
type fakeEnvReadClient struct {
	resp     controllerclient.EnvResponse
	calls    int
	gotEnvId string

	drift      controllerclient.ImageDriftResponse
	driftCalls int
	driftEnvId string
}

func (f *fakeEnvReadClient) SelfRead(envId string) controllerclient.EnvResponse {
	f.calls++
	f.gotEnvId = envId
	return f.resp
}

func (f *fakeEnvReadClient) ImageDrift(envId string) controllerclient.ImageDriftResponse {
	f.driftCalls++
	f.driftEnvId = envId
	return f.drift
}

func strptr(s string) *string { return &s }

func intptr(i int) *int { return &i }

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

// fullEnv is the self-read half of the join used across the render tests: the display name, status,
// a setup sequence that has ended, mode, the readiness of each composed service, the two lifecycle capabilities and the declared repos
// (the primary on a named ref, then a shared extra naming none). It carries no ports, no DNS name, no
// memory limit and no github / fleet-admin / samba leaf — those are compose-time facts the self-read
// no longer even decodes.
func fullEnv() controllerclient.Environment {
	return controllerclient.Environment{
		Name:   strptr("my-env"),
		Status: "running",
		Setup: &controllerclient.SetupStatus{Steps: []controllerclient.SetupStep{
			{Name: "project-setup-DesignAssistant", Status: "succeeded"},
		}},
		Mode: "normal",
		Services: []controllerclient.ServiceStatus{
			{Name: "postgres", State: "ready"},
			{Name: "minio", State: "ready"},
		},
		Capabilities: controllerclient.Capabilities{
			CodeTunnel: controllerclient.TunnelCapability{State: "active", URL: "https://kubecoder.home/tunnel"},
			Sshd:       controllerclient.SshdCapability{State: "running", URL: sshOpenURL},
		},
		Repos: []controllerclient.DeclaredRepo{
			{URL: primaryRepoURL, Dir: "/work/DesignAssistant", Shared: false, Ref: strptr("develop")},
			{URL: sharedRepoURL, Dir: "/work/libs/thing", Shared: true},
		},
	}
}

const (
	primaryRepoURL = "https://github.com/pvginkel/DesignAssistant.git"
	sharedRepoURL  = "https://github.com/netide/Thing.git"
)

// composedPod lays the COMPOSE-TIME half over a Deps: what this pod's own mounted env file carries —
// its host, its DNS name, its memory limit, its three composed capabilities, one application port, and two
// composed service sidecars with the ports each publishes and the memory limit each runs under
// (postgres, matched by an instruction section for its ports; minio, unmatched). A test that needs a
// differently-composed pod overrides
// these on the Deps depsFor hands back.
func composedPod(d *Deps) {
	d.Host = "my-env.home"
	d.DNSName = "my-env.home"
	d.MemoryLimit = "8Gi"
	d.Github = "rw"
	d.FleetAdmin = true
	d.Samba = true
	d.Ports = []contracts.Port{
		{Name: "web", Port: 5000, Type: contracts.PortTypeHttp, Url: strptr("http://my-env.home:5000")},
	}
	d.Services = []contracts.WorkerService{
		{Name: "postgres", MemoryLimit: "1Gi", ExposedPorts: []contracts.ExposedPort{{Port: 5432, Type: contracts.PortTypeTcp}}},
		{Name: "minio", MemoryLimit: "512Mi", ExposedPorts: []contracts.ExposedPort{
			{Port: 9000, Type: contracts.PortTypeHttp, Url: strptr("http://my-env.home:9000")},
		}},
	}
}

// depsFor builds a Deps carrying the whole compose-time half plus the env-level instructions +
// sections, joined against the given self-read.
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
	composedPod(&d)
	return d, fc, &out, &errb
}

// The join renders BOTH halves in one human view: the compose-time facts (the env-level instructions,
// each section's name + verbatim blurb, the section's ports joined from the composed service of the
// same name, the application ports, the host, the memory limit and the three composed
// capabilities) plus the live ones (each service's state, the code-tunnel and sshd states, the
// status).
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
		"5432/tcp",                               // section ports joined from the composed postgres service
		"esp-idf", "ESP-IDF firmware toolchain.", // a tool section with no service ports
		"minio", "ready", // composed service + its live state
		"web", "5000/http", // application port
		"reached at:   my-env.home\n",        // the env file's host
		"rw", "enabled", "active", "running", // capabilities: the env file's github/fleet-admin/samba, the self-read's code-tunnel/sshd
		"running", // status
		"8Gi",     // memory limit
		"  /work/DesignAssistant  " + primaryRepoURL + "  (ref develop)\n", // declared repos (self-read)
		"  /work/libs/thing  " + sharedRepoURL + "  (shared)\n",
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
		Host         string `json:"host"`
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
		Repos []struct {
			URL    string  `json:"url"`
			Dir    string  `json:"dir"`
			Shared bool    `json:"shared"`
			Ref    *string `json:"ref"`
		} `json:"repos"`
	}
	if err := json.Unmarshal([]byte(raw), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, raw)
	}

	if view.EnvId != "env-abc" || view.Status != "running" || view.Mode != "normal" || view.MemoryLimit != "8Gi" || view.Host != "my-env.home" {
		t.Errorf("projected header wrong: %+v", view)
	}
	// A program in another repository reads the name off this key, and its checkout's setup stops
	// without one: it stays the env file's `dnsName`, whatever the env is reached at.
	if view.DNSName != "my-env.home" {
		t.Errorf("projected dnsName = %q, want the env file's name", view.DNSName)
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
	if len(view.Repos) != 2 ||
		view.Repos[0].URL != primaryRepoURL || view.Repos[0].Dir != "/work/DesignAssistant" || view.Repos[0].Shared ||
		view.Repos[0].Ref == nil || *view.Repos[0].Ref != "develop" ||
		view.Repos[1].URL != sharedRepoURL || view.Repos[1].Dir != "/work/libs/thing" || !view.Repos[1].Shared ||
		view.Repos[1].Ref != nil {
		t.Errorf("projected repos wrong: %+v", view.Repos)
	}
	// A repo whose manifest names no ref projects a present null, as the self-read carries it.
	if !strings.Contains(raw, `"ref": null`) {
		t.Errorf("a repo with no ref must project \"ref\": null; got:\n%s", raw)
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
		{"running", controllerclient.SshdCapability{State: "running", URL: sshOpenURL}, "  sshd:            running — " + sshOpenURL + "\n", sshOpenURL},
		{"awaiting identity", controllerclient.SshdCapability{State: "awaiting-identity"}, "  sshd:            awaiting-identity\n", ""},
		{"failed", controllerclient.SshdCapability{State: "failed"}, "  sshd:            failed\n", ""},
		{"disabled", controllerclient.SshdCapability{State: "disabled"}, "  sshd:            disabled\n", ""},
		{"absent from the snapshot", controllerclient.SshdCapability{}, "  sshd:            (none)\n", ""},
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

// Fleet reach renders beside github in BOTH forms, from the pod's OWN env file — the flag the
// controller resolved (the manifest's ask AND the adapter reference its deployment holds) at the
// moment this pod was composed, which is also when the dev container was or was not handed the
// adapter variables. This command is one of the two places the ruling puts the fact in front of the
// agent (slice 213), and a pod composed without reach must read `disabled` here, so the rundown never
// claims reach the pod does not have.
func TestFleetAdminRendersFromThePodsOwnEnvFile(t *testing.T) {
	for _, tc := range []struct {
		name     string
		enabled  bool
		wantLine string
	}{
		{"granted", true, "  fleet-admin:     enabled\n"},
		{"not granted", false, "  fleet-admin:     disabled\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := fullEnv()
			d, _, out, _ := depsFor(env, "", nil)
			d.FleetAdmin = tc.enabled
			if code := Run(d, false); code != 0 {
				t.Fatalf("human exit = %d, want 0", code)
			}
			if !strings.Contains(out.String(), tc.wantLine) {
				t.Errorf("human capabilities block missing %q; got:\n%s", tc.wantLine, out.String())
			}

			d2, _, out2, _ := depsFor(env, "", nil)
			d2.FleetAdmin = tc.enabled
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

// The capacity exemption (slice 246) renders in BOTH forms from the SELF-READ, unlike fleet reach
// beside it: the controller resolves it from config.yaml as it stands now, which is the value its
// admission gate applies, and no pod is composed from it.
func TestCapacityExemptRendersFromTheSelfRead(t *testing.T) {
	for _, tc := range []struct {
		name     string
		enabled  bool
		wantLine string
	}{
		{"exempt", true, "  capacity-exempt: enabled\n"},
		{"not exempt", false, "  capacity-exempt: disabled\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			env := fullEnv()
			env.Capabilities.CapacityExempt = controllerclient.CapacityExemptCapability{Enabled: tc.enabled}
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
					CapacityExempt bool `json:"capacityExempt"`
				} `json:"capabilities"`
			}
			if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
				t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
			}
			if view.Capabilities.CapacityExempt != tc.enabled {
				t.Errorf("projected capacityExempt = %v, want %v", view.Capabilities.CapacityExempt, tc.enabled)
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

// emptyPod strips the compose-time half back to a pod composed with no ports, no services, no host, no
// DNS name, no memory limit and none of the three capabilities — a stopped env's, and a recovery env's
// floor, whose constant manifest composes `github: none` (podcomposer.recovery_manifest).
func emptyPod(d *Deps) {
	d.Host = ""
	d.DNSName = ""
	d.MemoryLimit = ""
	d.Ports = nil
	d.Services = nil
	d.Github = "none"
	d.FleetAdmin = false
	d.Samba = false
}

// Card #890: every compose-time fact the rundown prints is the RUNNING pod's, read from the mounted
// env file — the application ports, the composed services with the ports each publishes, the memory
// limit, the host, the DNS name and the github / fleet-admin / samba capabilities. A `.kubecoder/config.yaml`
// edit awaiting a restart cannot reach any of them, and the self-read cannot contradict them either:
// its tolerant decode carries none of these fields at all, so this test's fixture is the only place
// they can come from.
func TestComposeTimeFactsComeFromThePodsOwnEnvFile(t *testing.T) {
	composed := func(d *Deps) {
		d.Host = "192.0.2.37"
		d.DNSName = "composed.home"
		d.MemoryLimit = "12Gi"
		d.Github = "none"
		d.FleetAdmin = false
		d.Samba = false
		d.Ports = []contracts.Port{
			{Name: "api", Port: 8080, Type: contracts.PortTypeHttp, Url: strptr("http://composed.home:8080")},
			{Name: "wire", Port: 6000, Type: contracts.PortTypeTcp},
		}
		d.Services = []contracts.WorkerService{
			{Name: "postgres", ExposedPorts: []contracts.ExposedPort{{Port: 5432, Type: contracts.PortTypeTcp}}},
		}
	}

	d, _, out, _ := depsFor(fullEnv(), "", nil)
	composed(&d)

	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	human := out.String()
	for _, want := range []string{
		"reached at:   192.0.2.37\n",
		"memory limit: 12Gi\n",
		"  api  8080/http  http://composed.home:8080\n",
		"  wire  6000/tcp\n", // an L4 port carries no URL in the env file and prints none
		"  postgres (ready)\n",
		"    ports: 5432/tcp\n",
		"  github:          none\n",
		"  fleet-admin:     disabled\n",
		"  samba:           disabled\n",
	} {
		if !strings.Contains(human, want) {
			t.Errorf("human rundown missing %q; got:\n%s", want, human)
		}
	}

	d2, _, out2, _ := depsFor(fullEnv(), "", nil)
	composed(&d2)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	if deref(view.Host) != "192.0.2.37" || deref(view.DNSName) != "composed.home" || view.MemoryLimit != "12Gi" {
		t.Errorf("projected host/dnsName/memoryLimit = %q/%q/%q, want the env file's",
			deref(view.Host), deref(view.DNSName), view.MemoryLimit)
	}
	if len(view.Ports) != 2 || view.Ports[0].Name != "api" || view.Ports[0].URL != "http://composed.home:8080" ||
		view.Ports[1].Name != "wire" || view.Ports[1].URL != "" {
		t.Errorf("projected ports = %+v, want the env file's two", view.Ports)
	}
	if view.Capabilities.Github != "none" || view.Capabilities.FleetAdmin || view.Capabilities.Samba {
		t.Errorf("projected compose-time capabilities = %+v, want the env file's none/false/false", view.Capabilities)
	}
	// The live half of the same block still comes from the self-read, so the join is a join and not a
	// wholesale move.
	if view.Capabilities.CodeTunnel.State != "active" || view.Capabilities.Sshd.State != "running" {
		t.Errorf("projected live capabilities = %+v, want the self-read's", view.Capabilities)
	}
}

// The composed list is the POD's and only the readiness on it is the controller's: a service the env
// file carries that the self-read does not name still renders (with no state to report), and a
// service only the self-read names is not this pod's and is rendered nowhere.
func TestServiceListIsComposedAndOnlyItsStateIsLive(t *testing.T) {
	env := fullEnv()
	env.Services = []controllerclient.ServiceStatus{
		{Name: "postgres", State: "ready"},
		{Name: "redis", State: "ready"}, // named by the controller's re-read of config.yaml, not composed here
	}
	d, _, out, _ := depsFor(env, "", nil)
	d.Services = []contracts.WorkerService{
		{Name: "postgres", ExposedPorts: []contracts.ExposedPort{{Port: 5432, Type: contracts.PortTypeTcp}}},
		{Name: "minio"}, // composed, but the self-read has nothing live to say about it
	}

	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	if !strings.Contains(s, "  postgres (ready)\n") {
		t.Errorf("a composed service must carry the self-read's state; got:\n%s", s)
	}
	if !strings.Contains(s, "  minio ((none))\n") {
		t.Errorf("a composed service the self-read does not name must still render; got:\n%s", s)
	}
	if strings.Contains(s, "redis") {
		t.Errorf("a service only the self-read names is not this pod's and must not render; got:\n%s", s)
	}

	// The same holds for a termination: the self-read's `redis` one reaches no entry, and the composed
	// service it does not name carries none.
	env.Services[1].LastTermination = &controllerclient.ServiceTermination{Reason: strptr("OOMKilled")}
	d2, _, out2, _ := depsFor(env, "", nil)
	d2.Services = d.Services
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	if len(view.Services) != 2 || view.Services[0].LastTermination != nil || view.Services[1].LastTermination != nil {
		t.Errorf("no composed service terminated; got %+v", view.Services)
	}
}

// Slice 253 (R3): each `services[]` entry of `--output=json` carries the memory limit the service was
// composed with, off the env file, and its container's last termination, off the self-read: an object
// with `reason`, `exitCode` and `finishedAt` for a container that terminated, an explicit null for one
// that has not. `finishedAt` is the controller's instant, unaltered, and it parses as RFC 3339 — which
// is what lets a reader order it against another moment. The state beside it stays the readiness.
func TestServicesCarryTheirMemoryLimitAndLastTerminationInJSON(t *testing.T) {
	env := fullEnv()
	env.Services = []controllerclient.ServiceStatus{
		{Name: "postgres", State: "ready", LastTermination: &controllerclient.ServiceTermination{
			Reason: strptr("OOMKilled"), ExitCode: intptr(137), FinishedAt: strptr("2026-11-12T08:15:30Z"),
		}},
		{Name: "minio", State: "ready"},
	}
	d, _, out, _ := depsFor(env, "", nil)

	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var view struct {
		Services []map[string]json.RawMessage `json:"services"`
	}
	if err := json.Unmarshal(out.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out.String())
	}
	if len(view.Services) != 2 {
		t.Fatalf("services = %d entries, want 2:\n%s", len(view.Services), out.String())
	}
	wantKeys := []string{"lastTermination", "memoryLimit", "name", "ports", "state"}
	for _, s := range view.Services {
		keys := make([]string, 0, len(s))
		for k := range s {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		if !reflect.DeepEqual(keys, wantKeys) {
			t.Errorf("service entry keys = %v, want %v", keys, wantKeys)
		}
	}

	postgres, minio := view.Services[0], view.Services[1]
	if string(postgres["memoryLimit"]) != `"1Gi"` || string(minio["memoryLimit"]) != `"512Mi"` {
		t.Errorf("memoryLimit = %s / %s, want the env file's 1Gi / 512Mi", postgres["memoryLimit"], minio["memoryLimit"])
	}
	if string(postgres["state"]) != `"ready"` {
		t.Errorf("state = %s, want the self-read's readiness beside the termination", postgres["state"])
	}
	if string(minio["lastTermination"]) != "null" {
		t.Errorf("a service that has not terminated must carry an explicit null; got %s", minio["lastTermination"])
	}
	var killed struct {
		Reason     string `json:"reason"`
		ExitCode   int    `json:"exitCode"`
		FinishedAt string `json:"finishedAt"`
	}
	if err := json.Unmarshal(postgres["lastTermination"], &killed); err != nil {
		t.Fatalf("lastTermination is not an object: %v\n%s", err, postgres["lastTermination"])
	}
	if killed.Reason != "OOMKilled" || killed.ExitCode != 137 || killed.FinishedAt != "2026-11-12T08:15:30Z" {
		t.Errorf("lastTermination = %+v, want OOMKilled / 137 / 2026-11-12T08:15:30Z", killed)
	}
	finished, err := time.Parse(time.RFC3339, killed.FinishedAt)
	if err != nil {
		t.Fatalf("finishedAt %q is not an RFC 3339 instant: %v", killed.FinishedAt, err)
	}
	gateStarted := time.Date(2026, 11, 12, 8, 0, 0, 0, time.UTC)
	if !finished.After(gateStarted) {
		t.Errorf("finishedAt %v must order after %v", finished, gateStarted)
	}
}

// What the pod left out of a termination stays null in `--output=json` — no reason, exit code or
// time is invented on the way through.
func TestATerminationThePodGaveNoDetailForCarriesNullsInJSON(t *testing.T) {
	env := fullEnv()
	env.Services = []controllerclient.ServiceStatus{
		{Name: "postgres", State: "ready", LastTermination: &controllerclient.ServiceTermination{}},
	}
	d, _, out, _ := depsFor(env, "", nil)

	if code := Run(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out.String())
	}
	got := view.Services[0].LastTermination
	if got == nil || got.Reason != nil || got.ExitCode != nil || got.FinishedAt != nil {
		t.Errorf("lastTermination = %+v, want an object of three nulls", got)
	}
	if !strings.Contains(out.String(), `"reason": null`) || !strings.Contains(out.String(), `"exitCode": null`) ||
		!strings.Contains(out.String(), `"finishedAt": null`) {
		t.Errorf("each absent part must be an explicit null; got:\n%s", out.String())
	}
}

// The human rundown shows every service's memory limit, and its last termination only when there is
// one, as the parts the pod reported.
func TestHumanRundownShowsAServicesLimitAndItsTerminationOnlyWhenThereIsOne(t *testing.T) {
	env := fullEnv()
	env.Services = []controllerclient.ServiceStatus{
		{Name: "postgres", State: "ready", LastTermination: &controllerclient.ServiceTermination{
			Reason: strptr("OOMKilled"), ExitCode: intptr(137), FinishedAt: strptr("2026-11-12T08:15:30Z"),
		}},
		{Name: "minio", State: "ready"},
	}
	d, _, out, _ := depsFor(env, "", nil)

	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	wantServices := "services:\n" +
		"  postgres (ready)\n" +
		"    memory limit: 1Gi\n" +
		"    last termination: OOMKilled, exit code 137, finished 2026-11-12T08:15:30Z\n" +
		"    ports: 5432/tcp\n" +
		"  minio (ready)\n" +
		"    memory limit: 512Mi\n" +
		"    ports: 9000/http http://my-env.home:9000\n"
	if !strings.Contains(s, wantServices) {
		t.Errorf("services section wrong; want:\n%s\ngot:\n%s", wantServices, s)
	}
	if strings.Count(s, "last termination:") != 1 {
		t.Errorf("only the terminated service carries a termination line; got:\n%s", s)
	}
}

// A termination line carries only the parts the pod reported, in a fixed order, and `(none)` when it
// reported none.
func TestTerminationLineRendersOnlyWhatThePodReported(t *testing.T) {
	for _, tc := range []struct {
		name string
		in   terminationView
		want string
	}{
		{"all three", terminationView{Reason: strptr("Error"), ExitCode: intptr(1), FinishedAt: strptr("2026-11-12T08:15:30Z")}, "Error, exit code 1, finished 2026-11-12T08:15:30Z"},
		{"a clean exit", terminationView{Reason: strptr("Completed"), ExitCode: intptr(0)}, "Completed, exit code 0"},
		{"no reason", terminationView{ExitCode: intptr(143), FinishedAt: strptr("2026-11-12T08:15:30Z")}, "exit code 143, finished 2026-11-12T08:15:30Z"},
		{"nothing", terminationView{}, "(none)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := terminationLine(tc.in); got != tc.want {
				t.Errorf("terminationLine = %q, want %q", got, tc.want)
			}
		})
	}
}

// Card #890: the rundown NAMES the image builder under `tools & services` where the pod carries one —
// before this it named it nowhere and a session concluded the builder was absent. The flag is the
// mounted env file's, and it rides `--output=json` as a flag rather than as a blurb.
func TestImageBuilderIsNamedWhereThePodCarriesOne(t *testing.T) {
	sections := []contracts.InstructionSection{{Name: "postgres", Instructions: "Postgres 16."}}

	d, _, out, _ := depsFor(fullEnv(), "", sections)
	d.ImageBuilder = true
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	s := out.String()
	if !strings.Contains(s, "\n  image-builder\n") {
		t.Errorf("the builder must be named under tools & services; got:\n%s", s)
	}
	if !strings.Contains(s, "kaniko") {
		t.Errorf("the builder entry must name the command that drives it; got:\n%s", s)
	}
	for _, line := range sectionBody(t, s, "image-builder") {
		if n := utf8.RuneCountInString(line); n > 80 {
			t.Errorf("the builder blurb renders a %d-column row, want <= 80: %q", n, line)
		}
	}

	d2, _, out2, _ := depsFor(fullEnv(), "", sections)
	d2.ImageBuilder = true
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	if !view.ImageBuilder {
		t.Errorf("--output=json must carry imageBuilder; got:\n%s", out2.String())
	}
	if len(view.Sections) != 1 {
		t.Errorf("the builder must not be projected as an operator blurb; sections = %+v", view.Sections)
	}
}

// An env with no builder names it nowhere, and a builder that is the section block's ONLY entry keeps
// that block off `(none)`.
func TestImageBuilderAbsentAndSoleEntry(t *testing.T) {
	d, _, out, _ := depsFor(fullEnv(), "", []contracts.InstructionSection{{Name: "postgres", Instructions: "Postgres 16."}})
	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if strings.Contains(out.String(), "image-builder") || strings.Contains(out.String(), "kaniko") {
		t.Errorf("an env with no builder must name it nowhere; got:\n%s", out.String())
	}

	d2, _, out2, _ := depsFor(fullEnv(), "", nil)
	d2.ImageBuilder = true
	if code := Run(d2, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if strings.Contains(out2.String(), "tools & services:\n  (none)") {
		t.Errorf("a builder-only section block must not read (none); got:\n%s", out2.String())
	}
}

// An env with no instructions and empty services/ports/issues renders empty sections, not errors:
// human prints `(none)`, JSON emits `[]` (non-nil slices), exit 0.
func TestEmptyFieldsRenderEmptyNotError(t *testing.T) {
	empty := controllerclient.Environment{Name: nil, Status: "stopped", Mode: "normal"}
	d, _, out, _ := depsFor(empty, "", nil)
	emptyPod(&d)
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	if !strings.Contains(out.String(), "(none)") {
		t.Errorf("empty sections must render (none); got:\n%s", out.String())
	}
	if !strings.Contains(out.String(), "issues:\n  (none)") {
		t.Errorf("an empty issues channel must render its own (none); got:\n%s", out.String())
	}
	if !strings.Contains(out.String(), "repos:\n  (none)") {
		t.Errorf("an empty repo list must render its own (none); got:\n%s", out.String())
	}
	// A null display name falls back to the env-id on the header.
	if !strings.Contains(out.String(), "env-abc") {
		t.Errorf("a null name must fall back to the env-id; got:\n%s", out.String())
	}

	d2, _, out2, _ := depsFor(empty, "", nil)
	emptyPod(&d2)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	if !strings.Contains(out2.String(), `"sections": []`) || !strings.Contains(out2.String(), `"services": []`) ||
		!strings.Contains(out2.String(), `"ports": []`) || !strings.Contains(out2.String(), `"issues": []`) ||
		!strings.Contains(out2.String(), `"repos": []`) {
		t.Errorf("empty projected slices must render []; got:\n%s", out2.String())
	}
}

// A recovery env (D205): the rundown names the mode in its header, carries the controller's refusal
// through the issues channel (D165) — severity, title, detail verbatim, in both views — reports the
// floor's constant `github: none` grant, which the floor pod's own env file carries, and lists the
// primary repo alone, which is all the controller's record names for it.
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
		Repos: []controllerclient.DeclaredRepo{{URL: primaryRepoURL, Dir: "/work/DesignAssistant"}},
	}

	d, _, out, _ := depsFor(recovery, "", nil)
	emptyPod(&d)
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
		"  github:          none\n",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("human view missing %q; got:\n%s", want, s)
		}
	}
	if want := "repos:\n  /work/DesignAssistant  " + primaryRepoURL + "\n"; !strings.HasSuffix(s, want) {
		t.Errorf("human view must end on the primary repo alone %q; got:\n%s", want, s)
	}

	d2, _, out2, _ := depsFor(recovery, "", nil)
	emptyPod(&d2)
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
		Repos []struct {
			Dir string `json:"dir"`
		} `json:"repos"`
	}
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	if len(view.Repos) != 1 || view.Repos[0].Dir != "/work/DesignAssistant" {
		t.Errorf("projected repos = %+v, want the primary alone", view.Repos)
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

// The repo list is the self-read's, entry for entry and in its order, in both forms: each repo's
// absolute checkout dir and URL, `shared` and a ref where the manifest names one. It is config.yaml as
// the controller reads it now, so it can name a repo the pod was never composed with — nothing in the
// pod's own env file is consulted for it.
func TestReposAreTheSelfReadsDeclaredList(t *testing.T) {
	env := fullEnv()
	env.Repos = []controllerclient.DeclaredRepo{
		{URL: primaryRepoURL, Dir: "/work/DesignAssistant"},
		{URL: sharedRepoURL, Dir: "/work/libs/thing", Shared: true, Ref: strptr("main")},
		{URL: "https://github.com/pvginkel/Added.git", Dir: "/work/lib/vendor"}, // added to config.yaml since the pod started
	}

	d, _, out, _ := depsFor(env, "", nil)
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	want := "repos:\n" +
		"  /work/DesignAssistant  " + primaryRepoURL + "\n" +
		"  /work/libs/thing  " + sharedRepoURL + "  (shared, ref main)\n" +
		"  /work/lib/vendor  https://github.com/pvginkel/Added.git\n"
	if !strings.HasSuffix(out.String(), want) {
		t.Errorf("human repos block wrong; want suffix:\n%s\ngot:\n%s", want, out.String())
	}

	d2, _, out2, _ := depsFor(env, "", nil)
	if code := Run(d2, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	var view describeView
	if err := json.Unmarshal(out2.Bytes(), &view); err != nil {
		t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out2.String())
	}
	wantRepos := []repoView{
		{URL: primaryRepoURL, Dir: "/work/DesignAssistant"},
		{URL: sharedRepoURL, Dir: "/work/libs/thing", Shared: true, Ref: strptr("main")},
		{URL: "https://github.com/pvginkel/Added.git", Dir: "/work/lib/vendor"},
	}
	if !reflect.DeepEqual(view.Repos, wantRepos) {
		t.Errorf("projected repos = %+v, want %+v", view.Repos, wantRepos)
	}
}

// A config.yaml that has changed since the pod started is warned about with the generic restart
// line, directly above the issues channel, and in the human rundown only: --output=json carries no
// trace of it. An unchanged file prints no warning.
func TestConfigChangedWarnsAboveIssuesInHumanOnly(t *testing.T) {
	d, _, out, _ := depsFor(fullEnv(), "", nil)
	d.ConfigChanged = true
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	want := "\n" + confighash.Warning + "\n\nissues:\n"
	if !strings.Contains(out.String(), want) {
		t.Errorf("rundown missing the warning above issues:; got:\n%s", out.String())
	}

	dj, _, outj, _ := depsFor(fullEnv(), "", nil)
	dj.ConfigChanged = true
	if code := Run(dj, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	if strings.Contains(outj.String(), "config.yaml") || strings.Contains(outj.String(), "onfigChanged") {
		t.Errorf("--output=json must not carry the config.yaml warning; got:\n%s", outj.String())
	}

	du, _, outu, _ := depsFor(fullEnv(), "", nil)
	if code := Run(du, false); code != 0 {
		t.Fatalf("unchanged exit = %d, want 0", code)
	}
	if strings.Contains(outu.String(), confighash.Warning) {
		t.Errorf("an unchanged config.yaml must print no warning; got:\n%s", outu.String())
	}
}

// Each image the image-drift read names gets one restart line, under the config.yaml warning and
// above the issues channel, in the human rundown only: --output=json neither asks for the drift nor
// carries it. A container's line names the container; the image volume's is worded for a volume and
// names it by what KubeCoder composes, the deployment's local-home image mounted at .local.
func TestStaleImagesWarnOneLinePerImageAboveIssuesInHumanOnly(t *testing.T) {
	stale := []controllerclient.ComposedImage{
		{Kind: controllerclient.ImageCarrierContainer, Name: "aac-tools", Image: "registry:5000/aac-tools:latest"},
		{Kind: controllerclient.ImageCarrierContainer, Name: "iac", Image: "registry:5000/kube-coder-iac-toolchain:latest"},
		{Kind: controllerclient.ImageCarrierImageVolume, Name: "home-local", Image: "registry:5000/kube-coder-dev-local-home:latest"},
	}
	d, fc, out, _ := depsFor(fullEnv(), "", nil)
	d.ConfigChanged = true
	fc.drift = controllerclient.ImageDriftResponse{OK: true, Stale: stale}
	if code := Run(d, false); code != 0 {
		t.Fatalf("human exit = %d, want 0", code)
	}
	if fc.driftCalls != 1 || fc.driftEnvId != "env-abc" {
		t.Errorf("image drift asked %d time(s) for %q, want once for env-abc", fc.driftCalls, fc.driftEnvId)
	}
	want := "\n" + confighash.Warning + "\n\n" +
		"The aac-tools container runs an older image than registry:5000/aac-tools:latest now resolves to. Run kc env restart to pick it up.\n" +
		"The iac container runs an older image than registry:5000/kube-coder-iac-toolchain:latest now resolves to. Run kc env restart to pick it up.\n" +
		"The home-local image volume, the deployment's local-home image mounted at .local, holds an older image than registry:5000/kube-coder-dev-local-home:latest now resolves to. Run kc env restart to pick it up.\n" +
		"\nissues:\n"
	if !strings.Contains(out.String(), want) {
		t.Errorf("rundown missing the stale-image lines above issues:; got:\n%s", out.String())
	}

	dj, fcj, outj, _ := depsFor(fullEnv(), "", nil)
	fcj.drift = controllerclient.ImageDriftResponse{OK: true, Stale: stale}
	if code := Run(dj, true); code != 0 {
		t.Fatalf("json exit = %d, want 0", code)
	}
	if fcj.driftCalls != 0 {
		t.Errorf("--output=json asked for the image drift %d time(s), want never", fcj.driftCalls)
	}
	if strings.Contains(outj.String(), "aac-tools") {
		t.Errorf("--output=json must not carry the stale images; got:\n%s", outj.String())
	}
}

// A drift read that did not answer — an unreachable or slow registry is the controller's to absorb,
// but a 404 from an older controller, a fault or no answer at all reach describe as not OK — prints
// nothing about images, and describe still renders and exits 0. So does an answer naming nothing.
func TestNoImageDriftAnswerPrintsNothingAndStillSucceeds(t *testing.T) {
	for name, drift := range map[string]controllerclient.ImageDriftResponse{
		"not ok":     {},
		"none stale": {OK: true},
	} {
		t.Run(name, func(t *testing.T) {
			d, fc, out, _ := depsFor(fullEnv(), "", nil)
			fc.drift = drift
			if code := Run(d, false); code != 0 {
				t.Fatalf("exit = %d, want 0", code)
			}
			if strings.Contains(out.String(), "older image") {
				t.Errorf("no stale image must print no warning; got:\n%s", out.String())
			}
			if !strings.Contains(out.String(), "reached at:   my-env.home\n\nissues:\n") {
				t.Errorf("issues: must follow the header directly; got:\n%s", out.String())
			}
		})
	}
}

// A self-read that failed ends describe before the drift read is ever asked.
func TestFailedSelfReadNeverAsksForImageDrift(t *testing.T) {
	d, fc, _, _ := depsFor(fullEnv(), "", nil)
	fc.resp = controllerclient.EnvResponse{Status: controllerclient.EnvReadTransport, Err: errors.New("dial refused")}
	if code := Run(d, false); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if fc.driftCalls != 0 {
		t.Errorf("image drift asked %d time(s) after a failed self-read, want never", fc.driftCalls)
	}
}

// statusLine returns the value on the human rundown's `status:` line.
func statusLine(t *testing.T, rundown string) string {
	t.Helper()
	for _, line := range strings.Split(rundown, "\n") {
		if rest, ok := strings.CutPrefix(line, "status:"); ok {
			return strings.TrimSpace(rest)
		}
	}
	t.Fatalf("rundown has no status line; got:\n%s", rundown)
	return ""
}

// The setup state rides beside the status (KC-190). The JSON keeps `status: running` and carries
// the state as `setup`; the human status line says it in words. Setup reads running for as long as
// the self-read's setupRunning is true, a step that already failed included, and names the running
// step, or none between two steps. An env the worker has not reported for reads `not-reported`,
// which is neither `done` in the JSON nor a plain `running` on the line. A status other than
// `running` prints alone.
func TestSetupStateRidesBesideTheStatus(t *testing.T) {
	step := func(name, status string) controllerclient.SetupStep {
		return controllerclient.SetupStep{Name: name, Status: status}
	}
	blob := func(steps ...controllerclient.SetupStep) *controllerclient.SetupStatus {
		return &controllerclient.SetupStatus{Steps: steps}
	}
	cases := []struct {
		name       string
		status     string
		running    bool
		setup      *controllerclient.SetupStatus
		wantSetup  string
		wantStatus string
	}{
		{"a step is running", "running", true, blob(step("project-setup-KubeCoder", "running")),
			"running", "running, setting up: project-setup-KubeCoder"},
		{"between two steps", "running", true, blob(step("apt-install", "succeeded")),
			"running", "running, setting up"},
		{"a failed step while later steps still run", "running", true, blob(step("apt-install", "failed"), step("setup-1", "running")),
			"running", "running, setting up: setup-1"},
		{"ended", "running", false, blob(step("setup-1", "succeeded")),
			"done", "running"},
		{"ended with a failed step", "running", false, blob(step("apt-install", "failed"), step("setup-1", "succeeded")),
			"failed", "running, setup failed"},
		{"not reported yet", "running", false, nil,
			"not-reported", "running, setup not reported yet"},
		{"a status other than running", "stopping", true, blob(step("setup-1", "running")),
			"running", "stopping"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			env := fullEnv()
			env.Status, env.SetupRunning, env.Setup = tc.status, tc.running, tc.setup

			d, _, out, _ := depsFor(env, "", nil)
			if code := Run(d, true); code != 0 {
				t.Fatalf("json exit = %d, want 0", code)
			}
			var view struct {
				Status *string `json:"status"`
				Setup  *string `json:"setup"`
			}
			if err := json.Unmarshal(out.Bytes(), &view); err != nil {
				t.Fatalf("--output=json is not valid JSON: %v\n%s", err, out.String())
			}
			if view.Status == nil || *view.Status != tc.status {
				t.Errorf("json status = %v, want %q", view.Status, tc.status)
			}
			if view.Setup == nil || *view.Setup != tc.wantSetup {
				t.Errorf("json setup = %v, want %q", view.Setup, tc.wantSetup)
			}

			d, _, out, _ = depsFor(env, "", nil)
			if code := Run(d, false); code != 0 {
				t.Fatalf("human exit = %d, want 0", code)
			}
			if got := statusLine(t, out.String()); got != tc.wantStatus {
				t.Errorf("status line = %q, want %q", got, tc.wantStatus)
			}
		})
	}
}
