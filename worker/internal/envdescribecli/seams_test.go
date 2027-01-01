package envdescribecli

import (
	"bytes"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// seamEnvJSON is a mounted env.json shaped like the one the composer writes. Its values are chosen so
// that no field can stand in for another: the DNS name and the memory limit are not interchangeable,
// every port number is distinct, and the three composed capabilities are all set while the scripted
// self-read below carries none of them.
const seamEnvJSON = `{
  "envId": "seam-env",
  "cwd": "KubeCoder",
  "github": {"level": "rw"},
  "dnsName": "seam-env.home",
  "memoryLimit": "12Gi",
  "imageBuilder": true,
  "fleetAdmin": true,
  "samba": true,
  "preamble": {"instructions": "The seam env builds the worker."},
  "instructionSections": [{"name": "redis", "instructions": "Redis 7. Login with dev/dev123."}],
  "ports": [{"name": "api", "port": 8080, "type": "http", "url": "http://seam-env.home:8080"}],
  "services": [{"name": "redis", "exposedPorts": [{"port": 6379, "type": "tcp"}], "memoryLimit": "256Mi"}]
}`

// newDepsFromEnvJSON writes body to a temp env.json and points the process environment at it
// (KUBECODER_ENV_JSON overrides the mounted path, config.go), with both pod-env preconditions
// satisfied, so NewDeps resolves against that file.
func newDepsFromEnvJSON(t *testing.T, body string) Deps {
	t.Helper()
	path := filepath.Join(t.TempDir(), "env.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatalf("write env.json: %v", err)
	}
	t.Setenv("KUBECODER_ENV_JSON", path)
	t.Setenv("KUBECODER_CONTROLLER_URL", "http://kubecoder-controller:8080")
	t.Setenv("KUBECODER_ENV_TOKEN", "seam-env.secret")
	return NewDeps()
}

// NewDeps is the only place the compose-time half is SOURCED, and Deps is the render's test boundary —
// so this is the one test that binds the mounted file to the fields every other test injects by hand.
func TestNewDepsSourcesTheComposeTimeHalfFromTheMountedEnvFile(t *testing.T) {
	d := newDepsFromEnvJSON(t, seamEnvJSON)

	if d.LoadErr != "" {
		t.Fatalf("LoadErr = %q, want none — the preconditions hold", d.LoadErr)
	}
	if d.Client == nil {
		t.Error("Client is nil; the self-read must be wired when the preconditions hold")
	}
	if d.EnvId != "seam-env" {
		t.Errorf("EnvId = %q, want seam-env", d.EnvId)
	}
	if d.DNSName != "seam-env.home" {
		t.Errorf("DNSName = %q, want seam-env.home (the env file's dnsName)", d.DNSName)
	}
	if d.MemoryLimit != "12Gi" {
		t.Errorf("MemoryLimit = %q, want 12Gi (the env file's memoryLimit)", d.MemoryLimit)
	}
	if !d.ImageBuilder {
		t.Error("ImageBuilder = false, want true — the env file's imageBuilder flag")
	}
	if d.Github != "rw" || !d.FleetAdmin || !d.Samba {
		t.Errorf("Github/FleetAdmin/Samba = %q/%v/%v, want rw/true/true (the env file's composed capabilities)",
			d.Github, d.FleetAdmin, d.Samba)
	}
	if d.Instructions != "The seam env builds the worker." {
		t.Errorf("Instructions = %q, want the preamble's blurb", d.Instructions)
	}

	wantSections := []contracts.InstructionSection{{Name: "redis", Instructions: "Redis 7. Login with dev/dev123."}}
	if !reflect.DeepEqual(d.InstructionSections, wantSections) {
		t.Errorf("InstructionSections = %#v, want %#v", d.InstructionSections, wantSections)
	}
	wantPorts := []contracts.Port{
		{Name: "api", Port: 8080, Type: contracts.PortTypeHttp, Url: strptr("http://seam-env.home:8080")},
	}
	if !reflect.DeepEqual(d.Ports, wantPorts) {
		t.Errorf("Ports = %#v, want %#v", d.Ports, wantPorts)
	}
	wantServices := []contracts.WorkerService{
		{Name: "redis", ExposedPorts: []contracts.ExposedPort{{Port: 6379, Type: contracts.PortTypeTcp}}, MemoryLimit: "256Mi"},
	}
	if !reflect.DeepEqual(d.Services, wantServices) {
		t.Errorf("Services = %#v, want %#v", d.Services, wantServices)
	}
}

// The whole path, file to rendered row: the same env.json driven through Run against a scripted
// self-read puts each compose-time fact on the line an in-pod agent reads. The live half supplies only
// the service's state.
func TestTheMountedEnvFileReachesTheRenderedRundown(t *testing.T) {
	d := newDepsFromEnvJSON(t, seamEnvJSON)
	env := fullEnv()
	env.Services = []controllerclient.ServiceStatus{{Name: "redis", State: "ready"}}
	var out, errb bytes.Buffer
	d.Client = &fakeEnvReadClient{resp: controllerclient.EnvResponse{Status: controllerclient.EnvReadOK, Env: env}}
	d.Out, d.Err = &out, &errb

	if code := Run(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0; stderr: %s", code, errb.String())
	}
	s := out.String()
	for _, want := range []string{
		"memory limit: 12Gi\n",
		"dns name:     seam-env.home\n",
		"  redis (ready)\n",
		"    memory limit: 256Mi\n",
		"    ports: 6379/tcp\n",
		"  api  8080/http  http://seam-env.home:8080\n",
		"  " + imageBuilderName + "\n",
		"  github:          rw\n",
		"  fleet-admin:     enabled\n",
		"  samba:           enabled\n",
	} {
		if !strings.Contains(s, want) {
			t.Errorf("rundown missing %q; got:\n%s", want, s)
		}
	}
}

// A config.Load failure is RECORDED rather than fatal at construction: LoadErr carries it and Client
// stays nil, so nothing is dialed and Run maps it to exit 1.
func TestNewDepsRecordsALoadFailureAndWiresNoClient(t *testing.T) {
	t.Setenv("KUBECODER_ENV_JSON", filepath.Join(t.TempDir(), "absent.json"))
	t.Setenv("KUBECODER_CONTROLLER_URL", "http://kubecoder-controller:8080")
	t.Setenv("KUBECODER_ENV_TOKEN", "seam-env.secret")

	d := NewDeps()
	if !strings.Contains(d.LoadErr, "cannot load env config") {
		t.Errorf("LoadErr = %q, want the config.Load failure", d.LoadErr)
	}
	if d.Client != nil {
		t.Error("Client is wired after a load failure; nothing may be dialed on that path")
	}
}
