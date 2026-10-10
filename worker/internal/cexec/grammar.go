package cexec

import (
	"errors"
	"fmt"
)

// usageText is the SINGLE source for cexec's usage/help string. It is rendered by both the cobra
// `cexec` command's Long/usage (so `kc help cexec` and the leading-help short-circuit print the
// same text) and the Q2 leading-`-h`/`--help` path in Run. Keep it the only place this text lives.
const usageText = `cexec runs a command in a sibling tool container in the same env pod.

Usage:
  cexec [-t|-T] <container> [-s | <command> [args…]]
  kc cexec [-t|-T] <container> [-s | <command> [args…]]

Flags:
  -t  force a PTY on (interactive TUIs); the local terminal goes raw and is restored on exit.
  -T  force a PTY off, even with both streams on a terminal.
  -s  read the script body from stdin (mutually exclusive with a command).
  --  terminate cexec's flags so a remote command may start with a dash.

By default cexec allocates a PTY exactly when both its stdin and its stdout are terminals, as ssh
does; -s never allocates one. Without a PTY the command gets your own stdin, stdout and stderr, not
copies: a pipe or a file stays that pipe or file and its bytes arrive unchanged, and a stream that is
your terminal stays your terminal — so under -T, or with only stdin piped, a stdout on your terminal
is still a tty to the command.

With no command, cexec opens a shell in the tool the way ssh host does: the remote command defaults
to bash and the PTY rule is unchanged, so at a terminal you get an interactive shell and with stdin
piped (echo ls | cexec <container>) that shell runs what it reads.

Everything after the container is passed to the tool EXACTLY as given, like kubectl exec: each
argument is preserved verbatim (quoting survives), so sh -c 'cd web && npm run build' does what it
says. Expansion of ~, $VARS and globs happens in YOUR shell before cexec runs; for remote shell
features (compound commands, remote-side globs) use sh -c '…', or -s to feed a whole script on
stdin. A bare compound string without sh -c (cexec <container> 'cd web && npm run build') is a
single argument — the tool will look for a command literally named that, and fail.

The command travels over the target container's exec socket, so the containers you can reach are
exactly the tool sidecars that run the exec daemon; naming any other container fails as a usage
error. It runs under bash -lc in the target container. The cwd and the CALLING container's
environment are applied to the remote process directly — never written into the command line — and
the environment is a LAYER over the tool container's own: it carries the calling container's
ambient vars — the dev container's when typed there, that sidecar's own when typed inside a tool
sidecar, which holds no GH_TOKEN and none of your secrets — minus the KUBECODER_* platform vars
(the controller sets those on the tool sidecar directly) and a curated denylist (PATH and other
bookkeeping, k8s service-links, toolchain-poisoning vars), so the tool image's own PATH and
toolchain still win. When the target declares an activation wrapper it is prepended to the command,
and a cheap on-connect preflight warns on parity gaps (no passwd entry, unwritable HOME — muted for
a tool that declares skip-parity) and fails when a declared wrapper can't be run.`

// Usage returns cexec's usage/help text — the single shared source for the cobra command's
// Long/usage and the leading-help short-circuit (Q2).
func Usage() string { return usageText }

// errHelp is the distinguished sentinel parse returns for a LEADING `-h`/`--help` at the container
// position (no container yet — a help request). Run maps it to printing Usage() to stdout and
// returning 0. A `-h`/`--help` AFTER the container is a normal remote-command token and is never
// recognised here (WK-08).
var errHelp = errors.New("cexec: help requested")

// Invocation is the parsed, validated result of the cexec CLI grammar (the pure output of
// parse). A usage error is returned as a separate error from parse, never encoded here.
type Invocation struct {
	// Container is the first non-flag token — the target sibling container (required).
	Container string
	// RemoteArgv is everything from the first remote-command word on, captured VERBATIM
	// (never re-interpreted as a cexec flag). Empty for the -s form; defaulted to the login
	// shell when the command form carries no command at all.
	RemoteArgv []string
	// ScriptStdin is the -s flag: read the script body from stdin instead of a remote command.
	ScriptStdin bool
	// PTYForce is the -t/-T flag: &true forces a PTY on, &false forces it off, nil lets the
	// default (PTY iff both stdin and stdout are TTYs) decide.
	PTYForce *bool
}

