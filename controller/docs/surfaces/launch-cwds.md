# The launch-folder list — computed off the share

`GET /environments/{envId}/sessions/cwds` is the controller's own answer, not a proxy:
`LaunchCwdService.list` (`launch_cwds.py`) applies the launch-folder rule to the env's `/work` on
the ZFS share, in every env status and with no call to the worker. The rule, and why the controller
and the worker each implement it, are
[launch-cwd-discovery.md](../../../worker/docs/sessions/launch-cwd-discovery.md#one-rule-two-implementations-d309)
(D309); the wire shape is the contract's
([controller-api.md](../../../docs/api/controller-api.md#get-environmentsenvidsessionscwds--list-launch-cwd-candidates)).
This doc is what only the controller's side has: the inputs it reads per status, how far the read
reaches, and how it runs git. The read touches disk and k8s and runs git, so it runs off the event
loop; nothing is cached, so a commit or a staged `CLAUDE.md` shows on the next call.

## Which repos and launch folder it reads

The inputs follow the env's status, as the [project list](project-list.md)'s do. A `running` env
with a pod in the watch cache is read **as its pod was composed**, so the answer is the one its
worker would give: `repoDirs` and `cwd` off the env ConfigMap's `env.json`
([env-configmap.md](../kubernetes/env-configmap.md)), and each shared repo from
`LivePod.shared_repo_mounts`, the `sharedrepo-<slug>` mounts on the live pod. A running env whose
ConfigMap is missing, or whose `env.json` does not parse or lacks either key, is logged and read as
below rather than refused.

Every other env is read **as its next start composes it**: `config.yaml` as it stands, through the
same `validate_shared_repos` a bring-up applies — the primary repo's folder, then each extra's
`path`, the launch folder `cwd` or else the primary's folder — with the shared mounts from
`pod_paths.shared_repo_mounts`, the derivation the [env file routes](env-files.md)' `pod_view` uses.
A `recovery` env, an absent file and an invalid one (an unmountable shared repo included) all read
as the primary repo alone, launching in its folder: unlike `pod_view`, an invalid file is no
refusal here. No status is refused: an env with no checkout yet answers the empty list beside its
`configuredCwd`, and only an unknown env is `404`.

## Reach: the pod's `/work` and nothing else

The controller reads as root over checkouts the env's user owns, so the read keeps to the line the
env file routes hold (D288). Every path it resolves — the work root's entries, each repo's folder, a
`.git` entry and the git directory a `.git` file names — is resolved in pod-path space through
`PodView`, and one that leaves `/work` contributes nothing. `_locate` finds a folder's repository
the way git's own discovery does, but on the share and never above `/work`: it walks up from the
folder looking for `.git`.

- A `.git` **directory** is the git directory.
- A `.git` **regular file** is read as git reads one: opened non-blocking, so a FIFO cannot hold
  the read, and refused past git's own bound of four times `PATH_MAX`. Its `gitdir:` resolves in
  pod-path space, relative to the folder holding it.
- A missing, dangling or looping `.git`, or one that is neither, sends the search up a level.
- A `.git` or `gitdir:` that leaves `/work`, or a malformed `.git` file, contributes nothing — so
  a `git worktree` whose git directory lies outside `/work` lists nothing here.

Three cases part from git's own discovery, none of them in the shared fixture: an invalid `.git`
directory ends the search where git would walk past it, a bare repository is not recognised, and a
shared clone with no `.git` under a `/work` that is itself a repository lists nothing. The files
git opens **inside** the git directory it is handed are git's to resolve: the reach rule stops at
the git directory's own path.

## How git runs

Each repo costs two runs, `rev-parse HEAD` (a repo with no commit offers nothing) and `ls-files`,
as `git -C <folder> -c core.fsmonitor=false …` with `GIT_DIR` and `GIT_WORK_TREE` set to the share
paths `_locate` found and stdin on `/dev/null`:

- **git does no discovery of its own**, so it climbs nowhere on the share. That is also why its
  refusal of a repository another user owns never arises: git checks ownership only on a
  repository it discovered, so no `safe.directory` allowance is needed.
- **A repo's own config runs no program.** `core.fsmonitor` — the one setting found to make
  `ls-files` run one — is overridden in command scope, which wins over the repo's config and its
  includes. Nothing is written into the checkout.
- **Each run is bounded** by `GIT_TIMEOUT_SECONDS` (5 s) and killed past it, because env content
  can block git — a FIFO in a git directory does. A run that fails or overruns costs its repo its
  candidates and nothing else.

`controller/tests/test_launch_cwds.py` runs the shared fixture through `launch_cwds`, and drives
each of the bounds above over real repositories made with `git_checkout`
([test-harness.md](../test-harness.md)).
