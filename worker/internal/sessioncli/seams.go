package sessioncli

import (
	"os"
	"os/exec"
	"syscall"
	"unsafe"

	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// Linux termios ioctl request numbers (stdlib syscall does not export them on all platforms;
// the worker ships as a static linux binary, so the Linux values are pinned here).
const (
	tcgets = 0x5401 // TCGETS
	tcsets = 0x5402 // TCSETS
)

// escTimeoutDecisecs is the inter-byte timeout (in tenths of a second, the VTIME unit) used when
// disambiguating a lone Esc from an arrow-key escape sequence: after ESC the reader waits this
// long for a follow-up byte before deciding the Esc was lone. 1 (=100ms) is comfortably longer
// than the back-to-back bytes a real terminal emits for an arrow sequence, yet short enough that
// a lone Esc registers without a perceptible pause.
const escTimeoutDecisecs = 1

// NewDeps wires the production seams: the real localhost client, an ANSI-escape key-reader over
// os.Stdin in raw mode, the stdout/stderr writers, the tmux-attach exec (replacing the process
// image), and the stdlib-only TTY detector. The decision logic in cli.go is what tests cover;
// these seams are exercised live (LV-02) — real tmux attach + a real terminal cannot be
// sandbox-verified.
func NewDeps() Deps {
	rk := &rawKeyReader{in: os.Stdin}
	return Deps{
		Client:  localclient.New(),
		ReadKey: rk.readKey,
		Out:     os.Stdout,
		Err:     os.Stderr,
		// Attach restores the cooked terminal before handing it to tmux attach so the resumed
		// shell behaves normally; on a clean Esc/Exit (no attach) the deferred Close restores it.
		Attach: func(name string) error {
			rk.restore()
			return attachTmux(name)
		},
		IsTTY: isTTY,
	}
}

// isTTY reports whether stdin is a real terminal, the stdlib idiom: a character device has the
// os.ModeCharDevice bit set. No new dependency (no golang.org/x/term).
func isTTY() bool {
	info, err := os.Stdin.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
}

// attachTmux replaces the current process image with `tmux attach -t <name>` so the operator's
// terminal becomes the tmux client directly (syscall.Exec; it does not return on success).
func attachTmux(name string) error {
	bin, err := exec.LookPath("tmux")
	if err != nil {
		return err
	}
	argv := []string{"tmux", "attach", "-t", name}
	return syscall.Exec(bin, argv, os.Environ())
}

// rawKeyReader parses keystrokes from a terminal in raw mode, mapping the ANSI escape
// sequences for the arrow keys + Enter/Esc onto Key values. It puts the terminal into raw mode
// on first read and restores it when the process exits (the modes are short-lived; on a
// successful attach the process image is replaced, on exit the deferred restore in run() / the
// kernel restores the tty). A lone Esc is delivered promptly via a VTIME inter-byte timeout
// (readByteTimed), never blocking for the next key. Stdlib-only — raw mode via the termios
// syscalls, no golang.org/x/term.
//
// LV-02: this production raw-mode reader is exercised on a real terminal (not sandbox-verifiable);
// the tested decision logic in cli.go receives already-classified Key tokens and is unaffected.
type rawKeyReader struct {
	in    *os.File
	raw   bool
	saved syscall.Termios
}

// readKey reads and classifies the next key. Esc is disambiguated from an escape sequence with a
// short inter-byte TIMEOUT read: a lone ESC (no following bytes within escTimeoutDecisecs) is
// delivered promptly as KeyEsc — Esc is a spec'd exit key and must register without waiting for
// another key. ESC '[' 'A' .. 'D' (or 'O' X) are the arrow keys.
func (r *rawKeyReader) readKey() (Key, error) {
	if err := r.ensureRaw(); err != nil {
		return KeyOther, err
	}
	b, err := r.readByte()
	if err != nil {
		return KeyOther, err
	}
	switch b {
	case '\r', '\n':
		return KeyEnter, nil
	case 0x1b: // ESC — maybe a lone Esc, maybe the start of an arrow sequence (ESC [ X).
		// Read the rest of the sequence under a short timeout: a lone Esc yields no follow-up
		// byte before the timeout (readByteTimed returns ok=false) and is delivered as KeyEsc
		// immediately, never blocking for the next keypress.
		next, ok, err := r.readByteTimed()
		if err != nil {
			return KeyOther, err
		}
		if !ok || (next != '[' && next != 'O') {
			return KeyEsc, nil
		}
		final, ok, err := r.readByteTimed()
		if err != nil {
			return KeyOther, err
		}
		if !ok {
			return KeyEsc, nil
		}
		switch final {
		case 'A':
			return KeyUp, nil
		case 'B':
			return KeyDown, nil
		default:
			return KeyOther, nil
		}
	default:
		return KeyOther, nil
	}
}

func (r *rawKeyReader) readByte() (byte, error) {
	var buf [1]byte
	if _, err := r.in.Read(buf[:]); err != nil {
		return 0, err
	}
	return buf[0], nil
}

// readByteTimed reads the next byte under a short inter-byte timeout (VMIN=0, VTIME>0). It
// returns ok=false (no error) when the read times out with no byte available — the signal that
// the ESC just read was a lone Esc, not the prefix of an arrow sequence. It always restores the
// blocking VMIN=1/VTIME=0 mode before returning so the next readKey blocks for a keystroke as
// usual.
func (r *rawKeyReader) readByteTimed() (byte, bool, error) {
	if err := r.setTimedRead(true); err != nil {
		return 0, false, err
	}
	defer func() { _ = r.setTimedRead(false) }()
	var buf [1]byte
	n, err := r.in.Read(buf[:])
	if err != nil {
		return 0, false, err
	}
	if n == 0 {
		return 0, false, nil // timed out: no follow-up byte -> lone Esc
	}
	return buf[0], true, nil
}

// ensureRaw puts the terminal into raw mode once (so arrow keys arrive un-cooked). It is a
// no-op after the first successful call.
func (r *rawKeyReader) ensureRaw() error {
	if r.raw {
		return nil
	}
	fd := r.in.Fd()
	var termios syscall.Termios
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tcgets, uintptr(unsafe.Pointer(&termios))); errno != 0 {
		return errno
	}
	r.saved = termios
	raw := termios
	raw.Lflag &^= syscall.ICANON | syscall.ECHO
	raw.Cc[syscall.VMIN] = 1
	raw.Cc[syscall.VTIME] = 0
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tcsets, uintptr(unsafe.Pointer(&raw))); errno != 0 {
		return errno
	}
	r.raw = true
	return nil
}

