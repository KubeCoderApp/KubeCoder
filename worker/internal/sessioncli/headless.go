package sessioncli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// The `kc session` headless-drive subcommands (slice 075, CT-14/15): create-headless / send /
// interrupt / status / end, flat under `kc session`, dialing the localhost sub-path through
// localclient.DriveClient. They are the CLI toolset y — one prescribed way to be used (no run /
// response / log commands). Each is a short-lived foreground CLI that returns its own exit code
// through the `exit` seam, mirroring the connect subcommands and `session attach`.

// Exit codes for the headless-drive subcommands (added to docs/binary-modes.md):
//   - 0   — success.
//   - 1   — a generic runtime failure: daemon unreachable, a transport error, a prompt-read failure,
//     a persistent response-stream failure, or (send) a turn that resolved as error/interrupted.
//   - 2   — a usage error (wrong positional count / bad flag), raised by cobra before RunE.
//   - 3   — (send) the session is busy with an in-flight turn (the 409 session-busy) — retry later.
//   - 4   — the named session cannot serve this op: for send/interrupt/status it is unknown, and for
//     send/interrupt it is interactive (these ops are headless-only).
//   - 130 — (send) killed by SIGINT/SIGTERM, after firing an interrupt on the in-flight turn once the
//     message is sent.
const (
	exitDriveFailure  = 1
	exitSendBusy      = 3
	exitNoHeadless    = 4
	exitSendKilled    = 130
	maxStreamAttempts = 5
	reconnectBackoff  = 500 * time.Millisecond
)

// DriveDeps are the injectable seams the headless-drive subcommands depend on. Production wires the
// real localclient + stdio (NewDriveDeps / NewSendDeps); tests inject a fake DriveClient, buffers,
// and a scripted signal channel — so every decision path is covered without a real terminal, network,
// or process signal.
type DriveDeps struct {
	// Client is the localhost headless-drive client.
	Client localclient.DriveClient
	// Out / Err are the stdout (the response / status render) and stderr (condensed logs under -v +
	// error lines) sinks — the subcommands are a CLI, they print to stdio, never slog.
	Out io.Writer
	Err io.Writer
	// In is the prompt fallback (stdin) when `send` gets no --prompt-file.
	In io.Reader
	// ReadFile / WriteFile back the --prompt-file read and the --response-file write (seams so tests
	// avoid the real filesystem). Production wires os.ReadFile / os.WriteFile.
	ReadFile  func(string) ([]byte, error)
	WriteFile func(string, []byte, os.FileMode) error
	// StdinIsTTY reports whether stdin is a real terminal — `send` with no --prompt-file and a TTY
	// stdin is a "no prompt provided" usage error (mirrors claude_session.py._read_prompt); a
	// pipe/file redirect reads the prompt from In.
	StdinIsTTY func() bool
	// Signals delivers OS termination signals to the synchronous `send` loop: on a signal it cancels
	// the stream, POSTs an interrupt, and exits 130 so a killed send never strands a busy turn. Nil
	// (the non-send subcommands) disables the handler.
	Signals <-chan os.Signal
	// Now is the reference instant for the status render's relative last-activity (injected for
	// deterministic tests). Production wires time.Now.
	Now func() time.Time
	// Sleep is the reconnect backoff between response-stream retries (a seam so tests never sleep).
	Sleep func(time.Duration)
}

// CreateHeadless creates a headless session and prints its assigned name (CT-14). The chosen create
// knobs are threaded verbatim into the request by the cli layer; the worker's ResolveLaunchCwd
// resolves the cwd (D091), not the CLI.
func CreateHeadless(d DriveDeps, req contracts.HeadlessCreateRequest) int {
	snap, err := d.Client.CreateHeadless(req)
	if err != nil {
		fmt.Fprintln(d.Err, "failed to create headless session:", err)
		return exitDriveFailure
	}
	fmt.Fprintln(d.Out, snap.Name)
	return 0
}

