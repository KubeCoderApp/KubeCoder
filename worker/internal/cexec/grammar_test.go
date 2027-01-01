package cexec

import (
	"bytes"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/manual"
)

// boolPtr is a test helper for the PTYForce *bool expectations.
func boolPtr(b bool) *bool { return &b }

// TS-01: the pure grammar parser. Each case asserts the parsed Invocation fields or the usage
// error class (the caller maps a usage error to exit 255).
func TestParseGrammar(t *testing.T) {
	cases := []struct {
		name    string
		argv    []string
		want    Invocation
		wantErr bool
	}{
		{
			// TS-01-01: container-first; multi-arg remote command captured verbatim.
			name: "container then multi-arg command",
			argv: []string{"esp-idf", "idf.py", "build"},
			want: Invocation{Container: "esp-idf", RemoteArgv: []string{"idf.py", "build"}},
		},
		{
			// TS-01-02: single-string form parses to a single remote-argv element (the join
			// equivalence is asserted in cexec_test's body test).
			name: "container then single-string command",
			argv: []string{"esp-idf", "idf.py build"},
			want: Invocation{Container: "esp-idf", RemoteArgv: []string{"idf.py build"}},
		},
		{
			// TS-01-03: WK-02 exact form — flag immediately after the container.
			name: "container then -s",
			argv: []string{"esp-idf", "-s"},
			want: Invocation{Container: "esp-idf", ScriptStdin: true},
		},
		{
			// A bare container is the ssh reading: the remote command defaults to the login shell.
			name: "bare container defaults to the login shell",
			argv: []string{"esp-idf"},
			want: Invocation{Container: "esp-idf", RemoteArgv: []string{"bash"}},
		},
		{
			name: "bare container with -T still defaults to the login shell",
			argv: []string{"esp-idf", "-T"},
			want: Invocation{Container: "esp-idf", PTYForce: boolPtr(false), RemoteArgv: []string{"bash"}},
		},
		{
			// TS-01-04: flag before the container.
			name: "-t before container",
			argv: []string{"-t", "esp-idf", "bash"},
			want: Invocation{Container: "esp-idf", PTYForce: boolPtr(true), RemoteArgv: []string{"bash"}},
		},
		{
			name: "-T before container forces PTY off",
			argv: []string{"-T", "esp-idf", "bash"},
			want: Invocation{Container: "esp-idf", PTYForce: boolPtr(false), RemoteArgv: []string{"bash"}},
		},
		{
			name: "-T after container forces PTY off",
			argv: []string{"esp-idf", "-T", "ls"},
			want: Invocation{Container: "esp-idf", PTYForce: boolPtr(false), RemoteArgv: []string{"ls"}},
		},
		{
			// TS-01-05: the `--` terminator — a dash-leading remote command is captured verbatim.
			name: "-- terminator with dash-leading command",
			argv: []string{"esp-idf", "--", "-x", "foo"},
			want: Invocation{Container: "esp-idf", RemoteArgv: []string{"-x", "foo"}},
		},
		{
			// A -t before the container AND a -- terminator: the remote command after -- is verbatim,
			// the leading -t is honoured as a cexec flag.
			name: "-t before container with -- terminator",
			argv: []string{"-t", "esp-idf", "--", "-flagcmd"},
			want: Invocation{Container: "esp-idf", PTYForce: boolPtr(true), RemoteArgv: []string{"-flagcmd"}},
		},
		{
			// A flag-shaped token AFTER the command start is part of the command, never re-read as a
			// flag: `cexec c idf.py -DFOO build` keeps -DFOO verbatim.
			name: "flag-shaped token mid-command captured verbatim",
			argv: []string{"esp-idf", "idf.py", "-DFOO", "build"},
			want: Invocation{Container: "esp-idf", RemoteArgv: []string{"idf.py", "-DFOO", "build"}},
		},
		{
			// TS-01-06: -s with a remote command is the A3 mutual-exclusion usage error.
			name:    "-s with a remote command (mutual exclusion)",
			argv:    []string{"esp-idf", "-s", "idf.py", "build"},
			wantErr: true,
		},
		{
			// TS-01-07: -t -s is a usage error (do not silently drop the PTY).
			name:    "-t -s before container is a usage error",
			argv:    []string{"-t", "-s", "esp-idf"},
			wantErr: true,
		},
		{
			name:    "container then -t -s is a usage error",
			argv:    []string{"esp-idf", "-t", "-s"},
			wantErr: true,
		},
		{
			// TS-01-08: no container token.
			name:    "empty argv (no container)",
			argv:    []string{},
			wantErr: true,
		},
		{
			name:    "only a flag, no container",
			argv:    []string{"-t"},
			wantErr: true,
		},
		{
			name:    "leading -- before any container",
			argv:    []string{"--", "esp-idf"},
			wantErr: true,
		},
		{
			// An unknown flag in the leading flag position is a usage error (use -- to escape a
			// dash-leading remote command).
			name:    "unknown flag before container",
			argv:    []string{"-x", "esp-idf"},
			wantErr: true,
		},
	}

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got, err := parse(c.argv)
			if c.wantErr {
				if err == nil {
					t.Fatalf("parse(%v) = %+v, want a usage error", c.argv, got)
				}
				return
			}
			if err != nil {
				t.Fatalf("parse(%v) returned error %v, want %+v", c.argv, err, c.want)
			}
			if got.Container != c.want.Container {
				t.Errorf("Container = %q, want %q", got.Container, c.want.Container)
			}
			if got.ScriptStdin != c.want.ScriptStdin {
				t.Errorf("ScriptStdin = %v, want %v", got.ScriptStdin, c.want.ScriptStdin)
			}
			if !reflect.DeepEqual(got.RemoteArgv, c.want.RemoteArgv) {
				t.Errorf("RemoteArgv = %v, want %v", got.RemoteArgv, c.want.RemoteArgv)
			}
			if !ptrEq(got.PTYForce, c.want.PTYForce) {
				t.Errorf("PTYForce = %v, want %v", fmtPtr(got.PTYForce), fmtPtr(c.want.PTYForce))
			}
		})
	}
}

