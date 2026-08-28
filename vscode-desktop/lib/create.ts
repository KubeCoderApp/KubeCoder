// The create verb's model (R30): what the repo picker offers, and the search behind it.
//
// The controller does the matching, both halves of it — `GET /repos/recent` is its own MRU and
// `GET /repos?q=` its fuzzy match over each repo's namespace + name (D076). So every pick is
// flagged `alwaysShow`: the QuickPick runs its own filter over `label` otherwise, which is a
// SECOND and different match, and it would drop rows the controller ranked in.
//
// A pick's label is the `owner/Name` the controller matched on and nothing else. The repo's
// GitHub `description` is text no query ever reaches (D076 matches namespace + name only) and the
// MRU carries none at all, so a picker showing one would decorate half its rows with a fact that
// explains no match.
//
// `GET /repos` enumerates GitHub live per request and is never cached (D047), so a keystroke is
// not free: `query` waits out a gap before it asks, and every read supersedes the one before it —
// an answer to a query the operator has already typed past is dropped rather than rendered.
//
// `vscode`-free like the rest of lib/: a pick is data the entry point hands the host.

import type { ListResponse_RepoItem_, RepoItem } from '../contracts/contracts';
import type { ControllerOutcome } from './controller';
import { failureCause } from './controller';

// The gap a keystroke waits out before the search is issued. Re-typed inside it, the read never
// happens: one read per pause rather than one per character.
export const SEARCH_DEBOUNCE_MS = 250;

// One row of the picker. `alwaysShow` is the whole reason this shape exists rather than a bare
// string: it is what turns the QuickPick's own filter off for the row.
export interface RepoPick {
  label: string;
  alwaysShow: true;
  // The `owner/Name` accepting this row creates an environment for. Absent on the notice row an
  // empty answer or a refusal renders, which is what makes accepting one create nothing.
  repo?: string;
}

// The two reads the picker makes. Both are handed in, so the search runs under `node --test` with
// no host and no socket.
export interface RepoCatalog {
  recents(): Promise<ControllerOutcome<ListResponse_RepoItem_>>;
  search(query: string): Promise<ControllerOutcome<ListResponse_RepoItem_>>;
}

// The picker as it stands: the rows, and whether a read is in flight behind them.
export interface RepoListing {
  busy: boolean;
  picks: RepoPick[];
}

export interface RepoSearchOptions {
  debounceMs?: number;
  // The gap itself. The default is a cancellable timer; a test injects one it steps by hand, so
  // the debounce's shape is asserted rather than raced.
  sleep?: (delayMs: number) => Promise<void>;
}

function notice(label: string): RepoPick {
  return { label, alwaysShow: true };
}

// One controller answer, as rows. A refusal and an empty list are both rows rather than popups:
// the operator is looking at the picker, so the answer belongs in it (R31 leaves out notification
// delivery, not the reply to an action the operator took).
//
// The `items` envelope is optional on the wire, so it is read as such — the generated declaration
// is not a parse check.
export function repoPicks(
  outcome: ControllerOutcome<ListResponse_RepoItem_>,
  query: string
): RepoPick[] {
  if (outcome.outcome !== 'ok') {
    return [notice('Repositories could not be read — ' + failureCause(outcome))];
  }
  const items = outcome.body.items || [];
  if (items.length === 0) {
    return [
      notice(
        query === ''
          ? 'No repository has been used yet — type to search.'
          : 'No repository matches “' + query + '”.'
      ),
    ];
  }
  return items.map((item: RepoItem) => ({
    label: item.repo,
    alwaysShow: true as const,
    repo: item.repo,
  }));
}

// The picker's list, kept current as the operator types. Every read carries the generation it was
// issued under; a newer one supersedes it, so an answer that arrives out of order is discarded
// rather than rendered over the query it does not belong to.
export class RepoSearch {
  private generation = 0;
  private picks: RepoPick[] = [];
  private timer: NodeJS.Timeout | null = null;
  private wake: (() => void) | null = null;
  private readonly debounceMs: number;

  constructor(
    private readonly catalog: RepoCatalog,
    private readonly render: (listing: RepoListing) => void,
    private readonly options: RepoSearchOptions = {}
  ) {
    this.debounceMs =
      typeof options.debounceMs === 'number' ? options.debounceMs : SEARCH_DEBOUNCE_MS;
  }

  // The list the picker opens on. Read at once: the operator has typed nothing to wait out.
  start(): void {
    void this.run('', 0);
  }

  // A keystroke. A blank box — cleared, or whitespace — is the picker's opening question again,
  // and asks for the MRU rather than searching for nothing (a blank `q` matches nothing at all).
  query(text: string): void {
    void this.run(text, this.debounceMs);
  }

  // Ends the search with the picker. A pending gap is woken and the read behind it never issued;
  // an answer already in flight lands on a generation that has moved and is dropped.
  dispose(): void {
    this.generation += 1;
    this.cancel();
  }

  private async run(text: string, delayMs: number): Promise<void> {
    this.generation += 1;
    const generation = this.generation;
    this.cancel();

    // The rows already on screen, under a spinner: a search in flight leaves the last answer
    // standing rather than blanking the picker. The array is the same one, which is what lets the
    // entry point leave the host's list untouched across a busy render.
    this.render({ busy: true, picks: this.picks });

    if (delayMs > 0) {
      await this.pause(delayMs);
      if (generation !== this.generation) {
        return;
      }
    }

    const query = text.trim();
    const outcome = query === '' ? await this.catalog.recents() : await this.catalog.search(query);
    if (generation !== this.generation) {
      return;
    }
    this.picks = repoPicks(outcome, query);
    this.render({ busy: false, picks: this.picks });
  }

  private pause(delayMs: number): Promise<void> {
    const sleep = this.options.sleep;
    return sleep ? sleep(delayMs) : this.wait(delayMs);
  }

  // Cancellable, like the stream's backoff and the session revalidation's: a superseding
  // keystroke and dispose() both resolve it, so no timer outlives the picker.
  private wait(delayMs: number): Promise<void> {
    return new Promise((resolve) => {
      this.wake = resolve;
      this.timer = setTimeout(() => {
        this.timer = null;
        this.wake = null;
        resolve();
      }, delayMs);
    });
  }

  private cancel(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    const wake = this.wake;
    if (wake !== null) {
      this.wake = null;
      wake();
    }
  }
}