// setTimedRead switches the raw terminal between the blocking read mode (VMIN=1, VTIME=0 — block
// for one byte) and the timed read mode (VMIN=0, VTIME=escTimeoutDecisecs — return after the
// timeout even with no byte, so a lone Esc does not block). It preserves the raw Lflag captured
// in ensureRaw; only the VMIN/VTIME control chars change. A no-op-safe error is returned if the
// ioctl fails.
func (r *rawKeyReader) setTimedRead(timed bool) error {
	fd := r.in.Fd()
	mode := r.saved
	mode.Lflag &^= syscall.ICANON | syscall.ECHO
	if timed {
		mode.Cc[syscall.VMIN] = 0
		mode.Cc[syscall.VTIME] = escTimeoutDecisecs
	} else {
		mode.Cc[syscall.VMIN] = 1
		mode.Cc[syscall.VTIME] = 0
	}
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, fd, tcsets, uintptr(unsafe.Pointer(&mode))); errno != 0 {
		return errno
	}
	return nil
}

// restore puts the terminal back into the cooked mode captured before raw mode was entered. It
// is a no-op when raw mode was never entered. Called before exec'ing tmux attach (and worth
// calling on a clean exit).
func (r *rawKeyReader) restore() {
	if !r.raw {
		return
	}
	fd := r.in.Fd()
	saved := r.saved
	_, _, _ = syscall.Syscall(syscall.SYS_IOCTL, fd, tcsets, uintptr(unsafe.Pointer(&saved)))
	r.raw = false
}
