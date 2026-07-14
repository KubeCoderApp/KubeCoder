// Package manual holds the operator manual's address and the footer every `kc` help render ends with
// (slice 084, D158) — the one pointer the CLI carries into its own help.
//
// It is a package rather than a const in cmd/worker because the footer has TWO renderers, and they
// must not drift:
//
//   - the cobra tree, which gets it by extending the ROOT's usage template (cmd/worker/cli.go) —
//     that one line covers every command's help and the usage block cobra prints on a usage error;
//   - internal/cexec's grammar, whose leading `-h`/`--help` never reaches cobra (`cexec` sets
//     DisableFlagParsing, WK-08) and so prints its own help — and its own footer — itself. This is
//     also the `cexec` symlink's help, which is a KubeCoder help surface too.
//
// A command's Long must NEVER embed the footer: cobra would then render it twice (`kc help cexec`
// prints the Long AND the usage block).
package manual

// URL is the operator manual's address.
const URL = "https://kubecoder.home/help/"

// Footer is the manual pointer as it appears at the end of a help render: a blank line, then the
// line itself. Appended to cobra's default usage template, it lands after the last help section.
const Footer = "\nFull manual: " + URL + "\n"
