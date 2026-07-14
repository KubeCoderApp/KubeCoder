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
	"strings"
	"text/template"
)

//go:embed templates/CLAUDE.md.tmpl
var templateSource string

// manualLLMsPath is the site-root path, under the controller ingress's /help/ prefix, of the
// operator manual's single inlined-markdown file (mkdocs-llmstxt's `full_output`, slice 084):
// every page's markdown in one document. It is site content, not deployment config — only the
// origin it hangs off is deployment-supplied (Context.ControllerURL).
const manualLLMsPath = "/help/llms-full.txt"

// Context holds the variables exposed to the template.
type Context struct {
	EnvId               string
	Cwd                 string
	GithubLevel         string // none | rw
	CodeTunnelAutoStart bool
	// ControllerURL is the controller's in-cluster base URL, as the deployment supplied it to the
	// pod (config.Config.ControllerURL ← KUBECODER_CONTROLLER_URL). It is the origin the preamble's
	// machine-readable manual link is built on; empty means unset, and the link is then omitted
	// entirely (see ManualLLMsURL).
	ControllerURL string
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

// ManualLLMsURL returns the in-cluster URL of the manual's inlined-markdown file — the one document
// in-pod Claude fetches to read the whole manual in a single request, never following a link. It
// hangs off the deployment-supplied controller origin rather than a baked host for two reasons: the
// origin is a chart-owned value that already reaches the pod, and the absolute
// https://kubecoder.home/help/… links the site's llms.txt index carries are unfetchable from an env
// pod at all — the image's trust store does not have the homelab CA that signs that host.
//
// A blank ControllerURL (KUBECODER_CONTROLLER_URL unset) yields "", and the template omits the link
// rather than rendering a half-built URL that would 404: the render never invents an origin the
// deployment did not give it.
func (c Context) ManualLLMsURL() string {
	base := strings.TrimRight(c.ControllerURL, "/")
	if base == "" {
		return ""
	}
	return base + manualLLMsPath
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
