package projectcli

import (
	"io"
	"os"
	"path/filepath"

	wexec "github.com/pvginkel/KubeCoder/worker/internal/exec"
)

// DefaultProjectYAML is the manifest path resolved RELATIVE to the process working directory — the
// repo root when `kc project` runs in-pod (cwd = the repo). There is no upward tree-walk: the slice
// pins one file per repo at a known location for discoverability.
const DefaultProjectYAML = ".kubecoder/project.yaml"

// ProjectYAMLEnvOverride lets a caller point the reader at another file (dev/test convenience),
// mirroring cexec's KUBECODER_TOOL_ACTIVATION_JSON / config's KUBECODER_ENV_JSON overrides.
const ProjectYAMLEnvOverride = "KUBECODER_PROJECT_YAML"

// NewDeps wires the production seams: the on-disk byte source, the real subprocess runner, the
// process working directory as the repo root, and os.Stdout/os.Stderr. This is the only file that
// touches the real filesystem — the reader and runner logic are pure over the Deps seams.
func NewDeps() Deps {
	return Deps{
		Source: readProjectYAML,
		Runner: wexec.OSRunner{},
		Pwd:    getwd(),
		Out:    os.Stdout,
		Err:    os.Stderr,
	}
}

// NewDepsForRepo wires the production seams for a SPECIFIC repo root rather than the process cwd:
// the on-disk byte source at <repoRoot>/.kubecoder/project.yaml, the real subprocess runner, the
// repo root as Pwd, and the caller-supplied Out/Err sinks (the env-wide project endpoints capture
// into buffers). It is the multi-repo fan-out constructor slice 076 uses — each repo dir gets its
// own Deps with cwd = that repo root, so the daemon never relies on its own process cwd. The
// KUBECODER_PROJECT_YAML override is deliberately NOT consulted here (the fan-out addresses each
// repo by absolute path); a missing/unreadable file collapses to ok=false, the "not set up" signal
// the fan-out skips — same as readProjectYAML.
func NewDepsForRepo(repoRoot string, out, errW io.Writer) Deps {
	path := filepath.Join(repoRoot, DefaultProjectYAML)
	return Deps{
		Source: func() ([]byte, bool) {
			b, err := os.ReadFile(path)
			if err != nil {
				return nil, false
			}
			return b, true
		},
		Runner: wexec.OSRunner{},
		Pwd:    repoRoot,
		Out:    out,
		Err:    errW,
	}
}

// readProjectYAML reads the manifest (ProjectYAMLEnvOverride, else DefaultProjectYAML relative to
// cwd) and returns (bytes,true) on a successful read or (nil,false) on ANY read error — an absent
// or unreadable file is the "not set up" signal the caller distinguishes from a malformed one (a
// present file that parses is the only path that reaches parse). Mirrors cexec's Activation seam.
func readProjectYAML() ([]byte, bool) {
	path := os.Getenv(ProjectYAMLEnvOverride)
	if path == "" {
		path = DefaultProjectYAML
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, false
	}
	return b, true
}

// getwd returns the working directory (the repo root for cwd resolution), or empty if it cannot be
// read — in which case ResolveCwd joins against "" and cwds resolve relative to the process cwd.
func getwd() string {
	wd, err := os.Getwd()
	if err != nil {
		return ""
	}
	return wd
}
