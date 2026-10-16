import { test } from 'node:test';
import * as assert from 'node:assert';
import type { CapacityView } from '../contracts/contracts';
import type { ControllerOutcome } from '../lib/controller';
import { capacityRows, toGi } from '../lib/capacity';
import type { CapacityRow } from '../lib/capacity';

function view(overrides?: Partial<CapacityView>): CapacityView {
  return {
    node: 'srvk8s4',
    allocatableMemory: '60Gi',
    usedMemory: '21Gi',
    committedMemory: '9Gi',
    runningEnvironments: 1,
    maxEnvironments: 5,
    overflowEnvironments: 0,
    overflowSlots: 0,
    exemptEnvironments: 0,
    ...overrides,
  };
}

function ok(body: CapacityView): ControllerOutcome<CapacityView> {
  return { outcome: 'ok', body };
}

// The env-id itself, which is what an env the window does not hold falls back to.
const asItself = (envId: string): string => envId;

function rowsOf(body: CapacityView, labelFor = asItself): CapacityRow[] {
  return capacityRows(ok(body), labelFor);
}

function row(rows: CapacityRow[], id: string): CapacityRow {
  const found = rows.find((entry) => entry.id === id);
  assert.ok(found !== undefined, id + ' is not a row');
  return found;
}

// Every memory figure on the contract is a free-form k8s quantity in whatever unit the source
// used, so each is normalised to one uniform Gi rather than shown as it came.
test('a memory quantity normalises to a uniform Gi', () => {
  assert.strictEqual(toGi('60Gi'), '60.0Gi');
  assert.strictEqual(toGi('1024Mi'), '1.0Gi');
  assert.strictEqual(toGi('1200Mi'), '1.2Gi');
  assert.strictEqual(toGi('524288Ki'), '0.5Gi');
  assert.strictEqual(toGi('2G'), '1.9Gi');
  assert.strictEqual(toGi('1073741824'), '1.0Gi');
  assert.strictEqual(toGi('0'), '0.0Gi');
});

// A quantity this scan cannot read is shown as itself: the panel still draws, and the operator
// sees what the controller actually said.
test('an unreadable memory quantity renders verbatim', () => {
  assert.strictEqual(toGi('plenty'), 'plenty');
  assert.strictEqual(toGi(''), '');
  assert.strictEqual(toGi('Gi'), 'Gi');
});

// The four facts, in the order the panel states them.
test('the view is four rows before the breakdown is opened', () => {
  const rows = rowsOf(view());

  assert.deepStrictEqual(
    rows.map((entry) => entry.id),
    ['memory', 'committed', 'environments', 'node']
  );
  assert.strictEqual(row(rows, 'memory').description, '21.0Gi / 60.0Gi · 35.0%');
  assert.strictEqual(row(rows, 'committed').description, '9.0Gi');
  assert.strictEqual(row(rows, 'environments').description, '1 / 5');
  assert.strictEqual(row(rows, 'node').description, 'srvk8s4');
});

// A metrics read that failed reports no usage rather than a measured zero, and the row says so
// without inventing a ratio.
test('an unavailable usage figure says so and computes no ratio', () => {
  const rows = rowsOf(view({ usedMemory: null }));

  assert.strictEqual(row(rows, 'memory').description, 'unavailable · 60.0Gi allocatable');
  assert.strictEqual(row(rows, 'memory').icon.icon, 'pulse');
});

// The percentage is computed from the two quantities, so it goes when either cannot be read
// rather than showing a guess.
test('an unreadable quantity drops the percentage and keeps the figures', () => {
  const rows = rowsOf(view({ allocatableMemory: 'plenty' }));

  assert.strictEqual(row(rows, 'memory').description, '21.0Gi / plenty');
});

// The one row that states a limit. The numerator is the wire's own slot count and never the
// length of the breakdown below it.
test('the count is the slot count, not the number of rows below it', () => {
  const rows = rowsOf(
    view({
      runningEnvironments: 3,
      environments: [
        { envId: 'env-a', status: 'running', committedMemory: '9Gi', usedMemory: '1200Mi' },
        { envId: 'env-b', status: 'starting', committedMemory: '8Gi', usedMemory: null },
      ],
    })
  );

  assert.strictEqual(row(rows, 'environments').description, '3 / 5');
  assert.strictEqual((row(rows, 'environments').children || []).length, 2);
});

// The breakdown lists running environments and those starting or stopping — a first start
// (`provisioning`) is a start. Stopped, errored and deleting environments are left out.
test('the breakdown lists running environments and those starting or stopping', () => {
  const statuses = [
    'running',
    'starting',
    'stopping',
    'provisioning',
    'stopped',
    'error',
    'deleting',
  ] as const;
  const rows = rowsOf(
    view({
      environments: statuses.map((status) => ({
        envId: 'env-' + status,
        status,
        committedMemory: '8Gi',
      })),
    })
  );

  assert.deepStrictEqual(
    (row(rows, 'environments').children || []).map((entry) => entry.id),
    [
      'environment:env-provisioning',
      'environment:env-running',
      'environment:env-starting',
      'environment:env-stopping',
    ]
  );
});

// A node at its cap refuses the next create or start (D023/D066), so the row that states the
// count is where that is visible.
test('a node at its cap carries a warning', () => {
  const under = row(rowsOf(view({ runningEnvironments: 4 })), 'environments');
  const at = row(rowsOf(view({ runningEnvironments: 5 })), 'environments');

  assert.strictEqual(under.icon.icon, 'vm');
  assert.strictEqual(at.icon.icon, 'warning');
  assert.strictEqual(at.description, '5 / 5');
  assert.ok((at.tooltip || '').includes('refuses'), at.tooltip);
});

