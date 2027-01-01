import { test } from 'node:test';
import * as assert from 'node:assert';
import type { ListResponse_RepoItem_, Problem } from '../contracts/contracts';
import type { ControllerOutcome } from '../lib/controller';
import { RepoSearch, SEARCH_DEBOUNCE_MS, repoPicks } from '../lib/create';
import type { RepoCatalog, RepoListing, RepoPick } from '../lib/create';

// Yields until everything already pending has run: an awaited `setImmediate` fires after the
// microtask queue is drained, and the catalog below answers in microtasks throughout.
function settle(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve));
}

type RepoOutcome = ControllerOutcome<ListResponse_RepoItem_>;

// A controller answer carrying the repos named, in the order given: the picker shows what it was
// handed, so the order is part of the fixture.
function found(...repos: string[]): RepoOutcome {
  return {
    outcome: 'ok',
    body: {
      items: repos.map((repo) => ({
        repo,
        namespace: repo.split('/')[0],
        name: repo.split('/')[1],
      })),
    },
  };
}

const REFUSED_PROBLEM: Problem = {
  type: 'github-unreachable',
  title: 'GitHub is unreachable',
  status: 502,
  detail: 'every whitelisted namespace failed to enumerate',
};

const REFUSED: RepoOutcome = {
  outcome: 'problem',
  status: 502,
  type: 'github-unreachable',
  problem: REFUSED_PROBLEM,
};

// The catalog as a test scripts it: every read is recorded and left PENDING, so a test decides
// when — and in which order — each one answers. That is what makes the out-of-order case below an
// assertion rather than a race.
interface ScriptedCatalog {
  catalog: RepoCatalog;
  calls: string[];
  answer(outcome: RepoOutcome, index?: number): void;
}

function scriptedCatalog(): ScriptedCatalog {
  const calls: string[] = [];
  const pending: Array<(outcome: RepoOutcome) => void> = [];
  return {
    calls,
    catalog: {
      recents(): Promise<RepoOutcome> {
        calls.push('recents');
        return new Promise((resolve) => pending.push(resolve));
      },
      search(query: string): Promise<RepoOutcome> {
        calls.push('search:' + query);
        return new Promise((resolve) => pending.push(resolve));
      },
    },
    // Answers the read at `index` — the nth this catalog took, counted from the start — so a
    // test can answer an older read after a newer one.
    answer(outcome: RepoOutcome, index?: number): void {
      pending[index === undefined ? pending.length - 1 : index](outcome);
    },
  };
}

// The gap, held open. Every wait is recorded and none resolves until the test opens it, so what
// the search does BEFORE the gap elapses is observable.
interface GatedSleep {
  delays: number[];
  sleep(delayMs: number): Promise<void>;
  open(): void;
}

function gatedSleep(): GatedSleep {
  const delays: number[] = [];
  const opens: Array<() => void> = [];
  return {
    delays,
    sleep(delayMs: number): Promise<void> {
      delays.push(delayMs);
      return new Promise<void>((resolve) => opens.push(resolve));
    },
    open(): void {
      const next = opens.shift();
      if (next !== undefined) {
        next();
      }
    },
  };
}

function labels(listing: RepoListing): string[] {
  return listing.picks.map((pick) => pick.label);
}

// Every row the picker shows is `alwaysShow`: the controller ranked the answer over namespace +
// name (D076) and the QuickPick's own filter would run a second, different match over it.
test('a repo row carries the reference it creates, and is never filtered again', () => {
  const picks = repoPicks(found('KubeCoderApp/KubeCoder', 'pvginkel/DesignAssistant'), '');

  assert.deepStrictEqual(picks, [
    { label: 'KubeCoderApp/KubeCoder', alwaysShow: true, repo: 'KubeCoderApp/KubeCoder' },
    { label: 'pvginkel/DesignAssistant', alwaysShow: true, repo: 'pvginkel/DesignAssistant' },
  ]);
});

