# Claude sessions

A session is one Claude conversation running inside the environment, with a name and a working
directory. An environment can hold several at once, and they outlive the terminal you started them
from.

## Names

Sessions are named `claude`, `claude-2`, `claude-3`, … — the lowest free name is assigned when a
session is created. The scheme is **shared**: a name belongs to exactly one session, whatever kind
it is, so `claude-2` is never ambiguous. When a session ends, its name becomes free again.

## The two kinds

**Interactive** sessions run Claude in a terminal (a `tmux` session inside the pod). You attach a
terminal to one and talk to it; detach, and it keeps running. This is what you get from
[`kc session`](../reference/cli/kc-session.md) and from Telegram.

**Headless** sessions have no terminal. They are driven programmatically — you send a prompt, the
turn runs, you get the response back — which is what makes them the shape automation uses. Create
one with [`kc session create-headless`](../reference/cli/kc-session-create-headless.md), drive it
with [`kc session send`](../reference/cli/kc-session-send.md).

Both kinds answer to [`kc session status <name>`](../reference/cli/kc-session-status.md) and
[`kc session end <name>`](../reference/cli/kc-session-end.md) — `end` is idempotent, so ending a
session that is already gone is fine.

### Driving an interactive session

```sh
kc session                    # the smart default: create, open, or offer a picker
kc session create             # a fresh session in the current directory, attached
kc session reconnect          # the picker for this directory's live sessions
kc session attach claude-2    # attach a named live session (never creates one)
```

From Telegram, the **Sessions** view on a running environment lists them and gives you **Start new**
(with a folder picker when there is more than one candidate), plus **Stop** and **Clear** per
session. *Clear* relaunches the session under the same name in the same directory with a clean
context — one fresh session in the same slot.

### Driving a headless session

```sh
name=$(kc session create-headless --cwd work/myrepo)
echo "summarise the failing test" | kc session send "$name"
kc session end "$name"
```

Three rules matter:

- **One message in flight, no queue.** A `send` to a session that is still working is **refused**,
  not queued. Wait for the turn to finish, or interrupt it.
- **[`kc session interrupt`](../reference/cli/kc-session-interrupt.md)** kills the turn that is
  running and hands the session back idle. It does nothing to an idle session.
- **An idle headless session is reaped after an hour.** Its name is released and its log deleted.
  Any activity resets that clock, and a session that is mid-turn is never reaped out from under
  itself.

## What survives a pod restart

Every pod restart — a Stop and Start, a `full-sync`, a node moving the pod — cuts the same line:

| | Interactive | Headless |
| --- | --- | --- |
| Survives a restart | **Yes.** The environment keeps a durable record of them and relaunches every one on the way back up, resuming where it left off. If a session cannot be resumed, its slot is kept and a fresh session takes its place under the same name. | **No.** They live in the worker's memory, and the restart takes them — the session, and its log with it. |

A headless session's continuity is not lost with it, though: keep the session id you got when you
created it (or from the result of a turn), and create a new headless session with
`--resume <sessionId>` to pick the conversation back up.

A **Reset** is harsher than a restart: it wipes the durable record too, so the environment comes back
with no sessions at all. See [the lifecycle page](lifecycle.md#reset).

Whether an environment with no sessions **seeds one automatically** at startup is a deployment-wide
setting, not something `.kubecoder/config.yaml` controls. Where it is off, a fresh environment starts
with no sessions and waits for you to open one.

## What VS Code restores

The environment ships a small VS Code extension, installed into the tunnel automatically. When your
editor connects to the pod, it opens **one terminal panel per live session**, freshly attached with
`kc session attach`. That is the whole job — and the two halves of it are worth being precise about:

- **It reopens panels. It does not create sessions.** If the pod restarted, the sessions it attaches
  are the ones the environment itself brought back. If there are none, you get no panels; nothing
  here revives a headless session or invents an interactive one.
- **Panels are scoped to your open folders.** A session is opened when its working directory sits
  inside one of the workspace folders you have open. With **no** folder open, every live session gets
  a panel. Panels are ordered by name (`claude`, `claude-2`, … `claude-10` — in that order, not
  alphabetically), and the first one takes focus.

A session that already has a panel open is never opened twice, and the panels are *transient* — VS
Code will not resurrect them as dead shells after a window reload; the extension reopens the live
ones instead.

**A session created later gets a panel too.** Start one from Telegram, or with `kc session` in some
other terminal, and a panel for it appears in the connected editor on its own — without stealing
your focus.
