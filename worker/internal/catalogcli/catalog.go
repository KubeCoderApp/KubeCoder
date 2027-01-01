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

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/clitext"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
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

// blockIndent is the column an entry's stacked rows print at, under its `  <name>` row.
const blockIndent = "    "

// renderHuman writes the four catalog sections, a blank line between each pair: a heading per
// section, then its entries as indented blocks (renderEntries) or one name per row (renderNames),
// `(none)` for an empty section.
func renderHuman(out io.Writer, v controllerclient.CatalogView) {
	renderEntries(out, "services", serviceEntries(v.Services))
	fmt.Fprintln(out)
	renderEntries(out, "toolchains", toolchainEntries(v.Toolchains))
	fmt.Fprintln(out)
	renderNames(out, "secrets", secretRows(v.Secrets, v.DeploymentSecrets))
	fmt.Fprintln(out)
	renderNames(out, "profiles", v.Profiles)
}

// entry is the render shape of one catalog block, shared by the two sections whose wire shapes are
// not: the name, the operator-authored description folded under it, and the detail rows stacked
// below it — each of those already carrying blockIndent.
type entry struct {
	name        string
	description string
	details     []string
}

// serviceEntries projects the catalog's services onto the block shape: its ports, the memory ceiling
// its sidecar runs under — the default a services `use:` entry's own `resources` lays over — and a row
// for a service whose sidecar mounts the env's `/work`. The memory-limit row is unconditional, as a
// toolchain's is: the controller always carries the limit.
func serviceEntries(services []controllerclient.CatalogService) []entry {
	entries := make([]entry, 0, len(services))
	for _, s := range services {
		details := append(portRows(s.Ports), blockIndent+"memory limit: "+s.MemoryLimit)
		if s.MountWork {
			details = append(details, blockIndent+"mounts /work read-write")
		}
		entries = append(entries, entry{name: s.Name, description: s.Description, details: details})
	}
	return entries
}

// toolchainEntries projects the catalog's toolchains onto the block shape: a service's ports and memory
// ceiling plus the home paths the entry already supplies, so selecting it is a decision the catalog
// answers on its own. The memory-limit row is unconditional — the controller always carries the
// limit — while a toolchain supplying no home overlay renders no overlay row. The overlay row is
// folded: unlike a ports list or a Kubernetes quantity, a list of authored paths has no width bound.
func toolchainEntries(toolchains []controllerclient.CatalogToolchain) []entry {
	entries := make([]entry, 0, len(toolchains))
	for _, t := range toolchains {
		details := append(portRows(t.Ports), blockIndent+"memory limit: "+t.MemoryLimit)
		if len(t.HomeOverlays) > 0 {
			details = append(details, clitext.Fold(blockIndent, "home overlays: "+strings.Join(t.HomeOverlays, ", "))...)
		}
		entries = append(entries, entry{name: t.Name, description: t.Description, details: details})
	}
	return entries
}

// renderEntries prints one service/toolchain section as stacked blocks — the shape `kc env
// describe`'s `tools & services` prints: the name at two columns, then the description folded under
// it at four (clitext.Fold bounds those rows at 80 as rendered), then the entry's own details, one
// per row. An entry with no description simply omits that row.
func renderEntries(out io.Writer, heading string, entries []entry) {
	fmt.Fprintf(out, "%s:\n", heading)
	if len(entries) == 0 {
		fmt.Fprintln(out, "  (none)")
		return
	}
	for _, e := range entries {
		fmt.Fprintf(out, "  %s\n", e.name)
		if e.description != "" {
			for _, row := range clitext.Fold(blockIndent, e.description) {
				fmt.Fprintln(out, row)
			}
		}
		for _, row := range e.details {
			fmt.Fprintln(out, row)
		}
	}
}

// secretRows marks each secret the deployment already delivers to every environment with every
// variable it arrives as, so an author reads beside the name that it needs no `secrets:` entry. The
// row is not folded: catalog keys and variable names are KubeCoder's own structured data, not
// operator prose.
func secretRows(names []string, deployment map[string][]string) []string {
	rows := make([]string, len(names))
	for i, n := range names {
		rows[i] = n
		if vars := deployment[n]; len(vars) > 0 {
			rows[i] += " (in every environment as " + strings.Join(vars, ", ") + ")"
		}
	}
	return rows
}

// renderNames prints a names-only section (secrets / profiles): one indented row per name, in the
// controller's order.
func renderNames(out io.Writer, heading string, rows []string) {
	fmt.Fprintf(out, "%s:\n", heading)
	if len(rows) == 0 {
		fmt.Fprintln(out, "  (none)")
		return
	}
	for _, row := range rows {
		fmt.Fprintln(out, "  "+row)
	}
}

// portRows renders an entry's ports as the single row `ports: <port>/<type>, …`, or no row at all
// when it exposes none. That row is not folded: ports are KubeCoder's own structured data, not
// operator prose.
func portRows(ports []controllerclient.CatalogPort) []string {
	if len(ports) == 0 {
		return nil
	}
	rendered := make([]string, len(ports))
	for i, p := range ports {
		rendered[i] = fmt.Sprintf("%d/%s", p.Port, p.Type)
	}
	return []string{blockIndent + "ports: " + strings.Join(rendered, ", ")}
}