// TS-05-01: a LEADING -h / --help (no container yet) is recognised as a help request — parse
// returns the errHelp sentinel, distinct from a normal Invocation and from a usage error.
func TestParseLeadingHelpSignal(t *testing.T) {
	for _, tok := range []string{"-h", "--help"} {
		got, err := parse([]string{tok})
		if !errors.Is(err, errHelp) {
			t.Errorf("parse([%q]) err = %v, want errHelp", tok, err)
		}
		if got.Container != "" || got.RemoteArgv != nil || got.ScriptStdin || got.PTYForce != nil {
			t.Errorf("parse([%q]) Invocation = %+v, want zero on a help request", tok, got)
		}
	}
}

// TS-05-03 / WK-08: a -h/--help AFTER the container is a normal remote-command token captured in
// RemoteArgv verbatim — NOT a help request.
func TestParsePostContainerHelpIsVerbatim(t *testing.T) {
	for _, tok := range []string{"-h", "--help"} {
		got, err := parse([]string{"c", tok})
		if err != nil {
			t.Fatalf("parse([c %q]) err = %v, want nil (verbatim passthrough)", tok, err)
		}
		if got.Container != "c" {
			t.Errorf("Container = %q, want c", got.Container)
		}
		if !reflect.DeepEqual(got.RemoteArgv, []string{tok}) {
			t.Errorf("RemoteArgv = %v, want [%q] verbatim", got.RemoteArgv, tok)
		}
	}
}

// TS-05-04: a bare symlink (no args) is the missing-container usage error — NOT a help request.
func TestParseBareIsUsageNotHelp(t *testing.T) {
	_, err := parse([]string{})
	if err == nil {
		t.Fatal("parse([]) err = nil, want a missing-container usage error")
	}
	if errors.Is(err, errHelp) {
		t.Errorf("parse([]) returned errHelp — a bare symlink is NOT a help request")
	}
}

