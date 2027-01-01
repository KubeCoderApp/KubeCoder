package drive

import (
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/headless"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/runtime"
)

// Every engine frame reaches the SSE writer as its runtime counterpart, payload intact.
func TestTranslateCarriesEveryFrameKind(t *testing.T) {
	text := "done"
	cases := []struct {
		in   headless.Event
		want runtime.StreamEvent
	}{
		{
			headless.Event{Kind: headless.EventLog, Log: contracts.LogEvent{Line: "[init] x", Offset: 9}},
			runtime.StreamEvent{Kind: runtime.StreamEventLog, Log: contracts.LogEvent{Line: "[init] x", Offset: 9}},
		},
		{
			headless.Event{Kind: headless.EventMessage, Message: contracts.MessageEvent{Text: "whole", Final: true, Turn: 2, Offset: 40}},
			runtime.StreamEvent{Kind: runtime.StreamEventMessage, Message: contracts.MessageEvent{Text: "whole", Final: true, Turn: 2, Offset: 40}},
		},
		{
			headless.Event{Kind: headless.EventRaw, Raw: headless.RawFrame{Line: `{"type":"result"}`, Offset: 77}},
			runtime.StreamEvent{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: `{"type":"result"}`, Offset: 77}},
		},
		{
			headless.Event{Kind: headless.EventRaw, Raw: headless.RawFrame{Line: `{"type":"result"}`, Offset: 95, Tag: headless.RawTagNudge}},
			runtime.StreamEvent{Kind: runtime.StreamEventRaw, Raw: runtime.RawFrame{Line: `{"type":"result"}`, Offset: 95, Tag: "nudge"}},
		},
		{
			headless.Event{Kind: headless.EventResult, Result: contracts.ResultEvent{Turn: 2, Result: &text}},
			runtime.StreamEvent{Kind: runtime.StreamEventResult, Result: contracts.ResultEvent{Turn: 2, Result: &text}},
		},
		{
			headless.Event{Kind: headless.EventIncomplete, Status: contracts.HeadlessStatusBusy},
			runtime.StreamEvent{Kind: runtime.StreamEventIncomplete, Status: contracts.HeadlessStatusBusy},
		},
	}
	for _, c := range cases {
		if got := translate(c.in); got != c.want {
			t.Errorf("translate(%+v) = %+v, want %+v", c.in, got, c.want)
		}
	}
}
