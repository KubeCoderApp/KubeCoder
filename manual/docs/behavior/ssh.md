# Connecting over SSH

An environment runs its own SSH server, so you can reach it the way you reach any other machine:
`ssh` from a terminal, `sftp` or WinSCP for files, and VS Code's **Remote-SSH** for an editor
attached to the pod. It needs nothing but the network the environment is on — no sign-in, no
external service, and no tunnel. It does not wait on the environment's own start-up either: an
environment that came up but could not finish its
[setup steps](../reference/config-yaml.md#setup) is still reachable this way, which is often how you
find out what went wrong.

This is a **deployment-wide** feature: either your KubeCoder runs an SSH server in every
environment, or it runs one in none. There is no per-repository switch, and nothing in
`.kubecoder/config.yaml` turns it on or off.

## Is it on?

- **On the environment's Telegram card.** A running environment you can reach carries an **Open**
  button. It is absent while the environment's SSH server is not up.
- **From inside the environment**, [`kc env describe`](../reference/cli/kc-env-describe.md) lists
  `sshd` under `capabilities:`, with the state it is in.

## The address

```
ssh ubuntu@<env-id>.envs.example.com
```

That is the environment's own address — the same one its [file share](../using/files.md) and its
[port links](../using/telegram.md#the-environment-list-and-the-card) use — on the standard port 22.
The user is always `ubuntu`: the environment's own user, the one the agent runs as. Every
environment has an address of its own, so copy it off the card rather than typing it out: where your
KubeCoder serves the file share, the `Files (SMB):` line carries it. From inside the environment,
[`kc env describe`](../reference/cli/kc-env-describe.md) gives it as `reached at:`.

## Setting your workstation up, once

**Your key.** Login is by public key, and the accepted keys are the *deployment's*: they are listed
as [`sshd.authorizedKeys`](../reference/controller-yaml.md#sshd) in the deployment's
`controller.yaml`, and every one of them can log in to every environment. Hand your public key to
whoever deployed this KubeCoder. Nothing you write into `~/.ssh/authorized_keys` *inside* an
environment is read.

**Host trust — where the deployment has a host CA.** A KubeCoder that has DNS for its environments can
be configured to sign each environment's host key into a host certificate, covering both `<env-id>`
and its full name, with `.envs.example.com` after it
([`sshd.stepCa`](../reference/controller-yaml.md#sshd)); it is optional, and without it environments
serve bare host keys. Whoever deployed this KubeCoder knows which it is — and so does the card, since
an environment that *should* be certified and is not [says so as a warning](#when-you-cannot-get-in).

Where there is one, a single `@cert-authority` line in your `~/.ssh/known_hosts`, naming that CA's
public key and the host pattern it may vouch for, trusts every environment there will ever be. The
pattern goes by the environments' names, so it takes DNS for them, as the host CA itself does:

```
@cert-authority *.envs.example.com ssh-ed25519 AAAA… host-ca
```

No per-environment entry, no host-key prompt on an environment you have never opened, and no
`known_hosts` churn when a pod is recreated — or when a [Reset](lifecycle.md#reset) gives an
environment a new host key, which the same CA signs. If your workstation already trusts that CA for other
machines on the network, there is nothing to do here.

Without the line you answer one unknown-host prompt per environment instead. That is a prompt, not a
failure.

**Host trust — where the deployment has no host CA.** Every environment shows the same host key, and
you answer one unknown-host prompt per address. An address you trusted stays trusted: through a
[Reset](lifecycle.md#reset), and when a later environment gets the address of one you deleted. The
prompt is that deployment's normal behaviour rather than a fault.

**A `~/.ssh/config` stanza is optional.** VS Code needs none: the link it is handed carries the
user. For plain `ssh`, `sftp` and `scp`, a stanza saves you typing `ubuntu@` and points at the key
when it is not your default identity. It goes by the environments' names, so it works only where your
KubeCoder has DNS for them:

```
Host *.envs.example.com
  User ubuntu
  IdentityFile ~/.ssh/id_ed25519
```

**On Windows, VS Code asks what the remote is.** The first Remote-SSH connection to a host may ask
you to pick the remote platform — answer **Linux**. It is asked once per address.

**WinSCP** wants the SFTP protocol, the host, the user `ubuntu`, and your key in PuTTY's own format
(convert an OpenSSH key with PuTTYgen). Host-CA trust is configured under PuTTY's **Host CA**
settings; without it, the result is a one-time host-key prompt rather than a failure.

## Opening it in VS Code

Tap **Open** on the environment's card. It hands your local VS Code a Remote-SSH link and opens a
**new** window on the environment's working directory — or, when the project root holds exactly one
`*.code-workspace` file, that workspace file — leaving whatever you already had open where it was.
From the editor instead of the card, *Remote-SSH: Connect to Host…* with
`ubuntu@<env-id>.envs.example.com` reaches the same place. So does
[the desktop extension](../using/vscode-desktop.md), which puts two buttons on the environment's
row: an arrow that opens it in the window you are already in, and a window-with-plus that opens a
new one.

The first connection to an environment downloads the VS Code server into the environment's home,
which [survives a pod restart](persistence.md), so later connections skip it. Each start keeps only
the servers the environment ran most recently
([what is kept](persistence.md#per-environment-the-persistent-overlays)), so a window from a VS Code
version it has not run lately downloads its server again.

**The session-restore extension installs itself.** (That is the in-environment one; the
[desktop extension](../using/vscode-desktop.md) is separate and you install it yourself.) A
Remote-SSH window gets the same extension a
tunnel window gets — the [restored session terminals](sessions.md#what-vs-code-restores), the
errors-and-warnings indicator and the KubeCoder commands, all of it described on
[the tunnel page](tunnel.md#once-you-are-attached). You install nothing.

KubeCoder installs it **once per environment start**, into a VS Code server in the environment — on
a brand-new environment, the one your first connection downloads, a moment after that download
finishes. So the very first window onto a brand-new environment may need one
reload before the panels are there. After that it stays put: the extension lives in one place the
environment's home shares between every VS Code server in it, so later windows already have it, and
so does a newer server VS Code downloads for itself when it updates. If it ever goes missing —
you uninstalled it from a window, or VS Code tidied it away — [restart](restart.md) the environment
and it is put back; nothing else reinstates it.

## From a terminal, and from a file manager

- **A shell.** `ssh ubuntu@<env-id>.envs.example.com` lands you in the environment with its own
  `PATH` and its own variables, so `kc` and the project's tooling are there exactly as they are in a
  tunnel terminal.
- **Files.** `sftp` and `scp` work, and so does any SFTP client. For browsing `/work` in a desktop
  file manager, [the file share](../using/files.md) is the friendlier route.
- **Port forwarding.** `ssh -L 8080:localhost:8080 ubuntu@<env-id>.envs.example.com` brings a port
  the environment listens on to your own machine, including one that is not in its
  [`ports:`](../reference/config-yaml.md#ports).
- **Agent forwarding is refused.** `ssh -A` gets no agent inside the environment. The environment
  holds the credentials it is meant to hold, and your workstation's keys are not among them.
- **X11 forwarding is off**, and there are no passwords: public key or nothing.

## SSH or the tunnel?

Both attach your editor to the same pod. Each is a switch of its own, so your KubeCoder may offer
one, both or neither; where it offers both, take whichever suits.

- **SSH is local and self-contained.** It needs only the network the environment is on, so it keeps
  working when the outside world does not — and it is the only one of the two that also gives you a
  plain shell, `sftp` and port forwarding.
- **[The tunnel](tunnel.md) reaches an environment from anywhere**, over VS Code's own tunnel
  service, which is what you want when you are not on the same network. It is signed in centrally
  and there is a limit on how many run at once.

## When you cannot get in

- **A stopped environment has no SSH server.** Start it and it comes back at the same address, with
  the same host identity.
- **An environment reports its own trouble** on the card, as
  [warnings](lifecycle.md#errors-and-warnings) — that its SSH transport is *down* (the server in it
  is not accepting connections; the rest of the environment is unaffected), that it has *no SSH host
  identity* yet, or that its host key is *not certified*, which costs you an unknown-host prompt and
  nothing else. A certificate that arrives late is applied without dropping the sessions you already
  have.
- **The one warning that will cost you access** says the environment's *host certificate is about to
  expire*. On a deployment that signs them, it appears once that certificate has a day or less of
  life left — and it stays up once the day runs out and the certificate has actually lapsed. Either
  way it means KubeCoder has been failing to renew it for long enough to matter. While there is
  still time on it nothing is wrong yet; once it lapses, a workstation carrying the
  `@cert-authority` line [above](#setting-your-workstation-up-once) refuses the connection outright
  rather than falling back to the key underneath — `Certificate invalid: expired`. **This one is for
  whoever runs KubeCoder**, since the renewal is theirs; if you need in before they fix it, take the
  `@cert-authority` line out of your `~/.ssh/known_hosts` and you are back to a one-off unknown-host
  prompt per environment. The card's **Open** button stays on all the same, and works for anyone who
  never had that line.
- **An environment built before the transport was turned on has none of it** until its pod is next
  built — the deploy's own roll, or a [restart](restart.md).

## When a connection drops

Ending a connection — `exit`, or closing the VS Code window — ends its session on the environment
at once. A client that vanishes without ending it — a workstation that crashed or was switched off,
a network that went away — leaves its session open for about 15 to 16 minutes. The server's check
for a dead client runs only while the connection is quiet, and a Remote-SSH connection rarely is, so
the session lasts until the environment's network stack gives up retrying. Until then it counts as
an open session, and the environment as in use.

## A word on exposure

Port 22 on the environment's own address, reachable to anything that can reach it on your network,
and authenticated by key alone. A login is the environment's own user — the same user the agent
runs as — so it is full access to the environment: `/work`, the home directory, and every token the
environment holds. Keep it on the LAN, never expose it beyond, and treat access to it as access to
the environment.
