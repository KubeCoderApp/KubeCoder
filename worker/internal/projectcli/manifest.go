package projectcli

import (
	"bytes"
	"errors"
	"fmt"
	"io"

	"gopkg.in/yaml.v3"
)

// Manifest is the parsed `.kubecoder/project.yaml` (D148): the repo's build units in file order
// plus the reserved (unused) autopatch block. It is the hand-written Go mirror of the schema of
// record — the `ProjectManifest` pydantic model in `packages/kubecoder-contracts` (see
// docs/project-manifest.md). There is no code import across the language boundary; the two agree
// only by this pinned key set, so the field keys below (crucially `cwd`, NOT `path`) must match the
// pydantic model exactly. It is deliberately OUTSIDE the worker Go-codegen closure
// (`internal/contracts/`) — the `str | list[str]` verb union has no faithful generated projection.
type Manifest struct {
	// Components are the build units keyed by `projects:` in FILE ORDER (`root` first if declared,
	// then each folder-named component) — the order the runner and the introspection verbs iterate.
	Components []Component
	// Autopatch is the reserved `autopatch:` block. Parsed (so its keys are strict-validated and a
	// present block is not an unknown-top-level-key error) but consumed by nothing here — it belongs
	// to the out-of-scope Ansible scheduler.
	Autopatch *Autopatch
}

// Component is one parsed build unit from the `projects:` map. Name is the map key (`root` = the
// repo itself; every other key is a folder name). Each verb field holds the normalized statement
// list (empty when the field is absent or YAML-null — the runner's skip case). Cwd is stored
// VERBATIM as written in the file (empty = "default to the key"); ResolveCwd applies the default.
type Component struct {
	Name        string
	Setup       []string
	Build       []string
	Test        []string
	Lint        []string
	Description string
	Cwd         string
	Jenkins     string
}

// Autopatch is the reserved top-level `autopatch:` block. Today it carries only the cadence string;
// nothing in the worker reads it (the cadence is validated by task 01's pydantic model and consumed
// by the Ansible scheduler, both out of scope here).
type Autopatch struct {
	Cycle string
}

// Statements returns the normalized statement list for a verb (VerbSetup/VerbBuild/VerbTest/
// VerbLint); an unknown verb (never produced by the CLI wiring) yields none.
func (c Component) Statements(verb string) []string {
	switch verb {
	case VerbSetup:
		return c.Setup
	case VerbBuild:
		return c.Build
	case VerbTest:
		return c.Test
	case VerbLint:
		return c.Lint
	}
	return nil
}

// HasComponent reports whether the manifest declares a component with the given name. It is the
// env-wide remote run endpoint's per-repo membership test: a `--project` selector naming no
// component in ANY of the env's repos is a 404, while a repo that simply lacks the selected
// component is skipped rather than errored.
func (m *Manifest) HasComponent(name string) bool {
	for _, c := range m.Components {
		if c.Name == name {
			return true
		}
	}
	return false
}

// statements is the scalar-or-sequence command field: a bare YAML string decodes to a
// single-element list, a sequence to an n-element list, and a null/absent value to none — the Go
// mirror of the pydantic `str | list[str]` union normalized to an ordered `list[str]`.
type statements []string

// UnmarshalYAML accepts a scalar node (→ one statement), a null scalar (→ none), or a sequence node
// (→ n statements); any other shape (a mapping, a non-string element) is a parse error, so a
// malformed verb field fails loud rather than silently dropping.
func (s *statements) UnmarshalYAML(value *yaml.Node) error {
	switch value.Kind {
	case yaml.ScalarNode:
		if value.Tag == "!!null" {
			*s = nil
			return nil
		}
		var one string
		if err := value.Decode(&one); err != nil {
			return err
		}
		*s = statements{one}
		return nil
	case yaml.SequenceNode:
		var list []string
		if err := value.Decode(&list); err != nil {
			return err
		}
		*s = statements(list)
		return nil
	default:
		return fmt.Errorf("a verb field must be a string or a list of strings")
	}
}

// rawComponent is the strict-decode target for one component. Every key the pydantic
// `ProjectComponent` names is present; `KnownFields(true)` rejects any other (there is deliberately
// no `path` synonym for `cwd`).
type rawComponent struct {
	Setup       statements `yaml:"setup"`
	Build       statements `yaml:"build"`
	Test        statements `yaml:"test"`
	Lint        statements `yaml:"lint"`
	Description string     `yaml:"description"`
	Cwd         string     `yaml:"cwd"`
	Jenkins     string     `yaml:"jenkins"`
}

// rawManifest is the strict-decode target for the whole file. A `map[string]rawComponent` gives
// full recursive `KnownFields(true)` validation but loses key order, which projectOrder recovers.
type rawManifest struct {
	Projects  map[string]rawComponent `yaml:"projects"`
	Autopatch *rawAutopatch           `yaml:"autopatch"`
}

type rawAutopatch struct {
	Cycle string `yaml:"cycle"`
}

// parse strict-decodes project.yaml bytes into a Manifest, preserving `projects:` file order and
// rejecting unknown keys at every level (the `extra="forbid"` equivalent). It is a two-pass read:
// pass one validates via a strict decoder over a map (recursive KnownFields, scalar-or-sequence
// normalization, autopatch key check); pass two recovers the `projects:` key order a Go map drops.
// Any structural error is a single loud "malformed …" error the caller surfaces non-zero. An empty
// document is a valid empty manifest.
func parse(data []byte) (*Manifest, error) {
	var raw rawManifest
	dec := yaml.NewDecoder(bytes.NewReader(data))
	dec.KnownFields(true)
	if err := dec.Decode(&raw); err != nil {
		if errors.Is(err, io.EOF) {
			// An empty (or all-comments) file is a valid, componentless manifest.
			return &Manifest{}, nil
		}
		return nil, fmt.Errorf("malformed .kubecoder/project.yaml: %w", err)
	}

	order, err := projectOrder(data)
	if err != nil {
		return nil, fmt.Errorf("malformed .kubecoder/project.yaml: %w", err)
	}

	m := &Manifest{}
	if raw.Autopatch != nil {
		m.Autopatch = &Autopatch{Cycle: raw.Autopatch.Cycle}
	}
	for _, name := range order {
		rc := raw.Projects[name]
		m.Components = append(m.Components, Component{
			Name:        name,
			Setup:       []string(rc.Setup),
			Build:       []string(rc.Build),
			Test:        []string(rc.Test),
			Lint:        []string(rc.Lint),
			Description: rc.Description,
			Cwd:         rc.Cwd,
			Jenkins:     rc.Jenkins,
		})
	}
	return m, nil
}

// projectOrder recovers the `projects:` key order from a lightweight second unmarshal into a
// yaml.Node (a Go map does not preserve insertion order). It runs only after the strict pass has
// already accepted the bytes, so `projects:` is here guaranteed absent, null, or a valid mapping.
func projectOrder(data []byte) ([]string, error) {
	var probe struct {
		Projects yaml.Node `yaml:"projects"`
	}
	if err := yaml.Unmarshal(data, &probe); err != nil {
		return nil, err
	}
	node := probe.Projects
	if node.Kind != yaml.MappingNode {
		// Absent (zero node) or null → no components.
		return nil, nil
	}
	keys := make([]string, 0, len(node.Content)/2)
	for i := 0; i+1 < len(node.Content); i += 2 {
		keys = append(keys, node.Content[i].Value)
	}
	return keys, nil
}
