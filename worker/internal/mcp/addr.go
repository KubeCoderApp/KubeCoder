// Package mcp is the worker's in-pod, localhost-only MCP server: it advertises the tools sourced
// verbatim from the tool-definition bytes imported from the contracts package. The mid-session
// notification tool decides nothing locally — the worker forwards each call onto the shared
// notification hub for the controller to act on (D002/D074); the queue-resume-nudge tool does act
// locally, writing the calling session's request onto its own registry row. The server is reached
// only over the loopback bind (the bind IS the security boundary; it carries no bearer token,
// mirroring the localhost session sub-path BND-02).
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
// calling-session name from Claude into a tool handler. Claude expands ${KUBECODER_SESSION_NAME:-}
// into this header and sends it on every request; the ~/.claude.json registration writes this
// constant as the header key and callingSessionName reads it back under this SAME constant (never a
// repeated string literal), so a rename moves both sites at once and can never silently turn every
// identified call into a refusal. It is distinct from session.EnvVarSessionName, which is the
// env-var NAME (the value source), not the header key.
const HeaderSessionName = "X-Kubecoder-Session-Name"
