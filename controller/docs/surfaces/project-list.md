# The project list — read off the share

`GET /environments/{envId}/projects` is the controller's own answer, not a proxy:
`ProjectService.list` (`projects.py`) reads each listed repo's `.kubecoder/project.yaml` off the ZFS
share and builds the rows itself, in every env status and with no call to the worker. The file is
parsed with the contracts package's `ProjectManifest`, which holds only what a row reads — each
component's key, `description` and `cwd` — and makes the controller the second reader of the file
beside `kc`
([project-manifest.md](../../../packages/kubecoder-contracts/docs/project-manifest.md), D148). The
wire shape, the row rules and the status mapping are the contract's
([controller-api.md](../../../docs/api/controller-api.md#get-environmentsenvidprojects--list-the-envs-projects)).
The run half, `POST …/projects/{verb}`, is still a proxy to the worker
([worker-client.md](worker-client.md#the-project-command-proxy-d152)).

## Which repos it walks

A `running` env with a pod in the watch cache lists the repos **its pod was composed with**, so the
list always names the set `POST …/projects/{verb}` runs in. The live `config.yaml` is never the
source here: it can already name repos the pod does not have, or drop ones it does, until the
restart that applies it. The composed set comes off two objects of the running env:

- the env ConfigMap's `env.json` `repoDirs`, in composed order
  ([env-configmap.md](../kubernetes/env-configmap.md)). Only that key is read, so a ConfigMap an
  older controller wrote still reads. A running env with no ConfigMap is a `500 internal`.
- `LivePod.shared_repo_mounts`, the `(mount path, repo slug)` pairs read off every container's
  `sharedrepo-<repo-slug>` volume mounts (`live.py`). A repo dir the pod overmounts with a shared
  clone is read from `<slug>/repos/<repo-slug>` ([shared-repos.md](../state/shared-repos.md)), every
  other one from the env's own `work/<dir>`.

Every other env, and a running one whose pod the cache does not hold, lists `Environment.repos`:
`config.yaml` as it stands now, or the primary alone for a `recovery` env or one with no readable
file ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md)). A shared entry is read from
the clone `gitclient.repo_slug` names for its url. A url `repo_slug` refuses names no clone, so that
repo contributes no rows rather than failing the list.

## The reader follows `kc`'s

`_ProjectYamlLoader` reads the file the way the worker's `yaml.v3` reader does: a scalar is its
literal text unless it is a null, an explicitly tagged one (`!!int 2024`) included, a key given twice
is an error, and only the first YAML document is read. `ProjectManifest` follows the Go reader's
leniencies too — a null `projects:` or component is empty. An empty file is a manifest with no
components. Every key a row does not read is ignored: the verbs, `jenkins`, `autopatch` and an
unknown key are `kc`'s to refuse, when a verb runs. A file that fails to load, or whose `projects:`,
`description` or `cwd` does not validate, fails the whole list, with the repo-relative path and the
reason in the problem's `detail`.

The whole read touches disk and k8s, so it runs off the event loop.
