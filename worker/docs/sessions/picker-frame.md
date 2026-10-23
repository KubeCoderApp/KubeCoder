# The picker's chrome, keymap and frame budget

How the two-tab picker paints itself and what it does with a short terminal. The program's role and
its tabs are in [connect-cli.md](connect-cli.md); what the pointer does on the frame this doc
describes is [picker-mouse.md](picker-mouse.md).

The tab bar renders both labels — `New` and `Reconnect (<count>)`, each space-padded to ` Label ` —
bold throughout, with the selected one filled with the set's **adaptive `accent`** colour (`#5769f7`
on a light terminal, `#b1b9f9` on a dark one) under a `#000000` foreground, and the idle one carrying
no colour of its own. Reconnect carries its row count so an empty list reads `Reconnect (0)` rather
than looking broken.

That is the *same* accent the selected row's title is drawn in, which is the point of it: the tab and
the row can never disagree about what "selected" looks like. Black reads against either half of that
adaptive pair, so the filled cell needs no fixed colour of its own — and an idle tab carrying none at
all sits at the terminal's own foreground, exactly like an unselected row title. The whole bar
therefore uses only colours the rest of the picker already uses.

**Which half of each pair renders is settled by asking the terminal.** The picker asks for the
terminal's background colour as the program starts, and the answer rebuilds the whole style set —
the pair is resolved once per answer rather than per render, because Lip Gloss carries no adaptive
colour type and no ambient renderer to detect a background through, so the resolved set is the
model's own state. Until an answer lands, and forever when none comes, the picker renders on a
**dark** default — the half Lip Gloss's own detection falls back to whenever it cannot tell.
`kc session > file` is the permanent no-answer case, for the same reason it never learns a viewport
height (below): the picker gates on **stdin** being a terminal, while the query is written to the
**output** and only a terminal there can answer it.

That is the only question `kc` itself puts to a terminal — nothing else in the binary asks one — and
it rides the running program rather than process start, so a `kc` verb that opens no picker sends no
query at all.

The whole keymap: **←/→** switch tabs, **↑/↓** (with their `k`/`j` aliases) move the *selected* tab's
cursor, **Home**/**End** jump that cursor to the first and last row, **Enter** chooses, and
**Esc**/**Ctrl+C** close. Both arrow pairs **clamp** at their edges rather than wrapping — with two
tabs a wrap would read as a jump rather than a step — and each tab keeps its **own** cursor, so
switching away and back leaves the other tab's highlight where the operator left it. Every other key
falls through inert. There is no vim alias for the tab switch: `k`/`j` were already bound before the
rework, whereas a tab-switch alias would be a new binding rather than a preserved one. Home and End
get no alias either, and no PgUp/PgDn rides along with them. The tab bar needs no Home/End of its own:
there are two tabs and ←/→ already reach both.

**Every binding that moves a row cursor goes through one clamped setter** — the arrows, Home/End, the
wheel, and a click that resolved to a row ([picker-mouse.md](picker-mouse.md)). So all of them behave
identically at the edges, each moves only the *selected* tab's cursor, and on an empty list all of
them are inert rather than walking off the end.

**Enter on an empty list does nothing** — one rule for both tabs, not a guard bolted onto one. Either
tab can reach that state: Reconnect with no sessions, New when `--omit-current-folder` drops the row a
failed candidate fetch's tab would otherwise have held
([connect-cli.md](connect-cli.md#the-new-tab--the-only-launch-folder-picker-d104)).

An empty New tab renders the muted line `no repositories found`, chevron-indented like a row and
**replacing** the row block rather than adding to it, so the frame keeps the shape below and its
footer stays where it was. Reconnect has no such line — its `(0)` in the tab bar already says it is
empty.

**Esc means the same thing on both tabs**: close, having started and opened nothing (exit 0). The two
tabs share **one** closing outcome, and it is the kind that carries no cwd — only a create outcome
carries one — so a close can never reach a create.

Both tabs render the **same shape**, assembled in one place:

```
(blank)   ─┐
tab bar    ├─ glued to the TOP of the viewport
(blank)   ─┘
[↑]        only when rows are hidden above
rows…      the windowed row block, scrolling between the glued edges
[↓]        only when rows are hidden below
(blank)    one filler line, or as many as it takes to push the footer down
footer     glued to the BOTTOM of the viewport
```

The footer is the constant `Esc to cancel`, and **there is always at least one blank line above it**:
the footer is the frame's last line, never the line directly under a row. The two scroll indicators
sit **inside** the glued edges, because they mark the rows and so travel with the rows rather than
with the chrome.

**Every frame fits the viewport it knows.** The scroll budget is derived from the frame that is
actually rendered, rather than from hand-carried constants that drift away from it: one shared
non-row cost (`tabFrameFixedRows` — the three glued top lines, both scroll indicators, one filler
line and the footer) plus each tab's real per-row cost (a Reconnect row is two lines with a blank
separator *between* rows, so v rows cost 3v−1; a New row is one line, so v rows cost v). On any
terminal height the frame fits and the footer stays visible, down to a viewport too short for even
one row — which yields an **empty** window rather than forcing a row on screen, because an alternate
screen has no scrollback and a row past the bottom edge is **lost**, not scrolled. Shorter still and
the chrome alone stops fitting: the assembly never costs fewer than **five** lines — the three glued
top lines, one filler and the footer — plus one for each scroll indicator that renders. There the
frame drops **leading** lines, so the footer — the line the operator needs, and the one an alternate
screen would otherwise silently eat — always survives. (The exact height at which that bites is a
property of the frame assembled, not of the reserved fixed cost. The drop can only fire with an
**empty** row block — a row appears only once the height covers `tabFrameFixedRows` plus that row's
cost, which already exceeds the floor the drop needs — so the per-tab row costs never reach it. It is
keyed on the indicator count alone: heights ≤4, ≤5 and ≤6 for zero, one and two indicators, the same
on **both** tabs and always below `tabFrameFixedRows`. The New tab's empty state is the one row-block
line that is not a row: it shows no indicator and costs one line, so there the drop bites at ≤5 —
still below the reservation.)

Reserving **both** indicators unconditionally is what keeps that arithmetic non-circular (whether
either appears depends on the very window being computed), at a deliberate one-row over-reservation:
whenever only one shows, its reserved row becomes an extra filler line. Priced out, the New tab shows
zero rows at heights 1–7 and its first row at 8; Reconnect shows zero at 1–8 and its first at 9.
Solving it exactly would need a fixed point to win one row on terminals under nine rows tall — not
worth the circularity, and the requirement (the frame fits, the footer stays visible, on **any**
height) holds either way.

The exception is a frame rendered **before the program knows its size**, which has no viewport to fit
and so renders unbounded. Bubble Tea reports the size only when its **output** is a terminal — while
the picker gates on **stdin** being one, so `kc session > file` never learns a size at all. Rendering
nothing until sized would blank that case permanently, so unbounded is the honest answer; it is the
one frame that may overflow. Where a size *is* coming, the sized re-render normally replaces the
frame before the renderer's next flush — normally, not always: it is a race with the flush tick, so
the worst case is a brief flicker rather than lost content.