// Slice 240 (ruling D2): while environments run on timer overflow slots the count says how many,
// in the bot's words; with none in use it reads as before.
test('the count names the environments on a timer overflow slot', () => {
  const describe = (running: number, overflow: number): string | undefined => {
    const body = view({
      runningEnvironments: running,
      overflowEnvironments: overflow,
      overflowSlots: 2,
    });
    return row(rowsOf(body), 'environments').description;
  };

  assert.strictEqual(describe(5, 0), '5 / 5');
  assert.strictEqual(describe(6, 1), '6 / 5 (1 on a timer overflow slot)');
  assert.strictEqual(describe(7, 2), '7 / 5 (2 on timer overflow slots)');
});

// Slice 246 (ruling D2): the capacity-exempt environments on the node stand outside the count and
// follow it inside the same parentheses, after any overflow clause; with none the count reads as
// before.
test('the count names the capacity-exempt environments beside it', () => {
  const describe = (running: number, overflow: number, exempt: number): string | undefined => {
    const body = view({
      runningEnvironments: running,
      overflowEnvironments: overflow,
      overflowSlots: 2,
      exemptEnvironments: exempt,
    });
    return row(rowsOf(body), 'environments').description;
  };

  assert.strictEqual(describe(5, 0, 2), '5 / 5 (+2 exempt)');
  assert.strictEqual(describe(6, 1, 2), '6 / 5 (1 on a timer overflow slot, +2 exempt)');
  assert.strictEqual(describe(7, 2, 1), '7 / 5 (2 on timer overflow slots, +1 exempt)');
  assert.strictEqual(describe(4, 0, 0), '4 / 5');
});

// An exempt environment's start is admitted at a full node, so the at-cap hover says so.
test("the at-cap hover excepts a capacity-exempt environment's start", () => {
  const at = row(rowsOf(view({ runningEnvironments: 5, exemptEnvironments: 2 })), 'environments');

  assert.strictEqual(at.icon.icon, 'warning');
  assert.ok((at.tooltip || '').includes('capacity-exempt'), at.tooltip);
});

// D140: a node carrying no entry in the controller's configuration is not an uncapped node — the
// admission gate refuses everything on it. The count still renders, and no cap is invented.
test('a node with no configured cap is a warning, not an unlimited one', () => {
  const rows = rowsOf(view({ maxEnvironments: null }));
  const environments = row(rows, 'environments');

  assert.strictEqual(environments.description, '1 · no configured cap');
  assert.strictEqual(environments.icon.icon, 'warning');
  assert.ok(!(environments.description || '').includes('/'), environments.description);
});

// The exempt environments still running on a node that lost its entry stand outside its count
// there too, so the uncapped line names them as the bot's does.
test('the uncapped count names the capacity-exempt environments beside it', () => {
  const body = view({ maxEnvironments: null, runningEnvironments: 3, exemptEnvironments: 2 });

  assert.strictEqual(
    row(rowsOf(body), 'environments').description,
    '3 · no configured cap (+2 exempt)'
  );
});

// The breakdown folds into the count row: the panel is four rows tall until it is opened.
test('the per-environment breakdown hangs off the count row', () => {
  const rows = rowsOf(
    view({
      environments: [
        { envId: 'env-b', status: 'running', committedMemory: '9Gi', usedMemory: '1200Mi' },
        { envId: 'env-a', status: 'starting', committedMemory: '8Gi', usedMemory: null },
      ],
    }),
    (envId) => (envId === 'env-b' ? 'alpha' : 'bravo')
  );
  const children = row(rows, 'environments').children || [];

  // Ordered by the label the fleet tree draws, not by the order the wire listed them.
  assert.deepStrictEqual(
    children.map((entry) => entry.label),
    ['alpha', 'bravo']
  );
  assert.deepStrictEqual(
    children.map((entry) => entry.id),
    ['environment:env-b', 'environment:env-a']
  );
  // A pod's measured usage against its limits; an env with no pod has a prospective figure only.
  assert.strictEqual(children[0].description, '1.2Gi / 9.0Gi');
  assert.strictEqual(children[1].description, '8.0Gi committed');
  // The same status icons the fleet tree draws, so the two views never disagree about one env.
  assert.strictEqual(children[0].icon.icon, 'vm-running');
  assert.strictEqual(children[1].icon.icon, 'play-circle');
  // Every one of the four rows carries an icon; only this one carries children.
  assert.deepStrictEqual(
    rows.map((entry) => (entry.children || []).length),
    [0, 0, 2, 0]
  );
});

// A CapacityEnvironment carries no name, so an env the window does not hold is labelled by its
// id rather than by nothing.
test('an environment the window does not hold is labelled by its id', () => {
  const rows = rowsOf(
    view({ environments: [{ envId: 'env-z', status: 'running', committedMemory: '9Gi' }] })
  );

  assert.strictEqual((row(rows, 'environments').children || [])[0].label, 'env-z');
});

// A capacity read that did not land is a row naming the cause — nothing about capacity is worth
// interrupting the operator for (R31).
test('a refused capacity read is a row carrying the cause', () => {
  const rows = capacityRows({ outcome: 'unauthenticated' }, asItself);

  assert.strictEqual(rows.length, 1);
  assert.strictEqual(rows[0].label, 'Capacity unavailable');
  assert.strictEqual(rows[0].description, 'the controller refused this credential');
  assert.strictEqual(rows[0].icon.icon, 'warning');
});
