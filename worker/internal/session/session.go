// Package session holds the shared helpers for Claude's tmux sessions: the multi-session
// runtime-state registry, the in-memory started-session report holder the SessionStart hook
// feeds, and the tmux-liveness seam (D041/D061).
//
// The worker is the SOLE writer of the registry file (runtime-state.json), and the registry is
// the SOLE durable occupant of the worker's private state dir (StateDir, a fixed path NOT under
// the shared /work workspace). The SessionStart hook no longer writes a marker file: it POSTs a
// started-session report to the worker's localhost surface and the daemon folds its authoritative
// sessionId + cwd + lastActivityAt into the registry under its own atomic write.
package session

import (
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

// TmuxSession is the first (lowest-free) registry name.
const TmuxSession = "claude"

// stateDir is the worker's private on-disk state directory. It is a FIXED literal path (the
// cross-half contract with the controller, which provisions/chowns/mounts the per-env
// <env-id>/state directory there) — NOT under the shared /work workspace and NOT read from any
// env var. It is a package var ONLY so tests override it to a t.TempDir() (no test ever touches
// the real path); production never reassigns it.
var stateDir = "/var/lib/kubecoder-worker"

// RegistryPath returns the worker's runtime-state.json registry path under the private state dir.
func RegistryPath() string {
	return filepath.Join(stateDir, "runtime-state.json")
}

// HeadlessLogsSubdir is the dedicated subdirectory under the private state dir that holds the
// headless engine's condensed logs (slice 075). It is the SOLE headless occupant of the state dir;
// runtime-state.json remains the SOLE durable occupant of the state-dir ROOT (there are no marker
// files). Keeping the logs in their own subdir means the boot orphan-sweep targets ONLY this subdir
// and can never touch or race the durable registry in the root.
const HeadlessLogsSubdir = "headless-logs"

// HeadlessLogDir returns the headless condensed-log directory under the private state dir. It rides
// on the same stateDir var SetStateDir overrides, so a test's UseStateDir redirects the headless
// logs into its t.TempDir() alongside the registry (never the real /var/lib/kubecoder-worker).
func HeadlessLogDir() string {
	return filepath.Join(stateDir, HeadlessLogsSubdir)
}

// SetStateDir overrides the private state-dir path. It exists SOLELY so tests point the registry at
// a t.TempDir() (no test ever touches the real /var/lib/kubecoder-worker); production never calls
// it. Callers that override it should restore the prior value (returned) on cleanup.
func SetStateDir(dir string) (previous string) {
	previous = stateDir
	stateDir = dir
	return previous
}

// EnvVarSessionName is the env var the worker injects into the tmux session environment at
// launch so the SessionStart hook can key its started-session report by the worker-chosen
// session name (the report correlates to the registry slot by this name).
const EnvVarSessionName = "KUBECODER_SESSION_NAME"

// ReservedEnvPrefix is the environment's own env-var namespace: the worker injects
// EnvVarSessionName at launch, and the pod carries KUBECODER_ENV_TOKEN, KUBECODER_CONTROL_TOKEN and
// KUBECODER_CONTROLLER_URL. A headless create's pass-through env refuses the whole prefix, not the
// four names — in `kc` and in the worker's create route alike.
const ReservedEnvPrefix = "KUBECODER_"

// TmuxTarget builds the EXACT-match tmux target token for a session name. tmux's `-t <name>`
// PREFIX-matches when the exact name is absent (so `-t claude` would resolve to `claude-2`); a
// target beginning with `=` disables that prefix/pattern matching and selects only the session
// named exactly <name>. Every `-t` targeting site (has-session, kill-session, attach) must use
// this so an op on a name never crosses a name that extends it (#39). Exported so the sessioncli
// attach site shares this single source of truth for the exact-match form.
func TmuxTarget(name string) string {
	return "=" + name
}

// runTmux runs a tmux subcommand. It is a package var (mirroring the TmuxSessionAlive seam style)
// so the manager tests can drive the kill sequencing without a real binary; the argv it receives is
// proved against real tmux in session_test.go.
var runTmux = func(args ...string) error {
	return exec.Command("tmux", args...).Run()
}

// TmuxSessionAlive reports whether the named tmux session exists. It targets the session by its
// EXACT name (TmuxTarget) so a liveness check for `claude` never matches `claude-2`. It is a
// package var so tests can replace it with a scripted fake (and the boot-status reporter,
// launcher skip-if-alive, manager monitor/restore/list all share this one seam).
var TmuxSessionAlive = func(name string) bool {
	cmd := exec.Command("tmux", "has-session", "-t", TmuxTarget(name))
	return cmd.Run() == nil
}

// AttachedTmuxSessions returns the set of tmux session names that currently have a client attached.
// This is the SINGLE definition of that query: the daemon reaches it through the launcher's
// TmuxAttached seam, and `kc session`'s reconnect picker through Deps.AttachedNames, which
// sessioncli.NewDeps wires straight to this var. It runs `tmux list-clients -F '#{client_session}'`
// (one attached session name per client row) and parses the output; on ANY error (no tmux, no server,
// no clients) it degrades to an EMPTY set — the goal is to HIDE already-attached sessions, so on doubt
// show them all rather than hide one the operator needs. It is a package var so tests replace it with
// a scripted fake, exactly as they do TmuxSessionAlive.
var AttachedTmuxSessions = func() map[string]bool {
	out, err := exec.Command("tmux", "list-clients", "-F", "#{client_session}").Output()
	if err != nil {
		return map[string]bool{}
	}
	return parseAttachedClients(string(out))
}

// tmuxClient is one row of `tmux list-clients`: the client PROCESS's pid — what a VS Code window
// claims when it reports a panel, and what the ancestry fence classifies — the client's own tmux
// NAME, which is the only token tmux addresses a client by (its tty, or `client-<pid>` for a
// control-mode client with none), and the session it is attached to, for the reap log.
type tmuxClient struct {
	pid     int
	name    string
	session string
}

// tmuxClientFormat is listTmuxClients' -F template. The separator is a space, and the session name
// comes LAST, because a session name may contain spaces while a pid and a client name (a tty path,
// or `client-<pid>` for a control-mode client) cannot: splitting on the first two spaces leaves the
// rest as the name tmux itself reports. A tab is not an option — tmux renders one as `_` on the way
// out.
const tmuxClientFormat = "#{client_pid} #{client_name} #{client_session}"

// listTmuxClients returns every currently attached tmux client. It is deliberately NOT
// AttachedTmuxSessions with more fields: that query answers a hide filter and so degrades to an empty
// set on any error ("on doubt, show them all"), whereas this one PROPAGATES the error because its
// caller is the phantom-attach reaper, which must detach nothing at all when it cannot see the client
// set rather than read a failure as "no client is attached".
func listTmuxClients() ([]tmuxClient, error) {
	out, err := exec.Command("tmux", "list-clients", "-F", tmuxClientFormat).Output()
	if err != nil {
		return nil, err
	}
	return parseTmuxClients(string(out)), nil
}

// parseTmuxClients parses tmuxClientFormat output into one tmuxClient per row, skipping blank lines
// and any row that does not carry the three fields with a numeric pid. Pure so it is unit-testable
// without exec.Command.
func parseTmuxClients(out string) []tmuxClient {
	var clients []tmuxClient
	for _, line := range strings.Split(out, "\n") {
		fields := strings.SplitN(strings.TrimSpace(line), " ", 3)
		if len(fields) != 3 {
			continue
		}
		pid, err := strconv.Atoi(fields[0])
		if err != nil {
			continue
		}
		clients = append(clients, tmuxClient{pid: pid, name: fields[1], session: fields[2]})
	}
	return clients
}

// detachTmuxClient detaches one tmux client, addressed by its client name. There is no exact-match
// `=` form to worry about as there is for a session target: tmux matches a client name outright.
func detachTmuxClient(name string) error {
	return runTmux("detach-client", "-t", name)
}

// parseAttachedClients parses `tmux list-clients -F '#{client_session}'` output into the set of
// attached session names: one name per line, blank/trailing lines skipped, the same name on multiple
// client rows deduped. Always returns a non-nil map (empty output -> empty set). Pure so it is
// unit-testable without exec.Command.
func parseAttachedClients(out string) map[string]bool {
	names := map[string]bool{}
	for _, line := range strings.Split(out, "\n") {
		if name := strings.TrimSpace(line); name != "" {
			names[name] = true
		}
	}
	return names
}

// killTmuxSession kills the named tmux session via the runTmux seam, targeting it by its EXACT
// name (TmuxTarget) so a kill of `claude` never crosses `claude-2`. Killing an absent session
// is a no-op (the stop primitive is idempotent), so the liveness guard short-circuits and a
// "session not found" exit is never reached.
func killTmuxSession(name string) error {
	if !TmuxSessionAlive(name) {
		return nil
	}
	return runTmux("kill-session", "-t", TmuxTarget(name))
}
