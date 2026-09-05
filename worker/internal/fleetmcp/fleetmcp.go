// Package fleetmcp is the pod-side half of the `fleetAdmin` capability (slice 213): the MCP
// registration that puts KubeCoder's own north adapter in front of the Claude this environment
// launches, so an agent here acts on the whole fleet rather than on its own environment alone.
//
// The registration is one small file written whole into the per-pod managed dir beside the preamble
// and the managed settings (setup.RenderAndInstallClaude), handed to Claude with `--mcp-config` by
// both launchers — the tmux launch line (setup.BuildClaudeCommand) and the headless engine's argv
// (headless.buildArgv). It is deliberately NOT Claude Code's `managed-mcp.json`, which loads its
// servers EXCLUSIVELY and would drop the worker's own loopback server and the operator's, and not
// the fleet-shared ~/.claude.json, which every environment's pod merges into (D138).
package fleetmcp

import (
	"path/filepath"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
)

// URLEnvVar and TokenEnvVar are the pod variables the controller projects onto the dev container of
// a granted environment: the adapter's in-cluster endpoint as a plain value, its static bearer from
// a secretKeyRef (docs/api/worker-api.md). Both are set exactly when `env.json`'s `fleetAdmin` is
// true. The controller spells them at podcomposer.FLEET_ADAPTER_TOKEN_ENV_VAR and
// config.FLEET_ADAPTER_URL_ENV; no test on either side of the repo boundary compares the two ends,
// so a divergence here is green on both gates and shows up only as a session with no adapter tools.
const (
	URLEnvVar   = "KUBECODER_MCP_URL"
	TokenEnvVar = "KUBECODER_MCP_TOKEN"
)

// ServerKey is the mcpServers key the registration writes. Claude derives every tool name from it
// (`mcp__kubecoder-fleet__<tool>`), and it is distinct from the loopback server's `kubecoder-worker`
// so a granted session carries both.
const ServerKey = "kubecoder-fleet"

// ConfigFile is the registration's name inside the managed dir. That directory is a per-pod
// emptyDir the worker is the only writer of, so the file is written whole on every start — no merge,
// and nothing of it reaches the shared home.
const ConfigFile = "fleet-mcp.json"

// ConfigPath is the `--mcp-config` value a launch in this environment carries, or "" when the
// environment holds no fleet reach. The answer is `env.json`'s declared flag alone: the worker is
// told what it has and probes nothing (D003).
func ConfigPath(cfg *config.Config) string {
	if !cfg.Env.FleetAdmin {
		return ""
	}
	return filepath.Join(cfg.ManagedClaudeMdDir, ConfigFile)
}

// Registration is the file's content: one Streamable HTTP server at the adapter's endpoint, its
// bearer a ${VAR} reference Claude expands from the launched process's environment (verified on
// Claude Code 2.1.261 — `${VAR}` expands in both `url` and `headers`). The token is therefore never
// written to disk; the file names the variable, and the pod is where its value lives.
func Registration(url string) map[string]any {
	return map[string]any{
		"mcpServers": map[string]any{
			ServerKey: map[string]any{
				"type": "http",
				"url":  url,
				"headers": map[string]any{
					"Authorization": "Bearer ${" + TokenEnvVar + "}",
				},
			},
		},
	}
}
