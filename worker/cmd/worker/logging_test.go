package main

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/cexec"
)

// stdLevels are the four standard slog levels the CLI channel must be dead at.
var stdLevels = []slog.Level{slog.LevelDebug, slog.LevelInfo, slog.LevelWarn, slog.LevelError}

// The F-25 proof (D155): under EVERY non-daemon arm — the `kc` cobra tree, an unknown basename, an
// empty argv, and the cexec symlink short-circuit — dispatch installs a channel that is not enabled
// at any standard level. That is exactly the condition under which internal/exec's
// `slog.Info("run", "cmd", …)` (the shared OSRunner logs every command it runs, and `kc project
// setup` reaches it through projectcli's real runner) can emit nothing, so a successful
// `kc project <verb>` prints only its status lines.
//
// The projectcli tests inject a FAKE runner and never reach that slog line, so no fake-runner test
// can carry this proof — the channel is where it lives. Not parallel: dispatch mutates the
// process-global slog default (runDispatch restores it).
func TestDispatchCLIModeEmitsNoSlog(t *testing.T) {
	cases := []struct {
		name string
		argv []string
	}{
		{"kc", []string{"kc"}},
		{"kc full path", []string{"/opt/kubecoder/bin/kc"}},
		{"unknown basename", []string{"someothername"}},
		{"empty argv", []string{}},
		{"cexec symlink", []string{"cexec", "toolbox", "echo", "hi"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origCexec, origRun := cexecRun, runServe
			t.Cleanup(func() { cexecRun, runServe = origCexec, origRun })
			cexecRun = func(cexec.Deps, []string) int { return 0 }
			served := false
			runServe = func() error { served = true; return nil }

			_, _, logger := runDispatch(t, c.argv)
			if served {
				t.Fatalf("dispatch(%v) served — this is a CLI arm", c.argv)
			}
			for _, lvl := range stdLevels {
				if logger.Enabled(context.Background(), lvl) {
					t.Errorf("dispatch(%v) left slog enabled at %s; the `kc` CLI emits no slog (D155)", c.argv, lvl)
				}
			}
		})
	}
}

// The daemon's observability is untouched (D155): the `worker` invocation name still logs at Info
// through a text handler — same level, same format — so the setup steps, the serving lines, and the
// surface-③ /projects fan-out keep their `run` lines on pod stderr.
func TestDispatchDaemonKeepsSlog(t *testing.T) {
	origRun := runServe
	t.Cleanup(func() { runServe = origRun })
	runServe = func() error { return nil }

	_, _, logger := runDispatch(t, []string{"worker"})
	ctx := context.Background()
	if !logger.Enabled(ctx, slog.LevelInfo) {
		t.Error("dispatch(worker) left slog disabled at Info; the daemon keeps its logging channel")
	}
	if !logger.Enabled(ctx, slog.LevelError) {
		t.Error("dispatch(worker) left slog disabled at Error; the daemon keeps its logging channel")
	}
	if logger.Enabled(ctx, slog.LevelDebug) {
		t.Error("dispatch(worker) enabled Debug; the daemon's gate is Info")
	}
	if _, ok := logger.Handler().(*slog.TextHandler); !ok {
		t.Errorf("dispatch(worker) installed a %T; the daemon logs through a text handler", logger.Handler())
	}
}

// The daemon channel's SINK: a record actually lands, in the text format, at Info.
func TestModeHandlerDaemonWritesTextRecords(t *testing.T) {
	var buf bytes.Buffer
	slog.New(modeHandler(true, &buf)).Info("worker serving", "port", 8080)

	got := buf.String()
	for _, want := range []string{"level=INFO", "worker serving", "port=8080"} {
		if !strings.Contains(got, want) {
			t.Errorf("daemon channel wrote %q, want it to contain %q", got, want)
		}
	}
}

// The CLI channel's SINK: nothing is written at ANY level — neither through a logger (which the
// not-enabled gate short-circuits) nor by handing a record straight to Handle, and neither after
// WithAttrs/WithGroup. "The `kc` CLI emits no slog" is literal, not a level gate with a live sink
// above it.
func TestModeHandlerCLIWritesNothing(t *testing.T) {
	var buf bytes.Buffer
	h := modeHandler(false, &buf)
	ctx := context.Background()

	log := slog.New(h).With("cmd", "echo setup").WithGroup("run")
	for _, lvl := range stdLevels {
		if h.Enabled(ctx, lvl) {
			t.Errorf("CLI channel is enabled at %s; it must be dead at every level", lvl)
		}
		log.Log(ctx, lvl, "run", "cwd", "/work/repo")
		if err := h.Handle(ctx, slog.NewRecord(time.Time{}, lvl, "run", 0)); err != nil {
			t.Errorf("CLI channel Handle(%s) returned %v, want nil (it drops the record)", lvl, err)
		}
	}
	if buf.Len() != 0 {
		t.Errorf("CLI channel wrote %q, want zero bytes at every level", buf.String())
	}
}
