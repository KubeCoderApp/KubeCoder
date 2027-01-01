package main

import (
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// statusSignal builds the shared, payload-less status-changed freshness closure (D126, completing
// D097): a func() that forwards one AgentNotificationForward{EnvId, Kind: status-changed} on the
// notification hub. It is built ONCE in run() where the hub is created and injected into all four
// GET /status producers (the session manager, the code tunnel, the setup-status holder, and the
// gating setup state machine) via their no-op-default setters, so every change to the /status
// document pokes the controller to re-read it. The forward carries no message/sessionName — it is a
// bare freshness signal. Forward is best-effort (dropped with no subscriber, or into a full one) and
// non-blocking, so a producer firing it under its own lock never stalls. It DISCARDS Forward's
// delivered count deliberately, unlike the MCP tools: the poke has no caller to be honest to, and a
// dropped one self-heals because the controller re-reads /status on connect (D126). It forwards on
// the SINGLE notification hub;
// the open-session hub stays a distinct typed channel (WK-05) and is never reached here.
func statusSignal(n runtime.Notifier, envId string) func() {
	return func() {
		n.Forward(contracts.AgentNotificationForward{
			EnvId: envId,
			Kind:  contracts.NotificationKindStatusChanged,
		})
	}
}
