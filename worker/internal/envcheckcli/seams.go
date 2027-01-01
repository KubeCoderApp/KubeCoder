package envcheckcli

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/config"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// NewDeps performs the FALLIBLE resolution and RECORDS failure rather than exiting: it loads the
// config and reads the env-id, controller URL, and self-action token. On a config.Load error, or
// when any of the three is empty, it sets Deps.LoadErr and leaves Client nil (the controller is never
// dialed). On success it builds the real outbound client and wires the process's stdio, the
// filesystem and git.
func NewDeps() Deps {
	d := Deps{Out: os.Stdout, Err: os.Stderr, ReadFile: os.ReadFile, OriginURL: gitOriginURL}
	cfg, err := config.Load(config.Environ())
	if err != nil {
		d.LoadErr = fmt.Sprintf("cannot load env config: %v", err)
		return d
	}
	if msg := preconditionError(cfg); msg != "" {
		d.LoadErr = msg
		return d
	}
	d.EnvId = cfg.Env.EnvId
	d.Client = controllerclient.New(cfg.ControllerURL, cfg.SelfActionToken)
	return d
}

// preconditionError names the missing piece(s), so a broken or outdated pod is diagnosable from the
// CLI output alone (the token's value is never printed). Empty means "preconditions OK".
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
	return fmt.Sprintf("kc env check is not configured for this pod: %s unset (broken or outdated pod)", strings.Join(missing, ", "))
}

// gitOriginURL runs `git -C <dir> remote get-url origin`. A failure carries what git printed: that
// dir is in no git checkout, or that the checkout has no remote named origin.
func gitOriginURL(dir string) (string, error) {
	out, err := exec.Command("git", "-C", dir, "remote", "get-url", "origin").CombinedOutput()
	text := strings.TrimSpace(string(out))
	if err != nil {
		if text == "" {
			return "", err
		}
		return "", errors.New(text)
	}
	return text, nil
}
