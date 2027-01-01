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
	"unicode/utf8"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/localclient"
)

// ListDeps are the injectable seams `kc session list` depends on — exactly the five a read-only
// render verb needs and nothing more: the localhost client, the two writers, the reference instant
// for the relative last-activity render, and the terminal width the title is cut at. Contrast Deps
// (the connect verbs), which also carry a tmux-attach exec and a picker runner: `list` opens
// nothing, so it takes neither. Production wires NewListDeps; tests inject a fake client + buffers.
type ListDeps struct {
	// Client is the localhost sub-path client; List reads the unified list (most-recently-active
	// first).
	Client localclient.Client
	// Out / Err are the render / error sinks — this is a CLI, it prints to stdio, never slog (D155).
	Out io.Writer
	Err io.Writer
	// Now is the reference instant the relative last-activity renders against (injected so tests are
	// deterministic). Production wires time.Now.
	Now func() time.Time
	// Width is the terminal width in columns the trailing Title column is cut at (#818). 0 is the
	// "no usable width" signal — a pipe, a redirect, a test buffer — and leaves every title verbatim,
	// so off a terminal the render is what it was before truncation existed.
	Width int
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
	renderList(d.Out, resp.Sessions, d.Now(), d.Width)
	return 0
}

// listHeader is the column vocabulary, kept consistent with renderStatus's field labels (Session /
// Mode / State / Directory / Last activity / Title) so the list and the single-session status name
// the same facts the same way. The title trails as the free-text column (see renderList).
var listHeader = []string{"Session", "Mode", "State", "Directory", "Last activity", "Title"}

// renderList writes the hand-rolled aligned human columns (the `kc project list` convention): widths
// measured in a first pass, then one padded line per row. The header row is measured with the data,
// so a value wider than its label still aligns.
//
// The title is UNBOUNDED free text: the wire declares it a plain string with no maxLength, and the
// 200-UTF-16-unit cut and the newline collapse both live inside the prompt normalizer — the chain's
// LAST level only, so a customTitle, aiTitle, lastPrompt or summary reaches the wire at whatever
// length and shape it was written. Hence the title is the trailing column and the only unmeasured
// one, exactly as `kc project list` trails its free-text description: an unbounded value in any
// earlier column would widen that column on every row, while trailing it costs no other column
// anything. A title wider than the columns left over is CUT so the row ends at the width, unless too
// few of them are left for a cut to still name a session — which is also every non-terminal writer's
// case, and leaves the title running past the other lines' ends verbatim (truncateTitle). A title
// carrying a newline splits its row across output lines, and nothing here re-flows or escapes it.
// Every line but a cut one is TrimRight'd, so no padding ever trails the final column.
func renderList(w io.Writer, views []contracts.SessionView, now time.Time, width int) {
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
			v.Title, // required and never empty on the wire — rendered verbatim, no fallback here
		})
	}

	// Widths are RUNE counts, matching what `%-*s` below pads by (fmt counts runes, not bytes). Rune
	// count, not display width: East-Asian wide characters and combining marks count as one column.
	widths := make([]int, len(listHeader)-1) // every column but the trailing free-text title
	for _, r := range rows {
		for i := range widths {
			if n := utf8.RuneCountInString(r[i]); n > widths[i] {
				widths[i] = n
			}
		}
	}

	// The columns left for the title: the width minus every measured column and its two-space
	// separator. Off a terminal (width 0) this is negative, which lands on truncateTitle's floor.
	avail := width
	for _, n := range widths {
		avail -= n + 2
	}

	for _, r := range rows {
		var b strings.Builder
		for i := range widths {
			fmt.Fprintf(&b, "%-*s  ", widths[i], r[i])
		}
		title := r[len(r)-1]
		if cut, ok := truncateTitle(title, avail); ok {
			// A cut title ends in a deliberate trailing space, so this line is NOT trimmed.
			b.WriteString(cut)
			fmt.Fprintln(w, b.String())
			continue
		}
		b.WriteString(title)
		fmt.Fprintln(w, strings.TrimRight(b.String(), " "))
	}
}

// minTitleWidth is the narrow-terminal floor (#818, operator ruling 2026-09-04): below this many
// columns left for the title, nothing is cut and the row overflows the terminal, because a title
// stubbed to a handful of columns names no session.
const minTitleWidth = 20

// truncateTitle cuts title to exactly avail runes — the first avail-2 followed by "… " — so the row
// ends AT the terminal width with the ellipsis and one trailing space the operator asked for. It
// reports false, leaving the title verbatim, on the two cases that must render as they did before
// truncation existed: avail below minTitleWidth (which includes every non-terminal writer, where
// avail is 0 or negative) and a title that already fits. Runes, not display cells — the same measure
// the columns beside it are padded by.
func truncateTitle(title string, avail int) (string, bool) {
	if avail < minTitleWidth || utf8.RuneCountInString(title) <= avail {
		return "", false
	}
	return string([]rune(title)[:avail-2]) + "… ", true
}
