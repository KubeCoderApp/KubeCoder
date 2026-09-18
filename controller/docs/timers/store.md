# The timer store and its route families

A **timer** is a prompt the controller runs on a schedule, in one of a project's environments. This
doc covers how the controller holds timers: how a timer names its project, the file on the share,
the create rule, the zone `cron` is read in, and how every change reaches the fleet stream. The
resource, the routes and their status codes are the contract's
([controller-api.md](../../../docs/api/controller-api.md#timers--per-project-scheduled-prompts)).
Turning a stored timer into runs is [schedule.md](schedule.md), and one run is [runs.md](runs.md).

## A timer belongs to a project, compared by slug

`repo` (`owner/Name`) names the project, and every comparison goes through `timers.project_slug`,
which is `naming.slugify`: the key an env-id is built from. So a case-different reference names the
same project, and a project needs no environment for a timer to exist. The fleet list's `?repo=`
compares slugs too.

The environment-scoped family names no repo. `TimerService._env_project` reads the project from the
environment's own `metadata.json` record, and a timer of any other project is out of scope: a `404`,
the same as a timer that does not exist, never a `403`. The whole family rides one self-action,
`timers` ([auth.md](../architecture/auth.md#the-self-action-guard-is-default-deny)), and has no
run-now twin.

## One file on the share, read once

`TimerStore` (`timer_store.py`) holds every timer of the deployment in `<zfs>/system/timers.json`,
`{"timers": [...]}` in creation order, beside the other small deployment-wide files
([storage-and-metadata.md](../state/storage-and-metadata.md)). The file is deployment-wide rather
than under a project's `<slug>/` directory because a timer's project may have no environment, and
the fleet-wide list is then one read.

The file is read **once**, at construction. From then on the process's copy is authoritative: the
controller is a single replica, so every write goes through this instance. Reads are in memory, so
the list and get routes answer on the loop. A write — `add`, `delete(timer_id, in_scope)` or
`update(timer_id, change)` — is a whole-file read-modify-write under one lock, persisted
tmp-then-replace, and runs off the loop.

- **`update` is the scheduler's write.** It hands back `(before, after)` and commits nothing when
  the change leaves the timer as it was. A timer deleted meanwhile answers `None` and stays deleted,
  so a run that finishes after its timer's delete cannot bring the timer back.
- **`delete` takes its scope as a predicate evaluated under the lock.** That makes the env family's
  project check, and the one-off retirement's expiry check, one step with the delete.

`StoredTimer` is the wire `Timer` without two fields: `nextRunAt`, computed on every read by
`next_occurrence`, and `timezone`, echoed from the deployment. `TimerService.project` builds the
wire shape.

**An unreadable file refuses every write, on the minted-credential store's rule**
([client-credentials.md](../architecture/client-credentials.md)). An absent file is no timers. A
file that is present and yields no timer list is logged at `error` and reads as no timers. Every
write then raises `TimerStoreUnreadable`, which the routes answer `409 conflict` ahead of any `404`,
for the life of the process, rather than persist an empty set over timers still on disk. Startup is
never refused. One entry that does not read is dropped with an error naming it, and the next write
leaves it out.

## The create rule is shared, not copied

`TimerService.create` reuses the rules other routes already apply. `repo` goes through
`environment_service.require_repo_format`, the rule every surface-① body naming a repository
applies. The trimmed `title` goes through `rename_service.require_display_name`, the display-name
rule of `rename`, except that an empty title is refused rather than read as a clear. The full list
of `422` rules is the contract's.

`cron` goes through `timer_store.cron_expression`. The expression must be five fields with no random
(`R`) or hashed (`H`) field, because a drawn value would make an occurrence something other than a
function of the stored expression. It must be valid to croniter and fire at least once, and it is
stored with single spaces. `StoredTimer` applies the same function when the store reads the file. So
a stored entry is held to the create rule, and one the projection could not evaluate is dropped at
the read. Without that, the fleet stream's connect seed, which projects every timer, would refuse
startup.

## `cron` is read in the deployment's zone

`TimerService` resolves `config.timezone` once, at construction (`resolve_timezone`). The key is an
unvalidated operator pass-through ([config-model.md](../config/config-model.md)). So a name
`zoneinfo` cannot resolve falls back to UTC with an error log rather than refusing startup, and
every read's `timezone` is the zone in effect. `at` carries its own offset, is stored in UTC and is
unaffected by the zone.

## Every commit is a timer frame

The store has one observer (`TimerStore.observe`). It is handed the set as it stands, then every set
`_commit` writes, each call under the store lock, so it sees commits in order. `TimerService`
observes its store from construction on and hands `FleetStreamHub.publish_timers` the whole
projected set. The hub's own per-id gate picks out what moved
([fleet-stream.md](../surfaces/fleet-stream.md#the-timer-channel)).

So no write publishes for itself: every path through `_commit` publishes, and a write that changes
nothing publishes nothing. The observer runs under the store lock, so it must not block and must
never write the store. Both composition roots build the service after the fleet hub, because
constructing it seeds the hub with every stored timer.