// parse turns the cexec argv (os.Args[2:] — everything after `cexec`) into an Invocation, per
// the D079/A2 grammar:
//
//   - cexec's own flags -t/-T/-s are recognized BEFORE the container token OR in the flag-cluster
//     IMMEDIATELY after it (so `cexec -t c …`, `cexec c -t …`, and `cexec c -s` all parse — WK-02).
//   - the first non-flag token is the container.
//   - everything from the first remote-command word on is the remote command, captured verbatim
//     and never re-interpreted as a flag (so `cexec c idf.py build` works — WK-01).
//   - a `--` token after the container terminates flag parsing: every subsequent token (incl. a
//     dash-leading one) is the remote command verbatim (the documented escape for a remote command
//     whose first word begins with a dash).
//   - the command form with no command at all defaults RemoteArgv to the login shell, so
//     `cexec <container>` opens a shell the way `ssh host` does.
//
// Usage errors (the caller maps them to exit 255): no container token; -s with a non-empty remote
// command (A3 mutual-exclusion); -t together with -s (A3); an unknown flag before the command.
func parse(argv []string) (Invocation, error) {
	var inv Invocation
	i := 0

	// Phase 1: leading flag-cluster before the container. A dash-leading token here is either a
	// known cexec flag or an unknown-flag usage error — a container name is never dash-leading
	// (it is a DNS label), so the first NON-dash token is the container.
	for ; i < len(argv); i++ {
		tok := argv[i]
		// Q2: a LEADING `-h`/`--help` (no container yet) is a help request — recognised here, before
		// applyFlag, so it never reaches the unknown-flag path. A `-h`/`--help` AFTER the container is
		// a normal remote-command token (phase 2 / RemoteArgv), never a help request (WK-08).
		if tok == "-h" || tok == "--help" {
			return Invocation{}, errHelp
		}
		if tok == "--" {
			return Invocation{}, fmt.Errorf("missing container: a container name is required before `--`")
		}
		if !isDashLeading(tok) {
			break
		}
		if err := applyFlag(&inv, tok); err != nil {
			return Invocation{}, err
		}
	}

	// The first non-flag token is the container.
	if i >= len(argv) {
		return Invocation{}, fmt.Errorf("missing container: usage: cexec [-t|-T] <container> [-s | <command> [args…]]")
	}
	inv.Container = argv[i]
	i++

	// Phase 2: the flag-cluster IMMEDIATELY after the container, until the first non-flag token,
	// a `--` terminator, or the end of argv.
	for ; i < len(argv); i++ {
		tok := argv[i]
		if tok == "--" {
			i++ // consume the terminator; everything after is the remote command verbatim.
			break
		}
		if !isFlag(tok) {
			break
		}
		if err := applyFlag(&inv, tok); err != nil {
			return Invocation{}, err
		}
	}

	// Everything remaining is the remote command, captured verbatim.
	if i < len(argv) {
		inv.RemoteArgv = append([]string(nil), argv[i:]...)
	}

	if err := validate(inv); err != nil {
		return Invocation{}, err
	}

	// A bare `cexec <container>` is the ssh reading — it opens the login shell. The default is
	// applied AFTER validate so it can never manufacture the `-s`-plus-command usage error.
	if !inv.ScriptStdin && len(inv.RemoteArgv) == 0 {
		inv.RemoteArgv = []string{loginShell}
	}
	return inv, nil
}

// isFlag reports whether a token is one of cexec's own flags (-t/-T/-s). Used in the post-container
// flag-cluster, where the first NON-cexec-flag token (dash-leading or not) starts the remote
// command — so a dash-leading token there that isn't a known cexec flag is a remote-command word,
// not an error.
func isFlag(tok string) bool {
	switch tok {
	case "-t", "-T", "-s":
		return true
	default:
		return false
	}
}

// isDashLeading reports whether a token occupies the flag position (it starts with a dash). Used
// in the leading pre-container phase, where the container is never dash-leading, so any dash token
// must be a known cexec flag or an unknown-flag usage error (rejected by applyFlag). A bare "-"
// (a conventional stdin placeholder) is NOT a flag.
func isDashLeading(tok string) bool {
	return len(tok) > 1 && tok[0] == '-'
}

// applyFlag records a recognized cexec flag onto the Invocation, or returns a usage error for an
// unknown dash-leading token in the flag position.
func applyFlag(inv *Invocation, tok string) error {
	switch tok {
	case "-t":
		t := true
		inv.PTYForce = &t
	case "-T":
		f := false
		inv.PTYForce = &f
	case "-s":
		inv.ScriptStdin = true
	default:
		return fmt.Errorf("unknown flag %q (use `--` before a remote command that starts with a dash)", tok)
	}
	return nil
}

// validate enforces the A3 mutual-exclusion rules over a fully-parsed Invocation.
func validate(inv Invocation) error {
	if inv.ScriptStdin && len(inv.RemoteArgv) > 0 {
		return fmt.Errorf("`-s` cannot be combined with a remote command (it reads the script from stdin)")
	}
	if inv.ScriptStdin && inv.PTYForce != nil && *inv.PTYForce {
		return fmt.Errorf("`-t` cannot be combined with `-s` (`-s` consumes stdin as the script)")
	}
	return nil
}
