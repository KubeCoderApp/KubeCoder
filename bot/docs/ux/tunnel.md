# The tunnel control

How the VS Code tunnel is presented on a running env. There is **no standalone tunnel screen** and no
Stop-tunnel control — the whole feature collapses into one dynamic button on the env-detail keyboard,
plus a one-off message for the rare device-login step.

The tunnel is not the only way into an env: the **Open** control opens the same pod over
[SSH](../../../docs/platform/ssh-transport.md), and it is simpler because the transport has no
lifecycle to drive — a URL button, no callback, no start ([button-rows.md](button-rows.md)).

## The dynamic button

`_tunnel_control(env)` renders nothing at all unless `capabilities.codeTunnel.enabled`. That flag is
deployment-wide, so the control is on every running env's keyboard or on none, whatever `state` a
stale snapshot carries — and where the deployment composes no tunnel the worker holds no tunnel
capability and answers the start route `409`, so the button could not work. Where it is on, the
button's identity depends on the live tunnel state in the env snapshot:

- **`active` with a surfaced https `url`** → an **`Open tunnel`** URL button that opens that link
  directly, client-side. No callback, no sub-screen.
- **Otherwise** → a **`Start tunnel`** callback button.

A Telegram inline URL button accepts only `http(s)` and `tg` schemes, so `Open tunnel` is possible only
because the surfaced URL is an https link: the controller offloads a tokenless redirect to the
`vscode://` deep link. The bot is a pure renderer of the URL it is handed — it constructs nothing.
That scheme restriction is why the SSH transport's plain `ssh ubuntu@<host>` target rides the card
**body** rather than a second button ([env-card.md](env-card.md)).

## Starting one

The `Start tunnel` tap starts the tunnel, then **GETs the env and re-renders the detail in place**.
That second call is not redundant: `start_tunnel` returns a `TunnelStatus`, not an `Environment`, so
there is no snapshot to render from — where a lifecycle verb answers with the env and re-renders
from it directly.

## Device login

Starting a tunnel can report `login_required` — a one-time device login shared across all envs. The
detail card still shows `Start tunnel` at that point (the tunnel is not active yet), so the bot
**additionally** posts a one-off message, not a navigable screen: only the live `TunnelStatus` carries
the device `verification_uri`, the `user_code` and an optional expiry, none of which is on the env
snapshot.

The message is **button-less** — there is no Refresh. After logging in the operator taps `Start
tunnel` again. Every operator-facing value in it is HTML-escaped.