// A notice is a row rather than a popup, and it carries no `repo` — which is what makes accepting
// one create nothing (extension.ts). The two empty answers say different things: an empty MRU is
// a machine that has created nothing yet, an empty search is a query that matched nothing.
test('an empty answer is a row that says which empty it is, and creates nothing', () => {
  const noRecents = repoPicks({ outcome: 'ok', body: { items: [] } }, '');
  assert.strictEqual(noRecents.length, 1);
  assert.strictEqual(noRecents[0].repo, undefined);
  assert.match(noRecents[0].label, /No repository has been used yet/);

  const noMatch = repoPicks({ outcome: 'ok', body: { items: [] } }, 'design');
  assert.strictEqual(noMatch[0].repo, undefined);
  assert.match(noMatch[0].label, /No repository matches .*design/);
});

// The envelope's `items` is optional on the wire, so it is read as such: an answer with no key at
// all is the empty list, not a crash.
test('an envelope with no items is the empty answer', () => {
  assert.deepStrictEqual(repoPicks({ outcome: 'ok', body: {} }, ''), repoPicks({ outcome: 'ok', body: { items: [] } }, ''));
});

// A refusal is the controller's own document, reported where the operator is looking.
test('a refusal is a row carrying the controller‘s own cause', () => {
  const picks = repoPicks(REFUSED, 'design');

  assert.strictEqual(picks.length, 1);
  assert.strictEqual(picks[0].repo, undefined);
  assert.match(picks[0].label, /GitHub is unreachable — every whitelisted namespace failed/);
});

// The picker opens on the controller's MRU, read at once: the operator has typed nothing to wait
// out. The spinner is up from the first render, before any answer.
test('the picker opens on the recents, read without a gap', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const renders: RepoListing[] = [];
  const search = new RepoSearch(scripted.catalog, (listing) => renders.push(listing), {
    sleep: gate.sleep,
  });

  search.start();
  assert.deepStrictEqual(scripted.calls, ['recents']);
  assert.deepStrictEqual(gate.delays, []);
  assert.deepStrictEqual(renders.map((listing) => listing.busy), [true]);

  scripted.answer(found('KubeCoderApp/KubeCoder'));
  await settle();

  assert.deepStrictEqual(renders.map((listing) => listing.busy), [true, false]);
  assert.deepStrictEqual(labels(renders[1]), ['KubeCoderApp/KubeCoder']);

  search.dispose();
});

// `GET /repos` enumerates GitHub live per request and is never cached (D047), so the gap is what
// keeps a typed word to one read instead of one per character. Nothing is asked for until it
// elapses, and the keystrokes inside it are superseded rather than queued.
test('a typed query waits out the gap, and the last keystroke in it is the one asked', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const renders: RepoListing[] = [];
  const search = new RepoSearch(scripted.catalog, (listing) => renders.push(listing), {
    sleep: gate.sleep,
  });

  search.query('de');
  search.query('des');
  search.query('design');
  assert.deepStrictEqual(scripted.calls, [], 'a keystroke asked before the gap elapsed');
  assert.deepStrictEqual(gate.delays, [SEARCH_DEBOUNCE_MS, SEARCH_DEBOUNCE_MS, SEARCH_DEBOUNCE_MS]);

  // Every gap opens — the two superseded ones included, which is what a real timer would do.
  gate.open();
  gate.open();
  gate.open();
  await settle();

  assert.deepStrictEqual(scripted.calls, ['search:design']);

  search.dispose();
});

// The gap is configurable, and it is the only wait a keystroke takes.
test('the gap is the configured one', () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const search = new RepoSearch(scripted.catalog, () => undefined, {
    sleep: gate.sleep,
    debounceMs: 40,
  });

  search.query('design');
  assert.deepStrictEqual(gate.delays, [40]);

  search.dispose();
});

