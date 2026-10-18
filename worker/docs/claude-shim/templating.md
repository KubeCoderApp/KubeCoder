# Replaying a capture

How the shim turns one of the captures ([goldens.md](goldens.md)) into this run's own stream,
transcript and status file: what it rewrites, what it leaves exactly as captured.

Golden lines decode with `UseNumber`, so a replayed event carries the captured digits rather than a
float rendering of them, and are then rewritten in place:

- the capture's session id — read off the records rather than pinned to a constant, so a re-capture
  needs no code change — becomes this session's;
- every `00000000-0000-4000-8000-…` identifier becomes a fresh v4 uuid, mapped consistently within
  one turn so a record's parent links still resolve, and remapped per turn so two turns never repeat
  one;
- the capture root's `work` and `home` directories become this run's `Cwd` and `$HOME`.

Only the unscripted turn's answer is rewritten: in the assistant message's text blocks, in the
`result`, and in each text block's `text_delta` partial messages — the whole answer in the block's
first delta and an empty text in the rest, so the deltas a reader concatenates add up to the text
the assistant event carries. The two scripted turns replay their captured text, thinking blocks and
all.

**The headless transcript** is the captured one minus its `attachment` records and its thinking-only
assistant record, split around the answer: the `queue-operation`, `user` and latch records are
written when the turn starts and the assistant record when it ends. The capture carries a
`last-prompt` record on either side of the answer, so a turn records its prompt twice. Every
timestamp is this turn's, so the worker's last-activity derivation resolves
([../sessions/last-activity.md](../sessions/last-activity.md)).

**The interactive transcript** is a different capture and a different shape — its user record's
`promptSource` is `typed` rather than `sdk`, it carries the `ai-title` record the title derivation
resolves from ([../sessions/session-title.md](../sessions/session-title.md)), and its
`stop_hook_summary` and `turn_duration` `system` records are replayed as captured, inside the turn
rather than closing it — a `last-prompt`, a second `ai-title` and the re-asserted bookkeeping follow
them. It splits at its
first user record: the bookkeeping the session opens with (`mode`, `permission-mode`, the latch,
`bridge-session`, `file-history-snapshot`) and the turn itself, which re-asserts every one of those
but the file-history snapshot; a session start writes both halves, every later turn only the second.
