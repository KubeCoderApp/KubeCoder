# The environment view's two lists

Which environments the environment view lists, the empty list's welcome, the title's swap between
the two lists, and the "Open Environment…" pick that reaches every environment. A row's
presentation is [environment-rows.md](environment-rows.md), its verbs
[row-actions.md](row-actions.md).

## D298 — the default list hides what needs nothing of the operator

The view shows one of two lists at a time, computed by `lib/env-list.ts`'s `environmentList` on
every render. It opens on the **default** list: every environment but the cleanly stopped and the
cleanly managed. The **hidden** list holds exactly what the default one leaves out.

- **Cleanly stopped** (`cleanlyStopped`) is the bot's Stopped-list predicate (D273): status
  `stopped`, mode `normal`, no issue of either severity.
- **Cleanly managed** (`cleanlyManaged`) is its analogue for an environment a client manages
  ([D296](../../controller/docs/lifecycle/operations.md#the-managing-client-d296)): `managedBy` set,
  any status but `error`, mode `normal`, no issue. A managed environment in error, in recovery or
  carrying an issue is the operator's problem whoever manages it, so it is shown. `managingClient`
  reads a null, empty or absent `managedBy` alike as none, so a controller older than the field
  shows every environment as the operator's own.
- **The environment this window is attached to is always in the default list**, whatever its
  state, and so never in the hidden one; the attachment settling re-renders the view and moves it
  in.

It is a view filter, not grouping nodes: the rows keep their label order and their stable ids
([environment-rows.md](environment-rows.md)), and the hidden list is one list in the same order, not
split by status. **Nothing is persisted**: which list is shown is a field of `FleetTree` and of
nothing else, so every window opens on the default list, as every Telegram list does, and the list
cannot silently grow long again. The bot's own environment list (D273) does not take the managed
half. The capacity view is not filtered at all: it reads its own route, and a managed environment
holds a node slot like any other ([capacity-view.md](capacity-view.md)).

## The empty default list's welcome

Two `viewsWelcome` entries on the environment view, beside the first-run ones
([credential.md](credential.md)). Both need `credentialState == ready` and
`!kubecoderDesktop.hiddenListShown`, and they are exclusive on
`kubecoderDesktop.hiddenEnvironments`:

| `hiddenEnvironments` | The welcome |
| --- | --- |
| `none` | `No environments are running.` |
| `some` | the same line, and a **Show stopped and managed environments** button running the eye's command |
| `unloaded` | nothing |

`unloaded` holds while the window has no fleet it has read — the store's `seeded` change sets the
tree's `loaded` flag and `cleared` drops it — so the welcome claims nothing about a fleet still
being fetched. Both context keys are published from the render, each only when its value moves.

## The title's swap

The eye (`kubecoderDesktop.showHiddenEnvironments`, `$(eye)`, titled *Show hidden environments*)
and the Back arrow (`kubecoderDesktop.showDefaultEnvironments`, `$(arrow-left)`, *Back*) are two
`view/title` entries at `navigation@0` with inverse `when` clauses on
`kubecoderDesktop.hiddenListShown`, so the title shows one of them at a time; the ordinal sorts it
ahead of the `+` (`navigation@1`) and help (`navigation@2`). Both need a ready credential. Neither
is on the palette: each acts on what the view shows, and the view's title is where it is drawn. A
window on the hidden list stays on it when the credential drops.

A start swaps the view back too. When the controller accepts a start of an environment of the
operator's own while the hidden list is shown, `FleetTree.started` takes the view to the default
list, which is where that environment goes as it leaves `stopped` (`startLeavesHiddenList`). A
managed environment stays hidden in any status but `error`, so starting one leaves the view where
it is, as does a start the controller refused.

The swap renames the view too. `EnvironmentsPresentation` sets `TreeView.title` from the list a
render drew, only when it moves: `Environments - hidden` over the hidden list, empty or not, and
`Environments` over the default one — the view's `name` in `package.json`, which
`test/manifest.test.ts` holds it to, so swapping back restores what the host drew before.

Over the default list the header also counts what that list hides, in `TreeView.description` —
the dimmed text the host draws after the title — set the same way: `7◻ 3☍` is seven cleanly
stopped environments and three cleanly managed ones. A kind with none hidden is left out, and the
description is absent when nothing is hidden. A managed environment counts as managed whatever its
status, so a cleanly stopped managed one is counted once. It is no message line, so it does not
hold back the empty default list's welcome. The hidden list carries none: the count belongs beside
the eye, and that list shows Back instead. It is the view's description rather than the eye's
label because a title action's text and tooltip are its command's manifest `title`, which the API
cannot change at runtime — so the eye's tooltip counts nothing either.

The rest of the title is [row-actions.md](row-actions.md#the-environment-views-title)'s.

## Every environment from the palette

**KubeCoder: Open Environment…** (`kubecoderDesktop.openEnvironment`) is a palette command gated on
a ready credential, as create is, with no button in the title. `runOpenEnvironment` takes it in two
`showQuickPick` steps, built by `lib/env-pick.ts`:

1. **The fleet as it stood when the pick opened**, the hidden environments included, under three
   separators — `running`, `stopped`, `managed`, in that order — each group in the views' natural
   order ([fleet-state.md](fleet-state.md)), and a group with no member drawing no separator. A
   managed environment is in `managed` whatever its status; `stopped` is an environment of the
   operator's own that is `stopped`; `running` is every other one, `error` and the transitional
   states included. That is why each item carries its status as its description, which a tree row
   does not.
2. **The picked environment's row verbs**, read once the environment is re-read from the store — a
   gone one says so. The step lists `environmentRowTokens`, the tokens the row's `contextValue` is
   built from ([row-actions.md](row-actions.md)), each mapped to the command its button or menu
   entry runs and labelled with that command's manifest title: the pick offers what the row offers
   at that status and nothing else (D232). The chosen verb runs that very command, handed the
   environment as a press hands it the row, so it re-reads, re-checks the slot and confirms exactly
   as the button does.

`test/manifest.test.ts` holds `rowVerbs` against the host's own match of the row's `contextValue`,
over every status, Samba share, open setting and attachment, and each label against its title.
How the host draws the pick — the separators, the description, type-to-filter — is
[testing.md](testing.md)'s list of what only a live VS Code can show.
