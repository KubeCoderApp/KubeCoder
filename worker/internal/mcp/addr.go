// Package mcp is the worker's in-pod, localhost-only MCP server: it advertises exactly the two
// mid-session tools (notification, clear) sourced verbatim from the tool-definition bytes imported
// from the contracts package and forwards each call onto the shared notification hub. A tool call
// performs no local action and decides nothing — the worker forwards it for the controller to act
// on (D002/D074). The server is reached only over the loopback bind (the bind IS the security
// boundary; it carries no bearer token, mirroring the localhost session sub-path BND-02).
package mcp

// MCPAddr is the fixed loopback address the worker's MCP server binds to. It sits adjacent to
// the control port (44555) and the localhost session listener (44556); 44557 is the third
// reserved high port (D063 reasoning). Per-pod and unreachable on the pod IP.
const MCPAddr = "127.0.0.1:44557"

// MCPPath is the HTTP path the MCP Streamable HTTP transport is served on. The ~/.claude.json
// registration points its url at this path on MCPAddr so the in-pod Claude connects here.
const MCPPath = "/mcp"

// MCPURL is the full localhost URL the ~/.claude.json mcpServers entry points at. It is
// byte-identical for every pod (loopback address + fixed path), keeping the registration merge
// idempotent on the shared home (D061).
const MCPURL = "http://" + MCPAddr + MCPPath

// HeaderSessionName is the single source of truth for the HTTP header KEY that carries the
// calling-session name from Claude into the clear tool handler. Claude expands
// ${KUBECODER_SESSION_NAME:-} into this header at connect time; the ~/.claude.json registration
// writes this constant as the header key, and the clear handler reads the per-request header
// back under this SAME constant (never a repeated string literal) so a rename updates both sites
// atomically and can never silently make clear always-error (M-2). It is distinct from
// session.EnvVarSessionName, which is the env-var NAME (the value source), not the header key.
const HeaderSessionName = "X-Kubecoder-Session-Name"
