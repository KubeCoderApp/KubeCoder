// Package config loads the per-env input contract (D003): the mounted env.json (a
// contracts.WorkerEnvConfig) plus the pod-spec env vars the worker needs at runtime.
//
// The worker never fetches from the controller — everything arrives declaratively via
// the mounted ConfigMap + pod env. The env.json decode is strict (unknown keys are
// rejected) to reproduce the Pydantic extra="forbid" behaviour.
package config

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strconv"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/envname"
)

const (
	// DefaultEnvJSON is the mounted ConfigMap path the worker reads at startup.
	DefaultEnvJSON = "/etc/kubecoder/env.json"
	// DefaultWorkRoot is where the controller clones repositories.
	DefaultWorkRoot = "/work"
	// DefaultControlPort is the fallback only; the controller injects the real port (D004).
	DefaultControlPort = 44555
	// VscodeSharedDirname is the tunnel's durable login dir inside the shared home (D061).
	VscodeSharedDirname = ".vscode-cli-shared"
	// VscodeServerDirname is the dedicated persistent dir onto which the per-pod CLI data dir's
	// version-keyed `servers` subdir is redirected, so the multi-hundred-MB VS Code Remote server
	// survives pod restarts (D088, refines D061). It joins onto the home path but is NOT shared
	// across envs — the controller mounts it as a per-env persistent overlay. The name is chosen so
	// it cannot collide with the Remote server's own `~/.vscode-server` data dir nor with the
	// tunnel's `~/.vscode-cli-shared` auth dir.
	VscodeServerDirname = ".vscode-cli-servers"
	// VscodeRemoteDirname is the VS Code Remote server's OWN data dir (~/.vscode-server) — distinct
	// from both the tunnel CLI's data dir (.vscode-cli-data) and its shared login dir
	// (.vscode-cli-shared). The controller mounts it as a per-env persistent overlay, so everything
	// under it is per-env state.
	VscodeRemoteDirname = ".vscode-server"
	// ServeWebDirname is the folder `code serve-web` downloads its server releases into, inside the
	// CLI data dir: one `<commit>` release per server version, beside its `lru.json` and `.locks`.
	ServeWebDirname = "serve-web"
	// MachineSettingsSharedDirname / MachineSettingsSharedFile name the ONE fleet-shared VS Code
	// Machine-settings file. It sits in the shared ZFS home exactly as the tunnel's shared login
	// does, so it must NEVER become a controller overlay dir — an overlay would make it per-env and
	// defeat the sharing.
	MachineSettingsSharedDirname = ".vscode-server-shared"
	MachineSettingsSharedFile    = "Machine-settings.json"
	// DefaultHome is the fallback home when HOME is unset.
	DefaultHome = "/root"
	// DefaultManagedClaudeMdDir is Claude Code's Linux Managed-memory directory: the per-env
	// preamble renders to <dir>/CLAUDE.md and Claude loads it as system/enterprise (Managed) memory
	// for every session (D137). This is an undocumented Claude Code internal (its policy-dir getter
	// K0() returns "/etc/claude-code" on Linux), validated against v2.1.201 — re-verify on a Claude
	// Code upgrade. The controller mounts a per-pod, unshared emptyDir here so the render is
	// container-local and never a shared-home file. It is also Claude Code's managed-settings scope:
	// the worker's hook registrations render beside the preamble as <dir>/managed-settings.json.
	DefaultManagedClaudeMdDir = "/etc/claude-code"
	// DefaultSshdDir is the dev-container-only, memory-backed volume the controller composes for the
	// sshd capability. Everything sshd reads — its config, authorized_keys, the host key and the host
	// certificate — is rendered here. It is deliberately NOT under /run/kubecoder, which is
	// node-backed and mounted read-only on every tool/toolchain parity sidecar; nothing SSH-related
	// touches ~/.ssh or the home tier either.
	DefaultSshdDir = "/run/kubecoder-sshd"
	// DefaultEditorSocket is the Unix socket the web editor (`code serve-web`) listens on. It sits in
	// the per-pod /run/kubecoder emptyDir, which no service sidecar, the image builder or samba
	// mounts, and nothing of the editor listens on a TCP port.
	DefaultEditorSocket = "/run/kubecoder/editor.sock"
	// DefaultEditorGatePort is the port the web editor's gate listens on, on the pod's address: high
	// and beside the worker's own (44555–44557), and in none of the env Service's ports.
	DefaultEditorGatePort = 44558
	// EditorTokenFilename is the environment's editor token, inside the per-pod CLI data dir beside
	// `serve-web/`. The name is KubeCoder's, so it cannot collide with a file of the CLI's own.
	EditorTokenFilename = "kubecoder-editor-token"
)

