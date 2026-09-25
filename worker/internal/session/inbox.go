package session

// inbox.go and config.DefaultClaudeInboxDir are the only places in the worker that know Claude
// Code's cross-session inbox: the Unix socket every running `claude` listens on for messages from
// other sessions, which process's socket belongs to a KubeCoder session, and the line the socket
// accepts. None of it is documented by Claude Code — the path and the line were read from the
// 2.1.282 bundle and proved live on that version — so nothing else may depend on any of it.

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// InboxSender is the sender name every delivered message carries; the receiving Claude shows it as
// the message's origin.
const InboxSender = "kubecoder"

// inboxTimeout bounds the connect and the write. The socket is local and answers nothing, so a live
// listener takes the line at once.
const inboxTimeout = 2 * time.Second

var (
	// ErrSessionUnavailable is returned for a tracked session that cannot take a message now: its
	// tmux session is not alive (stopped, or not yet restored), or its Claude is not listening on its
	// inbox socket (not yet up, or not yet bound). A later delivery may succeed.
	ErrSessionUnavailable = errors.New("session cannot take a message now")
	// ErrNotInteractive is returned for a headless session's name: a headless session has no inbox.
	ErrNotInteractive = errors.New("not an interactive session")
)

// IsSessionUnavailable reports whether err is the session-unavailable sentinel.
func IsSessionUnavailable(err error) bool { return errors.Is(err, ErrSessionUnavailable) }

// IsNotInteractive reports whether err is the not-interactive sentinel.
func IsNotInteractive(err error) bool { return errors.Is(err, ErrNotInteractive) }

// inboxEnvelope is the one JSON object the inbox takes per line: a user message, as Claude Code's own
// stream-json input spells one.
type inboxEnvelope struct {
	Type    string       `json:"type"`
	Message inboxMessage `json:"message"`
}

type inboxMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// inboxLine renders text as the newline-terminated line the inbox accepts: a user envelope whose
// content is Claude Code's cross-session wrapper. from-mode="bypass" is the permission mode every
// KubeCoder-launched interactive session runs in (BuildClaudeCommand passes
// --dangerously-skip-permissions); a receiver whose mode differs holds the message for its user's
// approval. The text goes in verbatim and HTML escaping is off, so the line carries `<` and `>` as
// themselves.
func inboxLine(text string) []byte {
	content := "<cross-session-message from-name=\"" + InboxSender + "\" from-mode=\"bypass\">\n" +
		text + "\n</cross-session-message>"
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	// A struct of two strings always marshals.
	_ = enc.Encode(inboxEnvelope{Type: "user", Message: inboxMessage{Role: "user", Content: content}})
	return buf.Bytes()
}

// inboxSocket is the inbox socket of the Claude process with the given pid.
func inboxSocket(dir string, pid int) string {
	return filepath.Join(dir, strconv.Itoa(pid)+".sock")
}

// writeInbox writes one line to the inbox socket at path. The socket sends no receipt, so a nil
// return means the line was written, not that Claude read it.
func writeInbox(path string, line []byte) error {
	conn, err := net.DialTimeout("unix", path, inboxTimeout)
	if err != nil {
		return err
	}
	defer conn.Close()
	if err := conn.SetWriteDeadline(time.Now().Add(inboxTimeout)); err != nil {
		return err
	}
	_, err = conn.Write(line)
	return err
}

// TmuxPanePid returns the pid of the process in the named tmux session's first pane — the pane the
// launch line runs `claude` in. That line `exec`s claude, so the pane's pid IS Claude's, and it
// changes every time Claude is relaunched in the session; it is read per delivery and never kept.
// Claude Code's own ~/.claude/sessions registry is no substitute: it is the fleet's shared home, so
// its rows collide across pods (claudestatus.go).
//
// The target carries a trailing colon: list-panes reads `-t` as a window, and a bare `=claude` that
// names no window resolves to some other session's panes (tmux 3.5a) — `=claude:` is the session
// named exactly claude or nothing.
func TmuxPanePid(name string) (int, error) {
	out, err := exec.Command("tmux", "list-panes", "-s", "-t", TmuxTarget(name)+":", "-F", "#{pane_pid}").Output()
	if err != nil {
		return 0, err
	}
	first, _, _ := strings.Cut(string(out), "\n")
	return strconv.Atoi(strings.TrimSpace(first))
}

// DeliverMessage writes text into the named interactive session's Claude inbox, from InboxSender.
// It is generic: the text is the caller's. It does not wait for the receiver to go idle — a session
// mid-turn takes the message at its next tool step.
//
// ErrUnknownSession for a name the registry does not track; ErrSessionUnavailable (wrapping the
// cause) when the session's pane or its socket cannot be reached. The coordinator answers a headless
// name before it gets here. The registry is read under m.mu; tmux and the socket are reached off it.
func (m *Manager) DeliverMessage(name, text string) error {
	if !m.tracked(name) {
		return ErrUnknownSession
	}
	pid, err := m.launcher.TmuxPanePid(name)
	if err != nil {
		return fmt.Errorf("%w: no pane: %v", ErrSessionUnavailable, err)
	}
	if err := writeInbox(inboxSocket(m.cfg.ClaudeInboxDir, pid), inboxLine(text)); err != nil {
		return fmt.Errorf("%w: %v", ErrSessionUnavailable, err)
	}
	return nil
}

// tracked reports whether the registry holds a row for name.
func (m *Manager) tracked(name string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return findIndex(m.read(), name) >= 0
}
