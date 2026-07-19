# Repo discovery

`GET /repos` enumerates every repo in the whitelisted namespaces **live** — there is no cache (D047).
The earlier cached-list design (D028) is gone: live enumeration with pagination, sort, and fuzzy match
is simpler and never stale. The GitHub HTTP is isolated behind `GithubRepoFetcher` so the
sort/paginate/rank logic in `RepoService` (`repos.py`) is pure and testable with a fake.

## Enumeration

Each whitelist entry carries a `kind` (`user` | `org`) that selects the GitHub endpoint. Orgs use
`/orgs/<o>/repos`; a user that **is** the controller token's own account uses the authenticated
`/user/repos?affiliation=owner` so the account's **private** repos are included (D060) — `/users/<u>/repos`
is public-only and would miss them; another user falls back to the public per-user endpoint. Each
namespace is paginated fully (capped). A namespace the token can't read is skipped with a warning, not
fatal; only a total wipeout of every whitelisted namespace raises `GithubUnavailable` → `502`.

## Search and recents

`?q=` ranks the same live list with a token-based, prefix-anchored, typo-tolerant matcher
(rapidfuzz Damerau-Levenshtein over each repo's namespace + name): AND across query tokens, OR across
the two data tokens, per-token edit budget scaling with token length, accent/case-normalised, sorted
best-match-first. `GET /repos/recent` reads the recents MRU on ZFS
([storage-and-metadata.md](../state/storage-and-metadata.md)).

The bot pairs this with a **confirm-every-create** gate (D076): whichever list the repo came from —
the ranked matches or recents — the bot names the exact `owner/Name` and creates only on an explicit
confirm. D076 originally exempted recents (a tap there created on one tap); slice 085 overruled that
half. That UX lives in [bot confirmations](../../../bot/docs/ux/confirmations.md); the controller side
is just the matcher.
