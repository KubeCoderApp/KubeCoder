package cexec

import (
	"reflect"
	"testing"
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
