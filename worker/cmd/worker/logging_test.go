package main

import (
	"bytes"
	"context"
	"io"
	"log"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cexec"
)

// stdLevels are the four standard slog levels the CLI channel must be dead at.
var stdLevels = []slog.Level{slog.LevelDebug, slog.LevelInfo, slog.LevelWarn, slog.LevelError}

// The F-25 proof (D155): under EVERY non-daemon arm — the `kc` cobra tree, an unknown basename, an
// empty argv, the cexec symlink short-circuit and the box init — dispatch installs a channel that is
// not enabled at any standard level. That is exactly the condition under which internal/exec's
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
		{"sandbox init", []string{"sandboxinit", "--status-fd=3", "--dir=/w", "--", "/bin/true", "true"}},
		{"policy render", []string{"renderpolicy"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			origCexec, origRun, origInit, origRender := cexecRun, runServe, runSandboxInit, runPolicyRender
			t.Cleanup(func() {
				cexecRun, runServe, runSandboxInit, runPolicyRender = origCexec, origRun, origInit, origRender
			})
			cexecRun = func(cexec.Deps, []string) int { return 0 }
			runSandboxInit = func([]string, io.Writer) int { return 125 }
			runPolicyRender = func(io.Writer) {}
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

// The exec daemon is a DAEMON, so it keeps the logging channel (D155): `cexecd` serves a socket and
// logs what it starts and how it ended, while the `cexec` client on the other end of that socket
// stays on the dead handler.
func TestDispatchExecDaemonKeepsSlog(t *testing.T) {
	origExecd := runExecDaemon
	t.Cleanup(func() { runExecDaemon = origExecd })
	runExecDaemon = func([]string) error { return nil }

	_, _, logger := runDispatch(t, []string{"cexecd", "/run/kubecoder/exec/tool.sock"})
	if !logger.Enabled(context.Background(), slog.LevelInfo) {
		t.Error("dispatch(cexecd) left slog disabled at Info; the exec daemon is a daemon and logs")
	}
	if _, ok := logger.Handler().(*slog.TextHandler); !ok {
		t.Errorf("dispatch(cexecd) installed a %T; a daemon logs through a text handler", logger.Handler())
	}
}

// The build daemon is a DAEMON too (D155): `kanikod` serves a socket and logs what it sweeps, starts
// and how each build ended, on the same channel the other two daemons take.
func TestDispatchBuildDaemonKeepsSlog(t *testing.T) {
	origBuildd := runBuildDaemon
	t.Cleanup(func() { runBuildDaemon = origBuildd })
	runBuildDaemon = func([]string) error { return nil }

	_, _, logger := runDispatch(t, []string{"kanikod", "/kubecoderenvtools/var/exec.sock"})
	if !logger.Enabled(context.Background(), slog.LevelInfo) {
		t.Error("dispatch(kanikod) left slog disabled at Info; the build daemon is a daemon and logs")
	}
	if _, ok := logger.Handler().(*slog.TextHandler); !ok {
		t.Errorf("dispatch(kanikod) installed a %T; a daemon logs through a text handler", logger.Handler())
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

// The harness's own contract: runDispatch leaves the package's default logging channel exactly as it
// found it — ALIVE. Restoring `slog.Default()` alone does not achieve that: slog.SetDefault also
// re-points stdlib `log`'s output at the handler it installs, and it skips that rewiring when the
// logger being restored carries slog's built-in defaultHandler (which the pre-test default does) —
// and that handler emits THROUGH log.Output. So a logger-only restore would leave every later test in
// the package writing into the handler dispatch installed: a silentHandler (dead) after a `kc` argv,
// or a TextHandler bound to the devNull runDispatch closes after a `worker` argv.
//
// This is the assertion the next writer would otherwise reach for and get a green-looking dead
// channel from. Not parallel: it touches the process-global logging state (and restores it).
func TestRunDispatchRestoresTheDefaultChannel(t *testing.T) {
	for _, argv := range [][]string{{"worker"}, {"kc"}} {
		t.Run(argv[0], func(t *testing.T) {
			origRun := runServe
			t.Cleanup(func() { runServe = origRun })
			runServe = func() error { return nil }

			// Stand in for the process's real log sink so the channel's LIVENESS is observable. It is
			// installed BEFORE the call on purpose: the damage a logger-only restore does is to leave
			// log's WRITER pointing at the handler dispatch installed, and re-pointing log at a buffer
			// afterwards would paper over exactly that.
			origWriter, origFlags := log.Writer(), log.Flags()
			t.Cleanup(func() { log.SetOutput(origWriter); log.SetFlags(origFlags) })
			var buf bytes.Buffer
			log.SetOutput(&buf)
			beforeLogger, beforeWriter, beforeFlags := slog.Default(), log.Writer(), log.Flags()

			runDispatch(t, argv)

			if slog.Default() != beforeLogger {
				t.Errorf("runDispatch(%v) did not restore slog.Default()", argv)
			}
			if log.Writer() != beforeWriter {
				t.Errorf("runDispatch(%v) left stdlib log writing to %T — slog.SetDefault re-points it at the "+
					"handler dispatch installed, and restoring the logger does not undo that", argv, log.Writer())
			}
			if log.Flags() != beforeFlags {
				t.Errorf("runDispatch(%v) left log.Flags() = %d, want %d (slog.SetDefault zeroes them)",
					argv, log.Flags(), beforeFlags)
			}

			// The default channel must still carry a record end-to-end: slog's built-in default handler
			// emits THROUGH log.Output, so a stale log writer silently swallows (a `kc` argv → the
			// silentHandler) or writes into the closed devNull (a `worker` argv).
			slog.Info("after runDispatch")
			if !strings.Contains(buf.String(), "after runDispatch") {
				t.Errorf("after runDispatch(%v) the package's default slog channel is dead (sink got %q)",
					argv, buf.String())
			}
		})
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