// Config is the fully-resolved runtime input: the mounted contract + the pod env bits.
type Config struct {
	Env          contracts.WorkerEnvConfig
	ControlToken string // empty string means "no token configured" (all bearer routes 401)
	ControlPort  int
	Home         string
	WorkRoot     string
	GhToken      string
	// SelfActionToken is the per-env self-action bearer the in-pod `kc env` CLIs present to
	// surface ① (KUBECODER_ENV_TOKEN). It is DISTINCT from ControlToken and is never used by the
	// worker server; empty string means "unset" (a broken/old-worker pod — the CLI maps that to a
	// fatal precondition).
	SelfActionToken string
	// ControllerURL is the controller's in-cluster base URL (KUBECODER_CONTROLLER_URL) the in-pod
	// `kc env` CLIs dial. Empty string means "unset" (same precondition).
	ControllerURL string
	// VscodeDataDir is the per-pod writable CLI data dir; empty when unset (D042/D061).
	VscodeDataDir string
	// EnvName is the env's display name, delivered as the pod env var KUBECODER_ENVIRONMENT_NAME
	// (the controller OMITS the var entirely when no name is set). Empty string means "unset"; it
	// drives the per-pod /run/kubecoder/env-name file (written when set, removed when unset).
	EnvName string
	// EnvNamePath is the per-pod runtime env-name file path. It is a plain field defaulted in Load
	// to envname.DefaultPath (the const is the single literal source); the startup establish, the
	// surface-③ POST /env-name route, and the `kc env rename` poll all read THIS field so they
	// agree byte-for-byte. Tests override it to a t.TempDir() path.
	EnvNamePath string
	// ConfigHashPath is the per-pod record of config.yaml's startup hash. Like EnvNamePath it is a
	// plain field defaulted in Load to its package's single-literal-source const
	// (confighash.DefaultPath); the startup establish and `kc env describe` read THIS field so tests
	// override it to a t.TempDir() path.
	ConfigHashPath string
	// ManagedClaudeMdDir is the container-local directory the per-env CLAUDE.md renders into
	// (<dir>/CLAUDE.md) and the worker's hook registrations into (<dir>/managed-settings.json),
	// Claude Code's Linux Managed-memory and managed-settings path (D137). Like EnvNamePath it is a
	// plain field defaulted in Load to a single-literal-source const (DefaultManagedClaudeMdDir =
	// "/etc/claude-code"); the render reads THIS field so tests override it to a t.TempDir() path.
	ManagedClaudeMdDir string
	// SshdDir is the directory the sshd capability renders its files into. Like EnvNamePath it is a
	// plain field defaulted in Load to a single-literal-source const (DefaultSshdDir =
	// "/run/kubecoder-sshd"); the capability reads THIS field so tests override it to a t.TempDir()
	// path.
	SshdDir string
	// EditorSocket is the web editor's socket path. Like SshdDir it is a plain field defaulted in Load
	// to a single-literal-source const (DefaultEditorSocket); the capability reads THIS field so tests
	// override it to a t.TempDir() path.
	EditorSocket string
	// EditorGatePort is the port the web editor's gate binds on the pod's address, defaulted in Load
	// to DefaultEditorGatePort; tests set 0 for a port of the kernel's choosing.
	EditorGatePort int
}

// ResolveLaunchCwd is the SINGLE cwd-normalization rule every resolution seam applies, per D091 —
// the launch-cwd seams and the repo-root resolutions alike (../../docs/cwd-resolution.md enumerates
// the call sites). ONE rule, no third interpretation: an absolute cwd is returned verbatim (no
// /work/work double-join — the explicit IsAbs check is why filepath.Join cannot drop the leading
// slash), and any other cwd (relative, including the empty string) is joined onto workRoot exactly
// once. An empty cwd is NOT absolute, so it falls into the Join branch and yields workRoot
// cleaned — there is deliberately no special-case empty guard here; each seam decides what it FEEDS
// this helper.
func ResolveLaunchCwd(workRoot, cwd string) string {
	if filepath.IsAbs(cwd) {
		return cwd
	}
	return filepath.Join(workRoot, cwd)
}

// LaunchCwd is the absolute DEFAULT launch cwd for a cwd-less start (/work/<cwd>). It is the
// session manager's default resolver — the ONE place the relative env.cwd default is joined onto
// WorkRoot. It is no longer the single fixed launch cwd: a session may launch in any caller-chosen
// absolute cwd, which is used verbatim and never WorkRoot-joined (D081). An absolute env.cwd is no
// longer double-joined to /work/work/... (#80) because ResolveLaunchCwd checks IsAbs.
func (c *Config) LaunchCwd() string {
	return ResolveLaunchCwd(c.WorkRoot, c.Env.Cwd)
}

// VscodeSharedDir is the tunnel's shared, persisted auth dir inside the shared ZFS home (D061).
func (c *Config) VscodeSharedDir() string {
	return filepath.Join(c.Home, VscodeSharedDirname)
}

// VscodeServerDir is the dedicated per-env persistent target the per-pod CLI data dir's
// version-keyed `servers` subdir is redirected onto so the downloaded server survives pod
// restarts (D088, refines D061). Empty when the per-pod CLI data dir is unset.
func (c *Config) VscodeServerDir() string {
	if c.VscodeDataDir == "" {
		return ""
	}
	return filepath.Join(c.Home, VscodeServerDirname)
}

