// Package claudemd renders the per-env CLAUDE.md preamble from a single editable template (D035,
// D054). The render target is the container-local Managed-memory path /etc/claude-code/CLAUDE.md
// (D137, formerly ~/.claude/CLAUDE.md on the shared home); the caller
// (setup.RenderAndInstallClaude) owns the path. The operator maintains one CLAUDE.md.tmpl with
// capability conditionals rather than a set of snippets combined in code. The template is embedded
// in the binary.
//
// The rendered bytes are byte-stable across the capability matrix — verified by the golden
// test in render_test.go.
package claudemd

import (
	"bytes"
	_ "embed"
	"text/template"
)

//go:embed templates/CLAUDE.md.tmpl
var templateSource string

// Context holds the variables exposed to the template.
type Context struct {
	EnvId       string
	Cwd         string
	GithubLevel string // none | rw
	// CodeTunnelAutoStart is retained but read by no template: the tunnel prose it gated was cut
	// from the preamble (slice 096) because how the operator attaches steers the agent not at all.
	// The field stays by operator decision — an unused template parameter is not worth the churn.
	// It is not dead code awaiting a sweep; leave it.
	CodeTunnelAutoStart bool
	// Kubeconfigs are the files the controller projected under ~/.kube for this env, in projection
	// order. An empty list means the deployment declared none, and the template then omits the whole
	// kubeconfig paragraph — mechanism sentences included.
	Kubeconfigs []Kubeconfig
	// ImageBuilder gates the `kaniko` guidance. Kaniko is in neither the toolchain catalog nor the
	// services catalog, so it has no `instructions` field to ride and `kc catalog` does not list it;
	// `kc env describe` names it in kc's own words, but that is a command the agent may never run, so
	// this preamble is what makes the capability discoverable unprompted. That it teaches a capability
	// here rather than through a catalog `instructions` field is a deliberate departure from the D147
	// split, on the operator's instruction — not drift to be tidied back.
	ImageBuilder bool
	// FleetAdmin gates the fleet-access section. It is `env.json`'s resolved `fleetAdmin` flag — the
	// repository's ask AND the adapter reference the controller's deployment carries — so the section
	// renders exactly where the pod holds the endpoint and bearer that make the tools answer, and the
	// preamble and `kc env describe` can never disagree.
	FleetAdmin bool
	// ManualURL is the operator manual's address as the controller stamped it on this pod
	// (manual.EnvVar). It is empty on a pod composed by a deployment that stamps none, and the
	// template then omits the pointer rather than rendering it without a target — the same absence
	// behaviour `kc` help's footer already has. It is never a literal in the template: the two live
	// stages serve their manuals at different hosts, so a hard-coded address is false on one of them.
	ManualURL string
}

// Kubeconfig is one projected kubeconfig file. Description is the deployment's own prose about the
// file and is rendered verbatim: this package describes no cluster of its own (D217).
type Kubeconfig struct {
	File        string
	Description string
}

// defaultKubeconfigFile is kubectl's own default file name — the one file it reads when no
// --kubeconfig flag is passed.
const defaultKubeconfigFile = "config"

// DefaultKubeconfigDeclared reports whether the projected entries include kubectl's default file.
// The template gates the default-file sentence on it: telling an env that ~/.kube/config is its
// default where the deployment declared no entry by that name would name a file the pod does not
// carry (D217).
func (c Context) DefaultKubeconfigDeclared() bool {
	for _, entry := range c.Kubeconfigs {
		if entry.File == defaultKubeconfigFile {
			return true
		}
	}
	return false
}

var tmpl = template.Must(template.New("CLAUDE.md").Parse(templateSource))

// Render renders the CLAUDE.md template against ctx and returns the markdown text.
func Render(ctx Context) (string, error) {
	var buf bytes.Buffer
	if err := tmpl.Execute(&buf, ctx); err != nil {
		return "", err
	}
	return buf.String(), nil
}
