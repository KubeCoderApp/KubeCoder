package main

import (
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/notify"
)

// TS-05-01 (WK-09 shape): the closure statusSignal builds forwards EXACTLY ONE payload-less
// AgentNotificationForward{EnvId, Kind: status-changed} (nil Message/SessionName) on the hub.
func TestStatusSignalForwardsPayloadlessStatusChanged(t *testing.T) {
	hub := notify.New()
	ch := hub.Subscribe()
	defer hub.Unsubscribe(ch)

	sig := statusSignal(hub, "env-x")
	sig()

	select {
	case f := <-ch:
		if f.EnvId != "env-x" {
			t.Errorf("EnvId = %q, want env-x", f.EnvId)
		}
		if f.Kind != contracts.NotificationKindStatusChanged {
			t.Errorf("Kind = %q, want %q", f.Kind, contracts.NotificationKindStatusChanged)
		}
		if f.Message != nil {
			t.Errorf("Message = %v, want nil (payload-less)", *f.Message)
		}
		if f.SessionName != nil {
			t.Errorf("SessionName = %v, want nil (payload-less)", *f.SessionName)
		}
	case <-time.After(time.Second):
		t.Fatal("subscriber received no forward")
	}

	// Exactly one forward — the closure fires once per call.
	select {
	case f := <-ch:
		t.Errorf("received a SECOND forward %+v, want exactly one per call", f)
	default:
	}
}

// TS-05-02 (WK-09 best-effort): with no subscriber the closure returns without blocking or panicking
// — the notification hub drops the forward.
func TestStatusSignalNoSubscriberDoesNotBlock(t *testing.T) {
	hub := notify.New()
	if hub.SubscriberCount() != 0 {
		t.Fatalf("expected no subscriber, got %d", hub.SubscriberCount())
	}
	sig := statusSignal(hub, "env-x")

	done := make(chan struct{})
	go func() {
		sig()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("statusSignal blocked with no subscriber (best-effort violated)")
	}
}
