// Package manual holds the footer every `kc` help render ends with (slice 084, D158) — the one
// pointer the CLI carries into its own help — and the pod environment variable that carries its
// address.
//
// It is a package rather than a const in cmd/worker because the footer has THREE renderers, and they
// must not drift:
//
//   - the cobra tree, which gets it by extending the ROOT's usage template (cmd/worker/cli.go) —
//     that one line covers every command's help and the usage block cobra prints on a usage error;
//   - internal/cexec's grammar, whose leading `-h`/`--help` never reaches cobra (`cexec` sets
//     DisableFlagParsing, WK-08) and so prints its own help — and its own footer — itself. This is
//     also the `cexec` symlink's help, which is a KubeCoder help surface too;
//   - internal/kaniko's client, whose help is its own for the same reason.
//
// The URL is not this package's to know: the controller stamps it on every env pod (slice 201), so
// each renderer reads it from whatever environment it already has — cexec from its injected
// Deps.Env, the cobra tree and kaniko from the process environment.
//
// A command's Long must NEVER embed the footer: cobra would then render it twice (`kc help cexec`
// prints the Long AND the usage block).
package manual

import "os"

// EnvVar is the pod environment variable carrying the operator manual's address (docs/api/worker-api.md).
// A pod composed by a controller that stamps none has it absent.
const EnvVar = "KUBECODER_MANUAL_URL"

// Footer is the manual pointer as it appears at the end of a help render: a blank line, then the
// line itself. Appended to cobra's default usage template, it lands after the last help section.
// An empty url yields an empty footer — the pointer is omitted, never rendered without a target.
func Footer(url string) string {
	if url == "" {
		return ""
	}
	return "\nFull manual: " + url + "\n"
}

// FooterFromEnv is Footer over this process's own environment — the two renderers with no injected
// environment of their own.
func FooterFromEnv() string {
	return Footer(os.Getenv(EnvVar))
}
