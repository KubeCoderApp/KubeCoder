// Package catalogcli is the testable decision/output/exit-mapping logic for the in-pod `kc catalog`
// command — the token-less read of the controller's deploy-time catalog (services / toolchains /
// secret names / profiles) an operator uses to author `.kubecoder/config.yaml`. It is a short-lived
// foreground CLI process, off the worker server's serve path, and a THIN client: the controller owns
// the catalog (D043). It prints to Out/Err (never slog — the CLI convention, D155) and returns a
// process exit code; it NEVER calls os.Exit.
//
// Unlike the self-action verbs, `kc catalog` is TOKEN-LESS: GET /catalog is an open route (D182), so
// this command needs only KUBECODER_CONTROLLER_URL and sends no bearer — it works in a pod whose
// self-action token is unset. The controller catalog decodes into worker-LOCAL shapes
// (controllerclient.CatalogView), staying out of the internal/contracts codegen closure.
package catalogcli

import (
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"github.com/pvginkel/KubeCoder/worker/internal/cliproblem"
	"github.com/pvginkel/KubeCoder/worker/internal/clitext"
	"github.com/pvginkel/KubeCoder/worker/internal/controllerclient"
)

// Deps are the injectable seams Run depends on. Production wires the real token-less client
// (NewDeps); tests inject a faked CatalogClient + buffer writers and (for the precondition path) an
// explicit LoadErr with a nil Client.
type Deps struct {
	// Client is the token-less outbound catalog reader. It is nil when LoadErr != "" (the client is
	// never constructed or dialed on a precondition failure).
	Client controllerclient.CatalogClient
	// Out is the rendered-catalog sink; Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps): a config.Load
	// error, or an empty KUBECODER_CONTROLLER_URL. Empty string means "preconditions OK". Run maps a
	// non-empty LoadErr to exit 1.
	LoadErr string
}

// Run reads the catalog, maps the response to an exit code, and prints. jsonOutput (--output=json)
// swaps the human columns for a two-space-indented JSON object of the controller's catalog
// projection (the CatalogView), mirroring `kc project list`'s bare-JSON idiom. It returns the
// process exit code and NEVER calls os.Exit: 0 on render, 1 on a precondition / unreachable (a
// transport failure or a document-less 503) / decode / unexpected-status failure.
func Run(d Deps, jsonOutput bool) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.Catalog()
	switch res.Status {
	case controllerclient.CatalogOK:
		if jsonOutput {
			enc := json.NewEncoder(d.Out)
			enc.SetIndent("", "  ")
			if err := enc.Encode(res.View); err != nil {
				fmt.Fprintln(d.Err, "kc catalog: failed to encode catalog:", err)
				return 1
			}
			return 0
		}
		renderHuman(d.Out, res.View)
		return 0
	case controllerclient.CatalogUnavailable:
		fmt.Fprintln(d.Err, "controller unreachable:", cliproblem.Unavailable)
		return 1
	case controllerclient.CatalogTransport:
		fmt.Fprintln(d.Err, "controller unreachable:", res.Err)
		return 1
	default: // CatalogOther
		cliproblem.Report(d.Err, "kc catalog", res.Problem, res.HTTPStatus, res.Err)
		return 1
	}
}

// renderHuman writes the four catalog sections, a blank line between each pair: a heading per
// section, then its entries as indented blocks (renderEntries) or one name per row (renderNames),
// `(none)` for an empty section.
func renderHuman(out io.Writer, v controllerclient.CatalogView) {
	renderEntries(out, "services", v.Services)
	fmt.Fprintln(out)
	renderEntries(out, "toolchains", v.Toolchains)
	fmt.Fprintln(out)
	renderNames(out, "secrets", v.Secrets)
	fmt.Fprintln(out)
	renderNames(out, "profiles", v.Profiles)
}

// renderEntries prints one service/toolchain section as stacked blocks — the shape `kc env
// describe`'s `tools & services` prints: the name at two columns, then the description folded under
// it at four (clitext.Fold bounds those rows at 80 as rendered), then the ports on a row of their
// own. The ports row is not folded: ports are KubeCoder's own structured data, not operator prose.
// An entry with no description or no ports simply omits that row.
func renderEntries(out io.Writer, heading string, entries []controllerclient.CatalogEntry) {
	fmt.Fprintf(out, "%s:\n", heading)
	if len(entries) == 0 {
		fmt.Fprintln(out, "  (none)")
		return
	}
	for _, e := range entries {
		fmt.Fprintf(out, "  %s\n", e.Name)
		if e.Description != "" {
			for _, row := range clitext.Fold("    ", e.Description) {
				fmt.Fprintln(out, row)
			}
		}
		if ports := formatPorts(e.Ports); ports != "" {
			fmt.Fprintf(out, "    %s\n", ports)
		}
	}
}

// renderNames prints a names-only section (secrets / profiles): one indented name per line, in the
// controller's config order.
func renderNames(out io.Writer, heading string, names []string) {
	fmt.Fprintf(out, "%s:\n", heading)
	if len(names) == 0 {
		fmt.Fprintln(out, "  (none)")
		return
	}
	for _, n := range names {
		fmt.Fprintln(out, "  "+n)
	}
}

// formatPorts renders an entry's ports as `ports: <port>/<type>, …`, or "" when it exposes none.
func formatPorts(ports []controllerclient.CatalogPort) string {
	if len(ports) == 0 {
		return ""
	}
	rendered := make([]string, len(ports))
	for i, p := range ports {
		rendered[i] = fmt.Sprintf("%d/%s", p.Port, p.Type)
	}
	return "ports: " + strings.Join(rendered, ", ")
}
