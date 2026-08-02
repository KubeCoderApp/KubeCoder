package projectcli

import (
	"strings"
	"testing"
)

// mustParse parses data, failing the test on error.
func mustParse(t *testing.T, data string) *Manifest {
	t.Helper()
	m, err := parse([]byte(data))
	if err != nil {
		t.Fatalf("parse(%q) errored: %v", data, err)
	}
	return m
}

// compByName returns the named component, failing if absent.
func compByName(t *testing.T, m *Manifest, name string) Component {
	t.Helper()
	for _, c := range m.Components {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("component %q not found; have %v", name, m.Names())
	return Component{}
}

// A scalar verb field normalizes to a one-element list; a sequence to an n-element list in order.
func TestParseScalarAndSequenceStatements(t *testing.T) {
	m := mustParse(t, `
projects:
  frontend:
    setup: pnpm install
    build:
    - pnpm lint
    - pnpm build
`)
	fe := compByName(t, m, "frontend")
	if !equal(fe.Setup, []string{"pnpm install"}) {
		t.Errorf("scalar setup = %#v, want [pnpm install]", fe.Setup)
	}
	if !equal(fe.Build, []string{"pnpm lint", "pnpm build"}) {
		t.Errorf("sequence build = %#v, want [pnpm lint pnpm build] in order", fe.Build)
	}
	// An absent verb field is no statements (the runner's skip case).
	if len(fe.Test) != 0 || len(fe.Lint) != 0 {
		t.Errorf("absent verb fields must be empty; test=%#v lint=%#v", fe.Test, fe.Lint)
	}
}

// A YAML-null verb field is no statements, not an error (mirrors the pydantic `None -> []`).
func TestParseNullStatement(t *testing.T) {
	m := mustParse(t, `
projects:
  backend:
    setup:
    test: pytest
`)
	be := compByName(t, m, "backend")
	if len(be.Setup) != 0 {
		t.Errorf("null setup = %#v, want empty", be.Setup)
	}
	if !equal(be.Test, []string{"pytest"}) {
		t.Errorf("test = %#v, want [pytest]", be.Test)
	}
}

// Component order follows `projects:` FILE order, not Go map order.
func TestParsePreservesFileOrder(t *testing.T) {
	m := mustParse(t, `
projects:
  root:
    setup: a
  zeta:
    setup: b
  alpha:
    setup: c
  middle:
    setup: d
`)
	got := m.Names()
	want := []string{"root", "zeta", "alpha", "middle"}
	if !equal(got, want) {
		t.Errorf("component order = %v, want %v (file order)", got, want)
	}
}

// description / cwd / jenkins are captured; cwd is stored verbatim (default resolution is the
// runner's job, not the parser's).
func TestParseMetadataFields(t *testing.T) {
	m := mustParse(t, `
projects:
  root:
    description: the repo itself
    jenkins: KubeCoder/KubeCoder
  frontend:
    cwd: apps/web
    description: the web app
`)
	root := compByName(t, m, "root")
	if root.Description != "the repo itself" || root.Jenkins != "KubeCoder/KubeCoder" {
		t.Errorf("root metadata = %q / %q", root.Description, root.Jenkins)
	}
	fe := compByName(t, m, "frontend")
	if fe.Cwd != "apps/web" || fe.Description != "the web app" {
		t.Errorf("frontend metadata cwd=%q description=%q", fe.Cwd, fe.Description)
	}
}

// The reserved autopatch block parses (so a present block is not an unknown-key error) but is
// consumed by nothing.
func TestParseAutopatch(t *testing.T) {
	m := mustParse(t, `
autopatch:
  cycle: 2w
projects:
  root:
    setup: a
`)
	if m.Autopatch == nil || m.Autopatch.Cycle != "2w" {
		t.Errorf("autopatch = %+v, want cycle 2w", m.Autopatch)
	}
}

// An empty (or comments-only) document is a valid, componentless manifest — not an error.
func TestParseEmptyDocument(t *testing.T) {
	for _, data := range []string{"", "# just a comment\n"} {
		m, err := parse([]byte(data))
		if err != nil {
			t.Fatalf("parse(%q) errored: %v", data, err)
		}
		if len(m.Components) != 0 {
			t.Errorf("parse(%q) components = %v, want none", data, m.Names())
		}
	}
}

// An unknown key at any level is rejected (the `extra="forbid"` equivalent) — including the
// deliberately-absent `path` synonym for `cwd`.
func TestParseRejectsUnknownKeys(t *testing.T) {
	cases := map[string]string{
		"unknown top-level": "bogus: 1\n",
		"unknown component field": `
projects:
  root:
    bogus: x
`,
		"path synonym (cwd is canonical)": `
projects:
  frontend:
    path: apps/web
`,
		"unknown autopatch field": `
autopatch:
  cycle: 2w
  bogus: 1
`,
	}
	for name, data := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := parse([]byte(data)); err == nil {
				t.Errorf("parse(%q) accepted an unknown key; want a malformed error", data)
			} else if !strings.Contains(err.Error(), "malformed .kubecoder/project.yaml") {
				t.Errorf("error = %q, want the malformed-file prefix", err)
			}
		})
	}
}

// Malformed YAML and a wrong-shaped verb field are loud errors distinct from an absent file.
func TestParseMalformed(t *testing.T) {
	cases := map[string]string{
		"invalid yaml": "projects: [unclosed\n",
		"verb field is a mapping": `
projects:
  root:
    setup:
      not: a-string-or-list
`,
		"verb element is not a string": `
projects:
  root:
    build:
    - {a: b}
`,
	}
	for name, data := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := parse([]byte(data)); err == nil {
				t.Errorf("parse(%q) accepted malformed input; want an error", data)
			}
		})
	}
}

// equal compares two string slices.
func equal(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}
