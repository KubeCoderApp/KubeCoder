# The dev and production instances

This page is for a deployment that runs KubeCoder **twice**, to try a change out before it is used for
real. A KubeCoder that was installed once, by the steps of its own chart, is a single instance, and
nothing here applies to it.

The **two separate instances** are each a full KubeCoder of its own:

| Instance | What it is for |
| --- | --- |
| **Production** | the one you use for real project work |
| **Dev** | where changes to KubeCoder *itself* are tried out before they reach production |

They share nothing you can see. Each has its own environments, its own `/work` storage, its own
Telegram bot identity, and its own address. An environment you create on one does **not** appear on
the other — production and dev are two independent control planes that happen to run on the same
cluster. Dev is the smaller of the two: it has room for fewer environments at once, because it shares
the node with production.

## Which one am I talking to?

Look at the address. The two instances answer on two different addresses, and neither ever hands you a
link into the other: a port link, a logs link, this manual itself — everything you reach from one stays
on that one. The desktop VS Code extension starts out the same way: it drives the instance you
downloaded it from, until you change its settings
([which KubeCoder it talks to](vscode-desktop.md#which-kubecoder-it-talks-to)). The two bots are
separate Telegram bots, so you have two chats' worth of controls; both are allowed to message you, but
each drives only its own instance.

For everyday work you want **production**. Reach for **dev** only when you are trying out a change to
KubeCoder before it goes live for real — creating a throwaway environment there to see the new behaviour
in a running instance.

## How a change reaches each one

A change to KubeCoder never lands straight on production:

- **Dev updates on its own.** When a change to KubeCoder is merged, the dev instance is rebuilt and
  redeployed automatically. That is where the change is exercised — an environment created on dev runs
  the new build, and you watch it behave before anything touches production.
- **Production only moves when it is deliberately promoted.** Once a build has been proven on dev,
  someone runs a separate, manual promotion step to move *those exact bits* onto production. Production
  never updates on its own and never changes as a side effect of a merge — it changes only when that
  promotion is run.

So a new KubeCoder feature or fix shows up on dev first and on production only after it has been
promoted. If something behaves differently between the two, the likely reason is that dev is running a
newer build that has not been promoted yet.

Redeploying an instance restarts the environments running on it (their `/work` on disk survives) — see
[stopping, resetting, deleting](../behavior/lifecycle.md) for what a restart keeps and what it takes.

The instance itself is also briefly away while it redeploys: its old pods are shut down before the new
ones start, so for a moment its bot stops answering and its pages stop loading. That is deliberate, and
it needs nothing from you. Wait and retry; anything you sent in that gap simply did not arrive.