// Send is the SYNCHRONOUS send (CT-15): read the prompt (--prompt-file or stdin), confirm the target
// is headless, read where its log ends, POST the message, then consume the response SSE from that
// offset to the terminal result — response to stdout (or --response-file), condensed logs to stderr
// ONLY under -v. It reconnects on a dropped stream with the last-seen offset and, on a kill, POSTs an
// interrupt before exiting 130. It is headless-only: an interactive / unknown name is a nonzero exit
// that never sends.
func Send(d DriveDeps, name, promptFile, responseFile string, verbose bool) int {
	prompt, err := readPrompt(d, promptFile)
	if err != nil {
		fmt.Fprintln(d.Err, err)
		return exitDriveFailure
	}

	if _, ok, code := requireHeadless(d, name, "send"); !ok {
		return code
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// The kill watcher cancels the context on SIGINT/SIGTERM, which unwinds the stream loop. The
	// deferred cancel is the ONLY other canceller and runs after Send returns, so once control is back
	// here a cancelled context can mean only "a signal fired" — no shared flag is needed to detect it.
	if d.Signals != nil {
		go func() {
			select {
			case <-d.Signals:
				cancel()
			case <-ctx.Done():
			}
		}()
	}

	// A log frame carries no turn, so the stream is read from where the log ends before this send;
	// from 0 it would replay every earlier turn's lines as this turn's.
	start, err := logEnd(ctx, d, name)
	if err != nil {
		switch {
		case ctx.Err() != nil:
			// Killed before anything was sent: there is no turn of ours to interrupt.
			fmt.Fprintln(d.Err, "Interrupted.")
			return exitSendKilled
		case errors.Is(err, localclient.ErrNotFound):
			fmt.Fprintf(d.Err, "no headless session named %q\n", name)
			return exitNoHeadless
		default:
			fmt.Fprintf(d.Err, "failed to read session %q's log before sending: %v\n", name, err)
			return exitDriveFailure
		}
	}

	if err := d.Client.SendHeadless(name, prompt); err != nil {
		switch {
		case errors.Is(err, localclient.ErrBusy):
			fmt.Fprintf(d.Err, "session %q is busy with an in-flight turn; retry when it is idle\n", name)
			return exitSendBusy
		case errors.Is(err, localclient.ErrNotFound):
			fmt.Fprintf(d.Err, "no headless session named %q\n", name)
			return exitNoHeadless
		default:
			fmt.Fprintln(d.Err, "failed to send message:", err)
			return exitDriveFailure
		}
	}

	code := consumeResponse(ctx, d, name, start, responseFile, verbose)

	if d.Signals != nil && ctx.Err() != nil {
		// A killed send must not strand the in-flight turn (mirrors claude_session.py's
		// KeyboardInterrupt → _kill_process). Fire the interrupt best-effort and exit 130.
		_ = d.Client.InterruptHeadless(name)
		fmt.Fprintln(d.Err, "Interrupted.")
		return exitSendKilled
	}
	return code
}

// logEnd reads the session's response stream once, bounded and printing nothing, and returns the
// offset after its last log or message frame: where the turn about to be sent begins. waitMs=0 is
// enough, because the worker replays the log up to its current size before the bound ends the stream;
// it then ends on the last turn's buffered result, or on `incomplete` when no turn has finished. An
// empty log carries no frame, so its end is 0. A stream that closes before either is an error.
func logEnd(ctx context.Context, d DriveDeps, name string) (int, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	waitMs := 0
	stream, err := d.Client.StreamResponse(ctx, name, &waitMs, 0)
	if err != nil {
		return 0, err
	}
	end := 0
	for ev := range stream {
		switch ev.Kind {
		case localclient.ResponseEventLog:
			end = ev.Log.Offset
		case localclient.ResponseEventMessage:
			end = ev.Message.Offset
		case localclient.ResponseEventResult, localclient.ResponseEventIncomplete:
			return end, nil
		}
	}
	return 0, errors.New("the response stream closed before the end of the log")
}

// consumeResponse opens the response SSE at offset and drives stdout/stderr to the terminal result,
// reconnecting with the last-seen offset on a dropped stream (no lost / duplicated lines — the offset
// is the on-disk cursor). A persistent failure (repeated no-progress opens/drops) exits nonzero rather
// than hanging. It returns the send exit code.
func consumeResponse(ctx context.Context, d DriveDeps, name string, offset int, responseFile string, verbose bool) int {
	attempts := 0
	for {
		if ctx.Err() != nil {
			return exitDriveFailure // cancelled (killed) — the caller overrides to 130
		}
		stream, err := d.Client.StreamResponse(ctx, name, nil, offset)
		if err != nil {
			if ctx.Err() != nil {
				return exitDriveFailure
			}
			attempts++
			if attempts > maxStreamAttempts {
				fmt.Fprintln(d.Err, "failed to open response stream:", err)
				return exitDriveFailure
			}
			d.Sleep(reconnectBackoff)
			continue
		}

		gotResult, result, progressed := drainStream(d, stream, verbose, &offset)
		if gotResult {
			return writeResult(d, result, responseFile)
		}
		if ctx.Err() != nil {
			return exitDriveFailure // cancelled (killed) — the caller overrides to 130
		}
		// The stream dropped without a terminal result → reconnect at the last offset. Reset the
		// attempt counter when the last connection made progress so a long-but-flaky turn is not
		// abandoned; a run of no-progress drops trips the ceiling.
		if progressed {
			attempts = 0
		} else {
			attempts++
		}
		if attempts > maxStreamAttempts {
			fmt.Fprintf(d.Err, "lost contact with session %q before it answered; the turn may still be running — run `kc session status %s` to check\n", name, name)
			return exitDriveFailure
		}
		d.Sleep(reconnectBackoff)
	}
}

// drainStream consumes one open response stream to its close (the channel closes on the terminal
// result, a drop, or a context cancel), printing each condensed log line to stderr under verbose and
// advancing offset past the last-seen log or message frame; a message frame prints nothing. It
// returns the terminal result (if any), and whether this connection made progress (saw any event) so
// the reconnect loop can distinguish a productive drop from a dead one.
func drainStream(d DriveDeps, stream <-chan localclient.ResponseEvent, verbose bool, offset *int) (bool, contracts.ResultEvent, bool) {
	progressed := false
	for ev := range stream {
		progressed = true
		switch ev.Kind {
		case localclient.ResponseEventLog:
			if verbose {
				fmt.Fprintln(d.Err, ev.Log.Line)
			}
			*offset = ev.Log.Offset
		case localclient.ResponseEventMessage:
			*offset = ev.Message.Offset
		case localclient.ResponseEventResult:
			return true, ev.Result, true
		case localclient.ResponseEventIncomplete:
			// The unbounded send never sends waitMs, so the worker never emits `incomplete`; ignore it.
		}
	}
	return false, contracts.ResultEvent{}, progressed
}

// writeResult writes the terminal turn result: the response text to stdout (or --response-file), or a
// nonzero exit with an honest stderr line for an error / interrupted turn (mirrors claude_session.py:
// on a non-zero turn the text goes to stderr and the response file is NOT written).
func writeResult(d DriveDeps, result contracts.ResultEvent, responseFile string) int {
	text := ""
	if result.Result != nil {
		text = *result.Result
	}
	if result.Interrupted != nil && *result.Interrupted {
		fmt.Fprintln(d.Err, "the turn was interrupted before completing")
		return exitDriveFailure
	}
	if result.IsError != nil && *result.IsError {
		if text != "" {
			fmt.Fprintln(d.Err, text)
		}
		return exitDriveFailure
	}
	if responseFile != "" {
		if err := d.WriteFile(responseFile, []byte(text), 0o644); err != nil {
			fmt.Fprintln(d.Err, "failed to write response file:", err)
			return exitDriveFailure
		}
		return 0
	}
	fmt.Fprintln(d.Out, text)
	return 0
}

// Interrupt resolves a headless session's in-flight turn as interrupted (CT-06). Headless-only: an
// interactive / unknown name is a nonzero exit that never acts.
func Interrupt(d DriveDeps, name string) int {
	if _, ok, code := requireHeadless(d, name, "interrupt"); !ok {
		return code
	}
	if err := d.Client.InterruptHeadless(name); err != nil {
		if errors.Is(err, localclient.ErrNotFound) {
			fmt.Fprintf(d.Err, "no headless session named %q\n", name)
			return exitNoHeadless
		}
		fmt.Fprintln(d.Err, "failed to interrupt session:", err)
		return exitDriveFailure
	}
	return 0
}

// Status renders the unified status snapshot for either kind (CT-29). Human-readable by default;
// --output=json emits the StatusSnapshot contract shape verbatim.
func Status(d DriveDeps, name string, jsonOutput bool) int {
	snap, err := d.Client.StatusSession(name)
	if err != nil {
		if errors.Is(err, localclient.ErrNotFound) {
			fmt.Fprintf(d.Err, "no session named %q\n", name)
			return exitNoHeadless
		}
		fmt.Fprintln(d.Err, "failed to get session status:", err)
		return exitDriveFailure
	}
	if jsonOutput {
		enc := json.NewEncoder(d.Out)
		enc.SetIndent("", "  ")
		if err := enc.Encode(snap); err != nil {
			fmt.Fprintln(d.Err, "failed to encode status:", err)
			return exitDriveFailure
		}
		return 0
	}
	renderStatus(d.Out, snap, d.Now())
	return 0
}

// End tears a session down (both kinds, CT-25). Idempotent: an unknown name is a 204 no-op → 0.
func End(d DriveDeps, name string) int {
	if err := d.Client.EndSession(name); err != nil {
		fmt.Fprintln(d.Err, "failed to end session:", err)
		return exitDriveFailure
	}
	return 0
}

// requireHeadless fetches the unified status and confirms the name is a headless session, so
// send/interrupt act ONLY on a headless target and print an honest, distinct line otherwise: an
// unknown name and an interactive name both map to exitNoHeadless with different messages, and the op
// never touches the message/interrupt endpoint for a non-headless name ("never acts").
func requireHeadless(d DriveDeps, name, op string) (contracts.StatusSnapshot, bool, int) {
	snap, err := d.Client.StatusSession(name)
	if err != nil {
		if errors.Is(err, localclient.ErrNotFound) {
			fmt.Fprintf(d.Err, "no session named %q\n", name)
			return snap, false, exitNoHeadless
		}
		fmt.Fprintln(d.Err, "failed to look up session:", err)
		return snap, false, exitDriveFailure
	}
	if snap.Mode != contracts.SessionModeHeadless {
		fmt.Fprintf(d.Err, "%q is an interactive session; %s is headless-only\n", name, op)
		return snap, false, exitNoHeadless
	}
	return snap, true, 0
}

// readPrompt reads the send prompt from --prompt-file or stdin (mirrors claude_session.py's
// _read_prompt): a --prompt-file that cannot be read is a fatal error; stdin on a real TTY (no
// redirect) is the "no prompt provided" error; a piped / redirected stdin is read whole.
func readPrompt(d DriveDeps, promptFile string) (string, error) {
	if promptFile != "" {
		b, err := d.ReadFile(promptFile)
		if err != nil {
			return "", fmt.Errorf("cannot read prompt file %q: %w", promptFile, err)
		}
		return string(b), nil
	}
	if d.StdinIsTTY() {
		return "", errors.New("no prompt provided: use --prompt-file or pipe a prompt via stdin")
	}
	b, err := io.ReadAll(d.In)
	if err != nil {
		return "", fmt.Errorf("failed to read prompt from stdin: %w", err)
	}
	return string(b), nil
}

// renderStatus writes the human-readable status render (CT-29): a shared header (name / mode / state /
// cwd / relative last-activity / title) then, for a headless session, the load-bearing headless
// facts. Every field it reads exists on the flat StatusSnapshot.
func renderStatus(w io.Writer, s contracts.StatusSnapshot, now time.Time) {
	fmt.Fprintf(w, "Session:       %s\n", s.Name)
	fmt.Fprintf(w, "Mode:          %s\n", s.Mode)
	fmt.Fprintf(w, "State:         %s\n", stateLine(s))
	fmt.Fprintf(w, "Directory:     %s\n", displayCwd(s.Cwd))
	fmt.Fprintf(w, "Last activity: %s\n", humanize(s.LastActivityAt, now))
	fmt.Fprintf(w, "Title:         %s\n", s.Title)
	if s.Mode != contracts.SessionModeHeadless {
		return
	}
	if s.Status != nil {
		fmt.Fprintf(w, "Status:        %s\n", *s.Status)
	}
	if s.Turn != nil {
		fmt.Fprintf(w, "Turn:          %d\n", *s.Turn)
	}
	if s.SessionId != nil && *s.SessionId != "" {
		fmt.Fprintf(w, "Session ID:    %s\n", *s.SessionId)
	}
	if s.Agent != nil && *s.Agent != "" {
		fmt.Fprintf(w, "Agent:         %s\n", *s.Agent)
	}
	if s.Model != nil && *s.Model != "" {
		fmt.Fprintf(w, "Model:         %s\n", *s.Model)
	}
}

// stateLine is the header's running indicator: a headless session shows `Working` while a turn is in
// flight (status busy) else its plain status; an interactive session shows `Connected` when a tmux
// client is attached else `Not connected`.
func stateLine(s contracts.StatusSnapshot) string {
	if s.Mode == contracts.SessionModeHeadless {
		if s.Status != nil && *s.Status == contracts.HeadlessStatusBusy {
			return "Working"
		}
		if s.Status != nil {
			return string(*s.Status)
		}
		return "unknown"
	}
	if s.Attached != nil && *s.Attached {
		return "Connected"
	}
	return "Not connected"
}
