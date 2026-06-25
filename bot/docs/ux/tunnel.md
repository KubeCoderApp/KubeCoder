# Tunnel control

How the VS Code tunnel is presented on a running env. There is **no standalone tunnel screen** and no
Stop-tunnel control — the whole feature collapses into one dynamic button on the env-detail keyboard,
plus a one-off message for the rare device-login step (D089, clause e).

## The dynamic control

`_tunnel_control(env)` (`render.py`) returns a single button whose identity depends on the live
tunnel state in the env snapshot. It is unconditional on a running env (it does not gate on whether
the tunnel capability is enabled — only on its state):

- **Active, with a surfaced https `url`** → an **`Open tunnel`** URL button (`url_button`) that opens
  that link directly — no callback, no sub-screen.
- **Otherwise** → a **`Start tunnel`** callback button (`CB_TUNNEL`) that starts the tunnel and
  re-renders the detail in place.

A Telegram inline URL button accepts only `http(s)` / `tg` schemes, so `Open tunnel` is only possible
because the surfaced URL is an https link (the controller offloads a tokenless redirect to the
`vscode://` deep link, D088/D089). The bot stays a pure renderer of the URL it is handed — it does not
construct the link. (Acceptance BT-01/BT-02, slice 027.)

## Device login

Starting a tunnel can report `login_required` (a one-time device login shared across all envs). The
bot posts this as a **one-off message** (`tunnel_login_message`), not a navigable screen: the live
`TunnelStatus` carries the device `verification_uri`, the `user_code`, and an optional expiry, which
the env snapshot does not. The message is button-less — after logging in, the operator taps
`Start tunnel` again. Operator-facing values are HTML-escaped. (Acceptance BT-04, slice 027.)
