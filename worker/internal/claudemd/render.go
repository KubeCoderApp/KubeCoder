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
	// Instructions is the env-level free-text guidance (WorkerEnvConfig.preamble.instructions).
	// Empty string omits the region's lead paragraph.
	Instructions string
	// InstructionSections is the ordered set of per-service/per-tool instruction blocks; each
	// renders its Name as a heading and Instructions as the body. A section with an empty body
	// renders nothing (the controller already omits empty entries — the render re-guards).
	InstructionSections []InstructionSection
	KubeDevWrite        bool
	KubePrdWrite        bool
}

// InstructionSection is one named "what this environment can do" block: an in-use service or
// tool's Name (heading) plus its static Instructions text (body).
type InstructionSection struct {
	Name         string
	Instructions string
}

// HasInstructions reports whether the "what this environment can do" region has any renderable
// content: a non-empty env-level Instructions body or at least one section with a non-empty body.
// The template gates the region header on this (not on raw slice non-emptiness) so an all-empty-body
// sections list never renders a dangling heading — the per-entry guard drops the empty sections
// themselves, and this drops the header when nothing survives to introduce.
func (c Context) HasInstructions() bool {
	if c.Instructions != "" {
		return true
	}
	for _, s := range c.InstructionSections {
		if s.Instructions != "" {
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