// A blank box is the picker's opening question again. A blank `q` matches nothing at all
// (controller-api.md, `GET /repos?q=`), so asking it would empty the picker rather than restore
// the recents the operator started from.
test('a cleared box asks for the recents, not for a blank search', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const search = new RepoSearch(scripted.catalog, () => undefined, { sleep: gate.sleep });

  search.query('   ');
  gate.open();
  await settle();

  assert.deepStrictEqual(scripted.calls, ['recents']);

  search.dispose();
});

// The reads are HTTP calls and can answer out of order. The one the operator is waiting for is
// the newest, and an older answer landing after it must not paint the list back.
test('an answer to a superseded query is dropped', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const renders: RepoListing[] = [];
  const search = new RepoSearch(scripted.catalog, (listing) => renders.push(listing), {
    sleep: gate.sleep,
  });

  search.query('de');
  gate.open();
  await settle();
  search.query('design');
  gate.open();
  await settle();
  assert.deepStrictEqual(scripted.calls, ['search:de', 'search:design']);

  // The newer read answers first, then the older one.
  scripted.answer(found('pvginkel/DesignAssistant'), 1);
  await settle();
  scripted.answer(found('pvginkel/Deployments'), 0);
  await settle();

  const settled = renders.filter((listing) => !listing.busy);
  assert.deepStrictEqual(
    settled.map(labels),
    [['pvginkel/DesignAssistant']],
    'the superseded answer was rendered'
  );

  search.dispose();
});

// A search in flight leaves the last answer on screen under the spinner rather than blanking the
// picker — and hands back the SAME array, which is what lets the entry point leave the host's
// list untouched across a busy render.
test('a read in flight keeps the rows already shown, as the same list', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const renders: RepoListing[] = [];
  const search = new RepoSearch(scripted.catalog, (listing) => renders.push(listing), {
    sleep: gate.sleep,
  });

  search.start();
  scripted.answer(found('KubeCoderApp/KubeCoder'));
  await settle();
  const shown = renders[1].picks;

  search.query('design');
  const busy = renders[renders.length - 1];

  assert.strictEqual(busy.busy, true);
  assert.strictEqual(busy.picks, shown, 'the busy render replaced the list');

  search.dispose();
});

// The search ends with the picker: a gap that has not elapsed never issues its read, and a read
// already in flight lands on a generation that has moved and renders nothing.
test('disposal drops both the pending gap and the read in flight', async () => {
  const scripted = scriptedCatalog();
  const gate = gatedSleep();
  const renders: RepoListing[] = [];
  const search = new RepoSearch(scripted.catalog, (listing) => renders.push(listing), {
    sleep: gate.sleep,
  });

  search.start();
  search.query('design');
  search.dispose();

  gate.open();
  await settle();
  assert.deepStrictEqual(scripted.calls, ['recents'], 'a disposed search still asked');

  scripted.answer(found('KubeCoderApp/KubeCoder'), 0);
  await settle();
  assert.deepStrictEqual(
    renders.filter((listing) => !listing.busy),
    [],
    'a disposed search rendered an answer'
  );
});

// The default gap is a real timer, and it is cancellable: a disposed search leaves nothing behind
// that could fire after the picker is gone. `node --test` is the witness — a live timer would
// hold the process past the suite.
test('the default gap is a timer disposal cancels', async () => {
  const scripted = scriptedCatalog();
  const search = new RepoSearch(scripted.catalog, () => undefined);

  search.query('design');
  search.dispose();
  await settle();

  assert.deepStrictEqual(scripted.calls, []);
});

// A pick's label is the reference the controller matched on and nothing else: what a row shows is
// what a query can reach.
test('a row shows the owner/Name and nothing beside it', () => {
  const picks: RepoPick[] = repoPicks(found('KubeCoderApp/KubeCoder'), '');

  assert.deepStrictEqual(Object.keys(picks[0]).sort(), ['alwaysShow', 'label', 'repo']);
});
