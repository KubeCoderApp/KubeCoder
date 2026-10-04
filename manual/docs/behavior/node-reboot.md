# When the node is rebooted

KubeCoder runs on one node, and that node is rebooted from time to time — an OS update, usually on a
schedule. Everything on it goes at once: every environment's pod, KubeCoder itself, and the Telegram
bot. This page is what that does to your environments, what comes back without you, and what to
look at afterwards.

| An environment that was | Comes back |
| --- | --- |
| **running** | **Yes** — KubeCoder starts it again on its own, once |
| **stopped** | No. It stays stopped; starting it is yours to press |
| **in `error`** | No. It stays in `error`, carrying the explanation it already had |

## What goes down

The reboot drains the node, so every pod on it is removed. That includes KubeCoder itself, which
goes at the same time as the environments it runs.

**A drain is not a fault.** Kubernetes marks a pod it removes to empty a node as removed on
purpose, and KubeCoder reads that mark: an environment that goes this way is not put into `error`
for it, whether KubeCoder was still up to watch its pod go or already down itself.

Nothing **on disk** is touched. Your checkouts under `/work`, your uncommitted changes, the home
caches, each environment's address and identity, your services' data — a reboot is a pod teardown,
and a pod teardown keeps all of it (see [what survives, and what does not](persistence.md)).

## What comes back by itself

**An environment that had a pod is started again.** When KubeCoder comes back it finds the
environments that were up with no pod left under them, and starts each one — no Retry, nothing for
you to press. A **stopped** environment stays stopped and one already in `error` stays in `error`;
only the ones that were actually running come back.

**It tries once.** Those are ordinary [Starts](lifecycle.md#start), so there has to be room on the
node for them. An environment the environment cap refuses reads `error` saying so — *the environment
could not be brought back up* — and KubeCoder does not try a second time: Start it yourself once
there is room. An environment whose start *is* accepted and then fails to build ends up in `error`
the way any failed build does, carrying that build's own explanation.

## Your Claude sessions

Sessions are processes in the pod, so the reboot takes every one of them.

**Interactive sessions come back.** The environment keeps a durable record of them and relaunches
each one as it starts, resuming where it left off. A session that was mid-task is
[told to carry on](sessions.md#a-session-interrupted-mid-task-is-told-to-carry-on) as its first turn
back — the restart was routine infrastructure, not a fault in its work, and it should not go looking
for one. A session that [asked to be nudged](sessions.md#a-session-can-ask-to-be-nudged-before-a-restart-it-expects)
is woken too: the request fires at whichever restart arrives first, and a reboot it did not ask for
counts.

**Headless sessions do not.** They live in the worker's memory, and the reboot takes the session and
its log with it. Anything driving KubeCoder headlessly has to notice and start again
([what survives a pod restart](sessions.md#what-survives-a-pod-restart)).

## The VS Code tunnel

Where an environment has a tunnel, it lives in the pod, so it goes with it and is rebuilt when the
environment comes back — your local VS Code has to reconnect. How the reservation behind it is held
and released while an environment is down is on
[the tunnel page](tunnel.md#stopping-restarting-and-the-reservation-limit).

## No message reaches you while it happens

The Telegram bot is on the node too, and it comes back a little after KubeCoder does. The bot
alerts on the changes it *watches* happen, so everything that moved before it was up — including an
environment that could not be brought back — is simply the state it finds when it connects, and it
adopts that silently ([what you are told](../using/telegram.md#messages-the-bot-sends-on-its-own)).
Nothing announces it afterwards.

The cards are still right: whatever KubeCoder recorded is on them. After a reboot the card is the
only place the news is, so go and look rather than waiting to be told.

## What to look at afterwards

- **The environment list.** Anything reading `error` did not come back. Its card says why — the cap
  refused it, or the build failed — and **Retry** is a Start once you have fixed the reason
  ([errors and warnings](lifecycle.md#errors-and-warnings)).
- **[Capacity](../using/telegram.md#the-capacity-view)**, if an environment was refused for room. It
  says how many of the node's slots are taken, so you can see what to stop before starting it.
- **Your headless sessions**, which are gone and will not be relaunched.
