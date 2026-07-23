package statuscli

import (
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// probeTimeout bounds the loopback /healthz probe: the daemon is same-pod, so a slow answer is
// itself a failure signal rather than something to wait out.
const probeTimeout = 5 * time.Second

// NewDeps performs the FALLIBLE resolution and RECORDS failure rather than exiting: it loads the
// config and checks the THREE preconditions `kc status` needs (env-id, KUBECODER_CONTROLLER_URL,
// KUBECODER_ENV_TOKEN). On a config.Load error, or when any is empty, it sets Deps.LoadErr and leaves
// Client nil (nothing is dialed). On success it builds the loopback probe (over cfg.ControlPort) and
// the authenticated self-read client, and wires os.Stdout/os.Stderr. Mirrors synccli.NewDeps.
func NewDeps() Deps {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return Deps{
			Out:     os.Stdout,
			Err:     os.Stderr,
			LoadErr: fmt.Sprintf("cannot load env config: %v", err),
		}
	}

	if msg := preconditionError(cfg); msg != "" {
		return Deps{Out: os.Stdout, Err: os.Stderr, LoadErr: msg}
	}

	return Deps{
		EnvId:       cfg.Env.EnvId,
		WorkerProbe: probeWorker(cfg.ControlPort),
		Client:      controllerclient.New(cfg.ControllerURL, cfg.SelfActionToken),
		Out:         os.Stdout,
		Err:         os.Stderr,
	}
}

// preconditionError names the missing piece(s) so a broken/outdated pod is diagnosable from the CLI
// output alone (the secret value is never printed). Empty string means "preconditions OK". It is a
// pure function of the config so the precondition rule is unit-testable without the process
// environment.
func preconditionError(cfg *config.Config) string {
	var missing []string
	if cfg.Env.EnvId == "" {
		missing = append(missing, "env-id (from the mounted env config)")
	}
	if cfg.ControllerURL == "" {
		missing = append(missing, "KUBECODER_CONTROLLER_URL")
	}
	if cfg.SelfActionToken == "" {
		missing = append(missing, "KUBECODER_ENV_TOKEN")
	}
	if len(missing) == 0 {
		return ""
	}
	return fmt.Sprintf("kc status is not configured for this pod: %s unset (broken or outdated pod)", strings.Join(missing, ", "))
}

// probeWorker builds the loopback daemon-health probe: ONE GET of the surface-③ unauthenticated
// /healthz over 127.0.0.1:{ControlPort}, no token. The three listeners are one process, so one
// answering proves the daemon up (R3 — one probe, not a sweep). A dial failure or a non-200 is
// returned as an error the caller renders on the worker line.
func probeWorker(port int) func() error {
	return func() error {
		c := &http.Client{Timeout: probeTimeout}
		resp, err := c.Get(fmt.Sprintf("http://127.0.0.1:%d/healthz", port))
		if err != nil {
			return err
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return fmt.Errorf("healthz returned HTTP %d", resp.StatusCode)
		}
		return nil
	}
}
