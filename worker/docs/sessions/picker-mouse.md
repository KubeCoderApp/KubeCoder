# The picker's pointer surface

What the mouse does inside the two-tab picker, and the geometry that answers it. The frame it acts on
is [picker-frame.md](picker-frame.md); the program's role and its tabs are
[connect-cli.md](connect-cli.md).

## Mouse reporting is on, in all-motion mode (D211)

The picker enables mouse reporting **unconditionally** — no flag, no config key, no environment escape
hatch — and in **all-motion** mode, the mode that reports bare pointer movement where cell motion
reports movement only while a button is held. The hover affordance below is what needs bare movement,
and all-motion is its price.

Reporting rides the model's own **view**, beside the alternate-screen flag, rather than a program
option, so the seam that runs the program cannot turn it on or off. Bubble Tea's renderer turns the
mode back off when the program closes, on the same tty restore the alternate screen leaves on — which
is what the `tmux attach` the caller then execs needs, since it replaces the process image and
inherits whatever state the tty was left in.

**The cost is native drag-select inside the picker**, and it is accepted rather than mitigated: with
the pointer forwarded to the program, a plain click-and-drag does not select, and copying text out
of the frame is whatever the terminal does with Shift held — which differs between terminals and under
tmux. Restoring or emulating selection, and any switch that turns reporting off, are deliberately
absent.

## One assembly renders the frame and answers the pointer

`frame()` assembles the frame as tagged lines — each carrying its rendered text and what a pointer
landing on it hits (a row and which one, the tab bar, or nothing). `View` joins their texts and
`hitTest` indexes the same assembly, so the row a click resolves to and the row the operator sees
cannot drift apart: the window, the padding and the leading-line drop are decided in one place, for
both.

A line's index in the assembly **is** its terminal row. The frame is painted from the top of the
alternate screen and padded to the viewport height, and nothing wraps — Bubble Tea renders the view
unwrapped, truncating a too-wide line rather than folding it onto a second row — so one frame line is
one terminal row at any width. Where the frame would overrun the viewport it drops its **leading**
lines, and a dropped line takes its hit target off screen with it: at the heights where the tab bar
goes, no column selects a tab.

The geometry captures nothing at render time — just as well, since `View` cannot mutate the model. It
is derived from state the model already holds, because the window is a pure function of the tab, its
cursor, its row count and the height.

## What the pointer can hit

- **A row's target is its whole line**, edge to edge, rather than the columns its text occupies: `Y`
  alone picks the row. Both lines of a Reconnect row — its title and its metadata — are that row; the
  blank separator between two rows belongs to neither.
- **A tab's target is its label cell.** The hit test measures the bar through the same cell text the
  bar renders, so only a cell's own columns select it — the single space joining the two cells, and
  every column past the last cell, hit nothing.
- **Everything else is inert**: the blank lines, the two scroll indicators, the filler, the footer,
  and the New tab's `no repositories found` line, which stands where rows would be without being one.

## The click acts at once

A **left press** is the click — it acts on the press and not the release, which is what makes one
press one action — resolved against the frame that was on screen when the event arrived. On a row it
does exactly what Enter on that row does, a create in the clicked folder or an open of the clicked
session, whether or not that row was the highlighted one; there is no click-to-highlight step and no
double click, so a stray press launches or reconnects something. On a tab label it selects that tab,
which is all there is to do to a tab, and selecting the tab already selected changes nothing. Every
other button, and every release, falls through inert, as an unbound key does.

## Hover marks the row a press would act on

The chevron sits on the **hovered** row while the pointer is over one and on the cursor row otherwise,
and the keyboard highlight does not move: the pointer moves the chevron, and nothing moves the accent
title off the cursor row. The chevron is rendered *inside* the marked row's own title style, so it
takes that line's colour — the accent when the marked row is the cursor row, the terminal-default bold
elsewhere. Every other row keeps its chevron-width indent, so the titles stay in column whichever row
carries the marker.

Hover runs through the **same** hit test as the click, so the chevron can never mark a row a press
would miss. Rows alone get the affordance: a tab carries no chevron, and a click on one merely
switches tabs, so it carries none of the risk a whole-line row target does.

**The hover is derived, not carried.** The model keeps the pointer's last reported position — moved by
motion messages only, and seeded to a negative row that the hit test already answers with no hit — and
re-resolves the hover from it after **every** message. A cursor move, a tab switch and a resize each
re-lay the row block under a pointer that did not move, so a hover kept from the previous frame would
mark a row a press does not activate, or no row at all. Over anything that is not a row the hover
stays clear, which returns the chevron to the cursor row and renders exactly what the picker renders
before any pointer arrives.

## The wheel is not hit-tested

The picker owns the whole alternate screen and has exactly one row list on it, so a wheel event
anywhere in the frame moves the **selected** tab's cursor, one row per event, through the same clamped
setter the arrows use ([picker-frame.md](picker-frame.md)). There is no scroll offset to move instead:
the window is derived from the cursor, so scrolling the list *is* moving the cursor, and the cursor can
never leave the window it is scrolling. Because the click and not the wheel is what activates, a notch
alone opens nothing. The horizontal wheel carries nothing to move here and is inert.
