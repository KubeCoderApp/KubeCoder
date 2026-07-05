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
	EnvId               string
	Cwd                 string
	GithubLevel         string // none | rw
	CodeTunnelAutoStart bool
	Facts               []string
	KubeDevWrite        bool
	KubePrdWrite        bool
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
