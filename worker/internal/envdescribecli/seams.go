package envdescribecli

import (
	"fmt"
	"os"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// NewDeps performs the FALLIBLE resolution and RECORDS failure rather than exiting: it loads the
// config and checks the THREE preconditions `kc env describe` needs (env-id, KUBECODER_CONTROLLER_URL,
// KUBECODER_ENV_TOKEN — the self-read is a bearer GET of this env's own snapshot). On a config.Load
// error, or when any is empty, it sets Deps.LoadErr and leaves Client nil (nothing is dialed). On
// success it extracts the whole compose-time half from the mounted env.json — the blurbs, the ports,
// the composed services, the memory limit, the DNS name, the image-builder flag and the three
// composed capabilities — compares config.yaml with its startup hash, and builds the authenticated self-read client, wiring
// os.Stdout/os.Stderr. Mirrors statuscli.NewDeps.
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

	// The env-level blurb lives on the optional preamble block; an absent preamble is "no blurb".
	var instructions string
	if cfg.Env.Preamble != nil {
		instructions = cfg.Env.Preamble.Instructions
	}

	return Deps{
		EnvId:               cfg.Env.EnvId,
		Instructions:        instructions,
		InstructionSections: cfg.Env.InstructionSections,
		Host:                cfg.Env.Host,
		DNSName:             cfg.Env.DnsName,
		MemoryLimit:         cfg.Env.MemoryLimit,
		Ports:               cfg.Env.Ports,
		Services:            cfg.Env.Services,
		ImageBuilder:        cfg.Env.ImageBuilder,
		Github:              string(cfg.Env.Github.Level),
		FleetAdmin:          cfg.Env.FleetAdmin,
		Samba:               cfg.Env.Samba,
		ConfigChanged:       confighash.Changed(confighash.ConfigPath(cfg.LaunchCwd()), cfg.ConfigHashPath),
		Client:              controllerclient.New(cfg.ControllerURL, cfg.SelfActionToken),
		Out:                 os.Stdout,
		Err:                 os.Stderr,
	}
}

// preconditionError names the missing piece(s) so a broken/outdated pod is diagnosable from the CLI
// output alone (the secret value is never printed). Empty string means "preconditions OK". It is a
// pure function of the config so the precondition rule is unit-testable without the process
// environment. It requires all three (unlike `kc catalog`, which is token-less).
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
	return fmt.Sprintf("kc env describe is not configured for this pod: %s unset (broken or outdated pod)", strings.Join(missing, ", "))
}
