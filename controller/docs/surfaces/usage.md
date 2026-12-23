# The subscription's usage poll

`UsagePoller` (`usage.py`) reads the Claude subscription's usage off its OAuth usage endpoint
(`USAGE_URL`, `https://api.anthropic.com/api/oauth/usage`) on a fixed poll, and holds the latest
`UsageReading` in memory: the five-hour and weekly figures, and the endpoint's whole answer beside
them. That one reading is all the controller has to say about the usage: `GET /usage` answers it, and
the fleet stream's `usage` channel pushes it ([fleet-stream.md](fleet-stream.md#the-usage-channel)).
The body, the stale reasons and the channel's wire rules are the contract's
(`../../../docs/api/controller-api.md`, § Usage and § The usage channel); this doc is the mechanism
behind them. Where the poll sits in the lifespan is
[startup-and-daemons.md](../architecture/startup-and-daemons.md).

## A fixed poll of the endpoint, on a token it never refreshes (D299)

**D299 — the reading comes from a fixed 10-minute poll of the OAuth usage endpoint alone, on the
shared credential's access token, which the controller never refreshes.**

- **The endpoint, not the sessions' `rate_limit_event` frames.** A frame arrives only while some
  session runs, so a reading built from them would cover the fleet's busy hours and leave a gap
  everywhere else.
- **A fixed poll, not a read-through cache.** `POLL_INTERVAL_SECONDS` is 600, the first poll runs
  at `start()`, and the route never calls the endpoint. How often the endpoint is called is
  therefore the controller's own choice, whatever its clients do — predictable, and fresh enough
  for a usage figure.
- **Never a refresh.** The token is the shared home's `.claude/.credentials.json`'s
  (`CREDENTIALS_PATH`, under `StorageConfig.home_mount_path`), the one file every env pod's `claude`
  reads and refreshes. Its refresh token is single-use and rotating, so a second refresher would
  race every `claude` in the fleet for it
  ([live-verification.md](../../../docs/operations/live-verification.md#never-copy-claude-credentials-between-envs)).
  The controller reads the file afresh on every poll and never writes it.

The accepted cost of the last rule: the access token expires, and only a running `claude` refreshes
it. With nothing running anywhere in the fleet, the poll finds the token past its `expiresAt`, makes
no call, and the reading stays `token-expired` until a session somewhere
refreshes the file; the next poll then picks the new token up.

## What a poll reads, and what it never lets out

`read_access_token` takes `claudeAiOauth.accessToken` and `claudeAiOauth.expiresAt` (epoch
milliseconds) and nothing else of the file; a missing file, one that does not parse, or one without
both is `no-credential`. `AccessToken.value` is `repr=False`, and no log line carries the token or
the endpoint's whole answer. A failed call logs its status code or an exception's class name. A body
the poll cannot read logs the parser's error, or the field that stopped it with the value it holds;
an answer it cannot send on logs an exception's class name.

The call sends `USAGE_HEADERS` — `anthropic-beta: oauth-2025-04-20`, a Claude Code `User-Agent`
and `Accept: application/json` — beside the bearer. That is the header set the endpoint was seen to
answer; whether it needs the Claude Code user agent was never tested. The call rides the poll's own
`httpx` client, `usage_http_client`, under `USAGE_TIMEOUT_SECONDS` (15 s)
([wiring.md](../architecture/wiring.md#seven-httpx-clients-four-timeout-regimes)).

`parse_windows` reads the figures off a `200` body. Both `five_hour` and `seven_day` must be present;
a window the endpoint answers `null` for is left out, and so is one with a figure but a `null`
`resets_at`. A window that is not an object, a `utilization` that is not a number, a `resets_at` that
is not an ISO time with an offset, or a value that overflows its conversion makes the reading
`endpoint-error`. The share is the endpoint's percent ÷ 100. `resetsAt` is cut to the whole second
because the endpoint's sub-second part differs between its fields, so it is noise, and `takenAt` is
cut the same way.

## Backoff

A **failed call** — refused, rate-limited, answered any other non-`200`, unreachable, or answered a
body it cannot read — keeps the last windows and
`takenAt`, marks the reading stale with its reason, and doubles the held delay, `_backoff`, from
600 s up to `MAX_BACKOFF_SECONDS` (an hour). A `Retry-After` on a failed answer, in seconds or as an
HTTP date, is waited out when it asks for longer. Only a `200` with a readable body brings the delay
back to 600 s. A poll that makes **no call** — `no-credential` or `token-expired` — waits 600 s and
leaves the held delay as it was, so it neither counts as a failure nor clears one. A poll that raises
is logged and followed by the next one 600 s later; nothing a poll does ends the loop.

## The whole answer, raw, after every poll (D311)

**D311 — the reading carries the endpoint's whole answer as it came, beside the two windows the
controller reads off it, and every poll sends its reading on the fleet stream.**

- **Raw, not a wider reading of our own.** `windows` is the controller's interpretation of two of
  the endpoint's fields. `answer` is all of them, and nothing here interprets it, so a client reads
  whatever the endpoint says without waiting for the controller to learn it. That holds for an answer
  whose windows cannot be read, too.
- **Every poll, not every change.** The controller keeps no history of readings and the stream
  replays none, so a client that records the usage over time has only what it is sent. One that wants
  changes alone can compare two readings itself.

`_hold_answer` takes the body before `parse_windows` does, and `_answer` then goes into every
reading, fresh or stale. A `200` whose body is a JSON object that can be sent on replaces it; no
other outcome touches it.

**`sendable` decides what can be held.** An answer that does not serialise would raise in each
subscriber's stream and in each `GET /usage` until the next one replaced it. So `sendable` puts
U+FFFD in place of each unpaired surrogate, which JSON can escape and UTF-8 has no form for, and then
serialises a reading holding the result. When that raises, as it does for an answer nested too deep,
the answer held before stays. The nesting limit is therefore the serialiser's own, not a number kept
here.

Every reading a poll ends in goes through `_settle`, which holds it and hands it to `publish` — the
fleet stream hub's `publish_usage`, wired at composition. It is held first and published after with
no `await` between, which is what makes a subscriber's connect seed and a concurrent publish one
frame ([fleet-stream.md](fleet-stream.md#the-usage-channel)).

The reading lives in memory only: a controller restart starts again at `no-reading-yet` and re-polls
at once.
