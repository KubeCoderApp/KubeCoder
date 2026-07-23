package catalogcli

import (
	"fmt"
	"os"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// NewDeps performs the FALLIBLE resolution and RECORDS failure rather than exiting: it loads the
// config and checks the ONE precondition `kc catalog` needs — a non-empty KUBECODER_CONTROLLER_URL.
// On a config.Load error or a missing URL it sets Deps.LoadErr and leaves Client nil (the controller
// is never dialed). On success it builds the TOKEN-LESS client (an empty bearer, since GET /catalog
// is open, D182) and wires os.Stdout/os.Stderr. It mirrors synccli.NewDeps but deliberately does NOT
// require KUBECODER_ENV_TOKEN or the env-id: the endpoint carries no auth and is not env-scoped.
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
		// Token-less: the empty bearer is never sent (Catalog sets no Authorization header), so this
		// works even when the self-action token is unset.
		Client: controllerclient.New(cfg.ControllerURL, ""),
		Out:    os.Stdout,
		Err:    os.Stderr,
	}
}

// preconditionError names the missing piece `kc catalog` needs — ONLY KUBECODER_CONTROLLER_URL, not
// the self-action token (the route is open). Empty string means "preconditions OK". It is a pure
// function of the config so the token-less rule is unit-testable without the process environment.
func preconditionError(cfg *config.Config) string {
	if cfg.ControllerURL == "" {
		return "kc catalog is not configured for this pod: KUBECODER_CONTROLLER_URL unset (broken or outdated pod)"
	}
	return ""
}
