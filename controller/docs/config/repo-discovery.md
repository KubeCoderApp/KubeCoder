# Repo discovery

How the controller answers "which repo do you want an environment for" — `GET /repos`,
`GET /repos?q=`, and `GET /repos/recent` (`repos.py`). The whitelist these read is a config-file key
([config-model.md](config-model.md)); what happens once a repo is chosen is
[provisioning.md](../lifecycle/provisioning.md).

## Enumeration is live (D047)

The controller keeps **no repo list of its own**. Every call enumerates GitHub, so a repo created a
minute ago is listable and one deleted a minute ago is gone, with no cache to warm, invalidate, or
explain to an operator staring at a stale list.

Each `whitelist` entry carries a `kind` that picks the endpoint: an org reads `/orgs/<o>/repos`; a
user namespace that **is** the controller token's own account (matched case-insensitively against
`GET /user`) reads the authenticated `/user/repos?affiliation=owner`, which is what makes private
repos enumerable at all (D060, [provisioning.md](../lifecycle/provisioning.md)); any other user
falls back to the public `/users/<u>/repos`. Paths are relative to the configured
`github.apiBaseUrl` client ([wiring.md](../architecture/wiring.md)).

Each namespace is paginated to exhaustion — `GITHUB_PER_PAGE = 100`, requested `sort=pushed`,
stopping on an empty or short page and capped at `GITHUB_MAX_PAGES = 20` (~2,000 repos) so a
misconfigured namespace cannot spin forever.

**A namespace the token cannot read is skipped with a warning, not fatal.** One unreadable private
org must not sink a listing the operator can otherwise use. Only a *total* wipeout — every
whitelisted namespace failing — raises `GithubUnavailable`, which the route surfaces as
`502 github-unreachable`.

The HTTP lives behind `GithubRepoFetcher` (the `RepoFetcher` protocol), which is what keeps
`RepoService`'s sort, page and rank logic pure and testable against a fake.

## Sorting and paging

`RepoSort.name` orders by case-folded `owner/Name`; `RepoSort.last_activity` orders
most-recently-pushed first and sinks repos with no `pushed_at` to the bottom, so a missing timestamp
never masquerades as ancient or as fresh. Paging is a slice of the sorted list —
`(page - 1) * perPage` — with the route bounding `perPage` to 1–200 (default 50) and `page` to ≥ 1.

## The matcher is forgiving on purpose (D076)

`?q=` ranks the same live list. The operator is typing a fragment on a phone, so the matcher is
built to still land the right repo: it compares over each repo's **namespace and name only**,
normalised NFD with combining marks stripped and lowercased (so `café` matches `cafe`), and scores
with a prefix-anchored Damerau-Levenshtein distance — a query token is compared against the
equal-length *prefix* of the data token, so `resis` hits `resistor` at distance 0 without paying for
the unmatched tail, while a transposition still costs one edit.

The combination rules are AND across query tokens (every token must match something) and OR across
the two data tokens (a token may match the namespace or the name). The per-token edit budget scales
with length — `min(len // 4, 3)`, so a 3-character token must be exact and a 12-character one may be
off by three. A repo's scalar `distance` is the sum of each query token's best match, and results
sort by `(distance, repo)`, best first.

## Recents

`GET /repos/recent` returns the repo MRU — the repos the operator has most recently created an
environment from, newest first. The file, its lock and its cap live with the metadata store
([storage-and-metadata.md](../state/storage-and-metadata.md)); discovery only reads it and splits
each `owner/Name` string back into a `RepoItem`, so a recents item carries no description and no
activity timestamp — it is a shortcut, not a search result.

**Whichever list a repo came from, creating an environment from it is confirmed first** (D076): the
bot names the exact `owner/Name` it resolved and creates only on an explicit confirm, from the
ranked matches and from recents alike. A forgiving matcher is only safe when its guess is shown
before it is acted on, and a tap on a short list is just as easy to make by accident. That UX is
[bot confirmations](../../../bot/docs/ux/confirmations.md); the controller side is the matcher and
the list.