// TS-05-02: cexec.Run with a leading --help prints Usage() to Out (stdout) and returns 0 — followed
// by the manual footer (slice 084). cobra never renders this help (DisableFlagParsing keeps `-h` away
// from it), so this path is where `kc cexec -h` and the bare `cexec` symlink get the same pointer
// every other `kc <cmd> -h` gets from the root's usage template. The footer is APPENDED, never baked
// into usageText — cobra renders that as the command's Long, and a footer inside it would print twice
// under `kc help cexec`.
func TestRunLeadingHelpPrintsUsage(t *testing.T) {
	const manualURL = "https://manual.test/help/"
	for _, tok := range []string{"-h", "--help"} {
		var out, errb bytes.Buffer
		d := Deps{Out: &out, Err: &errb, Env: map[string]string{manual.EnvVar: manualURL}}
		if code := Run(d, []string{tok}); code != 0 {
			t.Errorf("Run([%q]) = %d, want 0", tok, code)
		}
		if want := Usage() + "\n" + manual.Footer(manualURL); out.String() != want {
			t.Errorf("Run([%q]) Out = %q, want Usage()+newline+the manual footer (%q)", tok, out.String(), want)
		}
		if n := strings.Count(out.String(), manualURL); n != 1 {
			t.Errorf("Run([%q]) printed the manual URL %d times, want exactly 1", tok, n)
		}
		if strings.Contains(Usage(), manualURL) {
			t.Error("usageText embeds the manual footer — it must stay footer-free, or cobra's `kc help cexec` " +
				"(Long + usage block) would print it twice")
		}
		if errb.Len() != 0 {
			t.Errorf("Run([%q]) wrote to stderr %q, want nothing (help is not an error)", tok, errb.String())
		}

		// A pod carrying no manual URL gets Usage() and nothing appended — the pointer is omitted,
		// never rendered without a target.
		var bare bytes.Buffer
		if code := Run(Deps{Out: &bare, Err: &errb}, []string{tok}); code != 0 {
			t.Errorf("Run([%q]) with no manual URL = %d, want 0", tok, code)
		}
		if want := Usage() + "\n"; bare.String() != want {
			t.Errorf("Run([%q]) with no manual URL Out = %q, want Usage() and no footer", tok, bare.String())
		}
	}

	// A bare symlink (no args) is a usage error → 255 with a stderr message, not the help path.
	var out, errb bytes.Buffer
	d := Deps{Out: &out, Err: &errb}
	if code := Run(d, []string{}); code != exitSetup {
		t.Errorf("Run([]) = %d, want %d (missing container, not help)", code, exitSetup)
	}
	if out.Len() != 0 {
		t.Errorf("Run([]) wrote Usage() to stdout for a bare symlink; want the error on stderr only")
	}
}

// TS-05-05: Usage() is the single shared source — the cexec cobra command's Long renders the same
// text the leading-help path prints. (The constructor lives in cmd/worker; here we assert Usage()
// is non-empty and self-consistent so both consumers derive from it.)
func TestUsageIsSingleSource(t *testing.T) {
	if strings.TrimSpace(Usage()) == "" {
		t.Fatal("Usage() is empty")
	}
	if Usage() != usageText {
		t.Error("Usage() must return the single usageText source verbatim")
	}
}

// TestUsageNamesNoToolchain pins the D217 rule (docs/conventions/toolchain-scope.md) on this text:
// it prints in EVERY environment, whatever that environment declares, so every command example takes
// a placeholder container. `cexec <name> …` asserts both that a toolchain called <name> exists and
// that it carries that command, and is false wherever the environment does not declare it. The
// manual's generated CLI reference is this text verbatim, so a name reintroduced here reaches the
// manual with it.
func TestUsageNamesNoToolchain(t *testing.T) {
	text := Usage()
	for i := 0; ; {
		at := strings.Index(text[i:], "cexec ")
		if at < 0 {
			break
		}
		at += i
		i = at + len("cexec ")
		if !startsACommand(text[:at]) {
			continue
		}
		rest := text[i:]
		for {
			tok, tail, _ := strings.Cut(rest, " ")
			if !strings.HasPrefix(tok, "-") && !strings.HasPrefix(tok, "[-") {
				break
			}
			rest = tail
		}
		if !strings.HasPrefix(rest, "<") {
			t.Errorf("cexec example names a container instead of a placeholder: %q",
				text[at:min(len(text), i+40)])
		}
	}
}

// startsACommand reports whether the `cexec ` occurrence following head opens a command example — an
// indented usage line, or one inside parentheses or a pipeline — rather than a prose mention of the
// command's name.
func startsACommand(head string) bool {
	head = strings.TrimSuffix(head, "kc ")
	return strings.HasSuffix(head, "\n  ") || strings.HasSuffix(head, "(") || strings.HasSuffix(head, "| ")
}

func ptrEq(a, b *bool) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	return *a == *b
}

func fmtPtr(p *bool) string {
	if p == nil {
		return "nil"
	}
	if *p {
		return "&true"
	}
	return "&false"
}
