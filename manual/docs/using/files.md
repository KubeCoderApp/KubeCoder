# Reaching an environment's files from your desktop

An environment's source tree can be mounted as a network drive, so you can browse `/work` in your
own file manager and drag files in and out without a terminal or an editor session.

This is a **deployment-wide** feature: either your KubeCoder composes the file share into every
environment, or it composes it into none. There is no per-repository switch, and nothing in
`.kubecoder/config.yaml` turns it on or off.

## Is it on?

Two ways to tell, neither of which involves guessing:

- **On the environment's Telegram card.** A running environment whose KubeCoder serves the share
  carries a `Files (SMB):` line with the address on it, ready to copy. No line means no share.
- **From inside the environment**, [`kc env describe`](../reference/cli/kc-env-describe.md) lists
  `samba` under `capabilities:`.

## The address

```
\\<env-id>.envs.example.com\work
```

That is the environment's own hostname — the same one its [port links](telegram.md#the-environment-list-and-the-card)
use — and the share is always named `work`. Copy the line off the card rather than typing it: an
environment id ends in a short random suffix, and the card has the exact one. Where your deployment has
no DNS for its environments, use the IP address of the environment's Service in place of the name:
`kubectl get services` in KubeCoder's namespace lists it under the environment's id.

On Windows, paste it into Explorer's address bar or map it as a network drive. On macOS, use
**Go → Connect to Server** with `smb://<env-id>.envs.example.com/work`. On Linux,
`smb://<env-id>.envs.example.com/work` in a file manager, or mount it with `mount -t cifs`.

You will be asked for a username and password. Those are **your own KubeCoder file-share
credentials**, set up when this KubeCoder was deployed — they are not your GitHub login and not
anything the environment generates. If you do not have them, they are the operator's to hand out.

## Skipping the password prompt on Windows

Each environment has its own hostname, so ticking **Remember my credentials** in the Windows prompt
saves them for that one environment only, and the next environment asks again. Save them once for
every environment with a wildcard entry in Windows Credential Manager, from a normal command prompt:

```
cmdkey /add:*.envs.example.com /user:<username> /pass
```

`cmdkey` asks for the password and stores it. From then on Explorer opens any environment's share
without a prompt. The entry covers every SMB server whose name ends in `.envs.example.com`, not only
KubeCoder's, so Windows offers these credentials to any other share there too. `cmdkey /list` shows
the entry and `cmdkey /delete:*.envs.example.com` removes it.

Without a saved entry, Windows offers your own Windows sign-in first, which gets in only when it
carries the share's password. A Microsoft account set to sign in with Windows Hello alone carries no
password Windows can offer, so it is always prompted.

## What you get, and what you do not

- **`/work` only, read-write.** Your checkouts, exactly as the environment sees them — the same files
  the agent is editing, live. Files you create there are owned by the environment's own user, so the
  agent can read and write them straight away.
- **Including the shared repositories.** A repository the project marks
  [`shared: true`](../reference/config-yaml.md#repos) is on the share at its own path, with the same
  contents every environment of that project sees. It is the one thing here that is not this
  environment's alone: a file you change over the share changes it for all of them.
- **Not the home directory.** `~/.claude`, your git config, the caches — none of it is shared. Only
  the source tree.
- **A running environment only.** The share lives in the environment's pod, so a stopped environment
  has no share. Start it and the share comes back at the same address.
- **Nothing is copied.** It is the environment's live storage, not a synchronised mirror. A file you
  delete over the share is deleted in the environment, and a [Reset](../behavior/lifecycle.md#reset)
  wipes what you can see through it — everything except the shared repositories, which
  [belong to the project](../behavior/persistence.md) and survive it.

## When to reach for it

It is the right tool for moving *files*: dropping a large fixture into a repository, pulling a build
artefact or a report off an environment, opening something in a desktop application that has no
business being in a terminal.

It is the wrong tool for editing code. Use [the VS Code tunnel](../behavior/tunnel.md) or
[Remote-SSH](../behavior/ssh.md) for that, whichever your KubeCoder offers — either attaches your
editor to the pod itself, so extensions, the language server and the running processes are all the
environment's rather than your laptop's.

Where this KubeCoder runs [an SSH server](../behavior/ssh.md), `sftp` and `scp` reach the same files
from a terminal, and an SFTP client such as WinSCP reaches them from a desktop. The share is the
friendlier route for browsing; SFTP is the one that needs no mount.

## A word on exposure

The share is authenticated, and it is reachable to anything that can reach the environment's address
on your network. It is a plain SMB service in the environment's pod, not a hardened gateway — keep
it on the LAN, never expose it beyond, and treat access to it as access to the environment.
