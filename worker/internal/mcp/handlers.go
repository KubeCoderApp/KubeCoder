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
// {kind:notification, envId, message} on the hub and returns an honest delivery result. It
// performs no local action and sends no Telegram message — the controller acts on the forward. It
// unmarshals and validates message itself (the served schema is not auto-enforced on this path); a
// missing/empty/whitespace-only message returns a tool error and forwards nothing. It does NOT
// require the session header. The forward is always attempted (best-effort delivery is
// unchanged), but the result reports IsError:true when no subscriber was connected at emit time
// (checked BEFORE the forward, mirroring Manager.emitOpenSignal's idiom) — the controller could not
// have received it, so the agent is told to retry rather than being told it succeeded.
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

		deliverable := rt.Notifier.SubscriberCount() > 0
		rt.Notifier.Forward(contracts.AgentNotificationForward{
			EnvId:   rt.Config.Env.EnvId,
			Kind:    contracts.NotificationKindNotification,
			Message: &message,
		})
		if !deliverable {
			return toolError("notification NOT delivered (no controller subscriber connected); retry"), nil
		}
		return toolOK("notification forwarded"), nil
	}
}

// clearHandler is the clear tool: a facade that forwards {kind:clear, envId, sessionName} on the
// hub and returns an honest delivery result. It kills/relaunches nothing — the controller drives
// the actual clear over surface ③. The calling session is read server-side from the per-request
// HTTP header under the shared HeaderSessionName constant (Claude expands
// ${KUBECODER_SESSION_NAME:-} into it). The clear tool takes no arguments. A clear with no
// resolvable session name (header absent/empty/whitespace) returns a tool error and forwards
// nothing — never a clear with an empty target. The forward is always attempted (best-effort
// delivery is unchanged), but the result reports IsError:true when no subscriber was connected at
// emit time (checked BEFORE the forward, mirroring Manager.emitOpenSignal's idiom) — the
// controller could not have received it, so the agent is told to retry rather than being told it
// succeeded.
func clearHandler(rt *runtime.Runtime) mcpsdk.ToolHandler {
	return func(_ context.Context, req *mcpsdk.CallToolRequest) (*mcpsdk.CallToolResult, error) {
		name := ""
		if req.Extra != nil && req.Extra.Header != nil {
			name = strings.TrimSpace(req.Extra.Header.Get(HeaderSessionName))
		}
		if name == "" {
			return toolError("no resolvable calling session"), nil
		}

		deliverable := rt.Notifier.SubscriberCount() > 0
		rt.Notifier.Forward(contracts.AgentNotificationForward{
			EnvId:       rt.Config.Env.EnvId,
			Kind:        contracts.NotificationKindClear,
			SessionName: &name,
		})
		if !deliverable {
			return toolError("clear NOT delivered (no controller subscriber connected); retry"), nil
		}
		return toolOK("clear forwarded"), nil
	}
}
