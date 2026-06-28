package synccli

import (
	"fmt"
	"os"
	"strings"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// NewDeps performs the FALLIBLE resolution and RECORDS failure rather than exiting: it loads the
// config and reads the env-id, controller URL, and self-action token. On a config.Load error, or
// when any of the three is empty, it sets Deps.LoadErr to a clear message and leaves Client nil (the
// controller is never dialed). On success it builds the real outbound client and wires
// os.Stdout/os.Stderr. The int (exit 1) is produced by Sync from a non-empty LoadErr — mirroring
// sessioncli.NewDeps but with the added LoadErr channel so the precondition path stays unit-testable
// without reaching package main's exit seam.
func NewDeps() Deps {
	cfg, err := config.Load(config.Environ())
	if err != nil {
		return Deps{
			Out:     os.Stdout,
			Err:     os.Stderr,
			LoadErr: fmt.Sprintf("cannot load env config: %v", err),
		}
	}

	if cfg.Env.EnvId == "" || cfg.ControllerURL == "" || cfg.SelfActionToken == "" {
		return Deps{
			Out:     os.Stdout,
			Err:     os.Stderr,
			LoadErr: missingPreconditionMessage(cfg),
		}
	}

	return Deps{
		EnvId:  cfg.Env.EnvId,
		Client: controllerclient.New(cfg.ControllerURL, cfg.SelfActionToken),
		Out:    os.Stdout,
		Err:    os.Stderr,
	}
}

// missingPreconditionMessage names the missing piece(s) so a broken/old-worker pod is diagnosable
// from the CLI output alone (the secret value is never printed).
func missingPreconditionMessage(cfg *config.Config) string {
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
	return fmt.Sprintf("env sync is not configured for this pod: %s unset (broken or outdated pod)", strings.Join(missing, ", "))
}
