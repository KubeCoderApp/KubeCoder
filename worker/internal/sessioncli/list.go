package sessioncli

// `kc session list` (slice 087, CT-10/11/12): the plain, read-only session list. It is CROSS-KIND —
// it renders both interactive and headless sessions, each row carrying its `mode` so the two are told
// apart. That is deliberate and load-bearing: the connect verbs (the smart default, the reconnect
// picker) filter headless sessions OUT because they have no tmux to attach (isHeadless, cli.go), but
// `list` is the one connect-side verb that must NOT hide the sessions `create-headless` / `send` /
// `status` / `end` operate on.
//
// It follows the established `kc project list` output conventions: hand-rolled aligned human columns
// by default, a bare indented JSON array under --output=json, and its exit code through the `exit`
// seam (the cli layer). It never creates, attaches, or opens anything.

import (
	"encoding/json"
	"fmt"
	"io"
	"strings"
	"time"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/localclient"
)

// ListDeps are the injectable seams `kc session list` depends on — exactly the four a read-only
// render verb needs and nothing more: the localhost client, the two writers, and the reference
// instant for the relative last-activity render. Contrast Deps (the connect verbs), which also carry
// a TTY detector, a tmux-attach exec, and a picker runner: `list` opens nothing, so it takes none of
// them. Production wires NewListDeps; tests inject a fake client + buffers.
type ListDeps struct {
	// Client is the localhost sub-path client; List reads the unified, summary-enriched list.
	Client localclient.Client
	// Out / Err are the render / error sinks — this is a CLI, it prints to stdio, never slog (D155).
	Out io.Writer
	Err io.Writer
	// Now is the reference instant the relative last-activity renders against (injected so tests are
	// deterministic). Production wires time.Now.
	Now func() time.Time
}

// List renders every tracked session, both kinds (CT-10/11). jsonOutput (--output=json) swaps the
// human columns for a bare indented JSON array; the error paths are identical across both formats.
// The rows are rendered in the order the daemon returned them — the localhost list is already
// most-recently-active first (slice 087 task 03), so re-sorting here could only disagree with it.
// It returns the process exit code and never calls os.Exit.
func List(d ListDeps, jsonOutput bool) int {
	resp, err := d.Client.List()
	if err != nil {
		fmt.Fprintln(d.Err, "failed to list sessions:", err)
		return 1
	}

	if jsonOutput {
		// The rows are emitted as contracts.SessionView VERBATIM, mirroring `kc session status
		// --output=json` (which encodes its StatusSnapshot contract shape verbatim) — deliberately
		// NOT a local projection like `kc project list`'s listEntry. The distinction is the data's
		// origin: `kc project list` is pure-local, so its JSON is a local CLI format of its own
		// invention, whereas a session row IS a wire type served by the localhost list route. Emitting
		// the view verbatim keeps the two `kc session` --output=json verbs speaking one vocabulary.
		//
		// SessionListResponse.Sessions is `omitempty`, so an empty list decodes to a NIL slice, which
		// would encode to `null`. Normalise to a non-nil zero-length slice: an empty list must be `[]`
		// (never `null`, never the human "no sessions" line) — a consumer's `for row in json` must not
		// have to special-case it.
		views := resp.Sessions
		if views == nil {
			views = []contracts.SessionView{}
		}
		enc := json.NewEncoder(d.Out)
		enc.SetIndent("", "  ")
		if err := enc.Encode(views); err != nil {
			fmt.Fprintln(d.Err, "failed to encode session list:", err)
			return 1
		}
		return 0
	}

	if len(resp.Sessions) == 0 {
		fmt.Fprintln(d.Out, "no sessions")
		return 0
	}
	renderList(d.Out, resp.Sessions, d.Now())
	return 0
}

// listHeader is the column vocabulary, kept consistent with renderStatus's field labels (Session /
// Mode / State / Directory / Last activity) so the list and the single-session status name the same
// facts the same way. Summary trails as the free-text column (see renderList).
var listHeader = []string{"Session", "Mode", "State", "Directory", "Last activity", "Summary"}

// renderList writes the hand-rolled aligned human columns (the `kc project list` convention): widths
// measured in a first pass, then one padded line per row. The header row is measured with the data,
// so a value wider than its label still aligns.
//
// The LAST column (the best-effort summary) trails UNPADDED — exactly as `kc project list` trails its
// free-text description. That is what keeps a long summary from breaking the alignment: it is bounded
// at 200 runes and newline-free (session.clip), but it is still free text, so it is never measured and
// nothing is padded after it. Each line is TrimRight'd, so an absent summary leaves no trailing blanks.
func renderList(w io.Writer, views []contracts.SessionView, now time.Time) {
	rows := make([][]string, 0, len(views)+1)
	rows = append(rows, listHeader)
	for _, v := range views {
		rows = append(rows, []string{
			v.Name,
			string(v.Mode),  // the CT-11 discriminator: `interactive` | `headless`, required on every view
			string(v.State), // the view's own state (`running` | `stopped`) — a list row is NOT a
			// StatusSnapshot, so there is no `attached` here and no per-row status call to fill one.
			displayCwd(v.Cwd),
			humanize(v.LastActivityAt, now),
			summaryOf(v),
		})
	}

	widths := make([]int, len(listHeader)-1) // every column but the trailing free-text summary
	for _, r := range rows {
		for i := range widths {
			if n := len(r[i]); n > widths[i] {
				widths[i] = n
			}
		}
	}

	for _, r := range rows {
		var b strings.Builder
		for i := range widths {
			fmt.Fprintf(&b, "%-*s  ", widths[i], r[i])
		}
		b.WriteString(r[len(r)-1])
		fmt.Fprintln(w, strings.TrimRight(b.String(), " "))
	}
}

// summaryOf renders a view's OPTIONAL summary: the text when present, else the empty string. The
// field is a *string (absent for every headless session, and for an interactive one whose transcript
// yielded no hint), so it must never reach a %s verb undereferenced — that would print `<nil>`.
func summaryOf(v contracts.SessionView) string {
	if v.Summary == nil {
		return ""
	}
	return *v.Summary
}