// ServeWebDir is the editor's release folder inside the per-pod CLI data dir. Empty when the CLI data
// dir is unset: the CLI then falls back to a folder of the shared home, which nothing of the worker's
// touches.
func (c *Config) ServeWebDir() string {
	if c.VscodeDataDir == "" {
		return ""
	}
	return filepath.Join(c.VscodeDataDir, ServeWebDirname)
}

// EditorTokenPath is the environment's editor token file in the per-pod CLI data dir. Empty when the
// CLI data dir is unset: the token is never kept in the shared home.
func (c *Config) EditorTokenPath() string {
	if c.VscodeDataDir == "" {
		return ""
	}
	return filepath.Join(c.VscodeDataDir, EditorTokenFilename)
}

// VscodeRemoteDir is the VS Code Remote server's own per-env data dir on the home tier
// (~/.vscode-server) — the root a Remote-SSH client downloads its server under.
func (c *Config) VscodeRemoteDir() string {
	return filepath.Join(c.Home, VscodeRemoteDirname)
}

// MachineSettingsLink is the per-pod path the VS Code Remote server reads and writes its
// Machine-level settings at, inside its per-env data dir. Bring-up makes it an absolute symlink onto
// MachineSettingsShared.
func (c *Config) MachineSettingsLink() string {
	return filepath.Join(c.VscodeRemoteDir(), "data", "Machine", "settings.json")
}

// MachineSettingsShared is the fleet-shared Machine-settings file in the shared ZFS home — the ONE
// file every env's Machine settings link resolves to.
func (c *Config) MachineSettingsShared() string {
	return filepath.Join(c.Home, MachineSettingsSharedDirname, MachineSettingsSharedFile)
}

// TunnelEnabled reports whether the env carries a code-tunnel capability.
func (c *Config) TunnelEnabled() bool {
	return c.Env.CodeTunnel != nil
}

// LoadEnvConfig decodes the mounted env.json strictly (rejecting unknown keys) into a
// WorkerEnvConfig.
func LoadEnvConfig(path string) (contracts.WorkerEnvConfig, error) {
	var env contracts.WorkerEnvConfig
	raw, err := os.ReadFile(path)
	if err != nil {
		return env, fmt.Errorf("read env.json %s: %w", path, err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&env); err != nil {
		return env, fmt.Errorf("decode env.json %s: %w", path, err)
	}
	return env, nil
}

// Load builds a Config from the supplied environment map and the mounted env.json. The
// environ map is injected so tests pass an explicit environment rather than the process
// environment.
func Load(environ map[string]string) (*Config, error) {
	path := environ["KUBECODER_ENV_JSON"]
	if path == "" {
		path = DefaultEnvJSON
	}
	env, err := LoadEnvConfig(path)
	if err != nil {
		return nil, err
	}

	// Pod env wins over the contract default for the port (kubelet stamps the real one).
	// A zero env.controlPort (no value in the contract) falls back to the default.
	controlPort := DefaultControlPort
	if env.ControlPort != 0 {
		controlPort = env.ControlPort
	}
	if portRaw := environ["KUBECODER_CONTROL_PORT"]; portRaw != "" {
		p, err := strconv.Atoi(portRaw)
		if err != nil {
			return nil, fmt.Errorf("invalid KUBECODER_CONTROL_PORT %q: %w", portRaw, err)
		}
		controlPort = p
	}

	home := environ["HOME"]
	if home == "" {
		home = DefaultHome
	}
	workRoot := environ["KUBECODER_WORK_ROOT"]
	if workRoot == "" {
		workRoot = DefaultWorkRoot
	}

	return &Config{
		Env:                env,
		ControlToken:       environ["KUBECODER_CONTROL_TOKEN"],
		ControlPort:        controlPort,
		Home:               home,
		WorkRoot:           workRoot,
		GhToken:            environ["GH_TOKEN"],
		SelfActionToken:    environ["KUBECODER_ENV_TOKEN"],
		ControllerURL:      environ["KUBECODER_CONTROLLER_URL"],
		VscodeDataDir:      environ["VSCODE_CLI_DATA_DIR"],
		EnvName:            environ["KUBECODER_ENVIRONMENT_NAME"],
		EnvNamePath:        envname.DefaultPath,
		ConfigHashPath:     confighash.DefaultPath,
		ManagedClaudeMdDir: DefaultManagedClaudeMdDir,
		SshdDir:            DefaultSshdDir,
		EditorSocket:       DefaultEditorSocket,
		EditorGatePort:     DefaultEditorGatePort,
	}, nil
}

// Environ snapshots the process environment into a map for Load.
func Environ() map[string]string {
	out := map[string]string{}
	for _, kv := range os.Environ() {
		for i := 0; i < len(kv); i++ {
			if kv[i] == '=' {
				out[kv[:i]] = kv[i+1:]
				break
			}
		}
	}
	return out
}
