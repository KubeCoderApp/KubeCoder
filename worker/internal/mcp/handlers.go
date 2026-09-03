package mcp

import (
	"context"
	"encoding/json"
	"strings"

	mcpsdk "github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
)

// notificationArgs is the notification tool's argument shape. The low-level Server.AddTool path
// does NOT auto-unmarshal or validate arguments against the served schema (go-sdk@v1.3.1
// mcp/server.go:227), so the handler unmarshals + validates this itself.
type notificationArgs struct {
	Message string `json:"message"`
}

// toolError builds a tool-level error result (IsError) carrying msg. The worker returns a tool
// error (not a protocol error) so Claude sees the failure as the tool's own rejection.
func toolError(msg string) *mcpsdk.CallToolResult {
	return &mcpsdk.CallToolResult{
		IsError: true,
		Content: []mcpsdk.Content{&mcpsdk.TextContent{Text: msg}},
	}
}

// toolOK builds a successful (accepted/forwarded) tool result carrying msg.
func toolOK(msg string) *mcpsdk.CallToolResult {
	return &mcpsdk.CallToolResult{
		Content: []mcpsdk.Content{&mcpsdk.TextContent{Text: msg}},
	}
}

// notificationHandler is the notification tool: a facade that forwards
// {kind:notification, envId, message} on the hub and returns an HONEST result. It performs no
// local action and sends no Telegram message — the controller acts on the forward. It unmarshals
// and validates message itself (the served schema is not auto-enforced on this path); a
// missing/empty/whitespace-only message returns a tool error and forwards nothing. After
// validation it forwards best-effort on the NOTIFY hub and answers from the FAN-OUT'S OWN count:
// toolOK when some subscriber enqueued the value,
// toolError("…retry") when none did, so the agent knows to retry — a full subscriber buffer is a
// drop like any other and reports as one.
// Contrast session.emitOpenSignal on the open-session hub, which reads deliverability separately
// and by routing rule (D103).
func notificationHandler(rt *runtime.Runtime) mcpsdk.ToolHandler {
	return func(_ context.Context, req *mcpsdk.CallToolRequest) (*mcpsdk.CallToolResult, error) {
		var args notificationArgs
		if len(req.Params.Arguments) > 0 {
			if err := json.Unmarshal(req.Params.Arguments, &args); err != nil {
				return toolError("invalid notification arguments"), nil
			}
		}
		message := strings.TrimSpace(args.Message)
		if message == "" {
			return toolError("message is required"), nil
		}

		delivered := rt.Notifier.Forward(contracts.AgentNotificationForward{
			EnvId:   rt.Config.Env.EnvId,
			Kind:    contracts.NotificationKindNotification,
			Message: &message,
		})
		if delivered == 0 {
			return toolError("the notification was not delivered to the operator; retry"), nil
		}
		return toolOK("notification forwarded"), nil
	}
}

// unexpandedPrefix opens a shell expansion Claude passed through verbatim. The registration's
// header value IS an expansion, so a value still carrying this opening was never expanded and is
// not a session name; registry names come from the session name authority and never start with it.
const unexpandedPrefix = "${"

// callingSessionName resolves the tmux session name of the Claude Code process that made this tool
// call, from the identity header the ~/.claude.json registration carries under the shared
// HeaderSessionName constant (the SAME constant the registration writes — never a repeated
// literal). Read per REQUEST: the header of the POST that opened the MCP session goes stale for
// every later tool call, so a handler must read the header of its own call. Returns "" — no
// identifiable session, never a session of that name — when the header is absent, empty,
// whitespace-only, or the unexpanded literal; a headless session and a `claude` started by hand in
// a plain pod shell reach that answer by design.
func callingSessionName(req *mcpsdk.CallToolRequest) string {
	if req.Extra == nil || req.Extra.Header == nil {
		return ""
	}
	name := strings.TrimSpace(req.Extra.Header.Get(HeaderSessionName))
	if strings.HasPrefix(name, unexpandedPrefix) {
		return ""
	}
	return name
}
