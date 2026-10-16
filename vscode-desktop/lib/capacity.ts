// The capacity view's model: `GET /capacity` as a short list of rows for the panel pinned to the
// bottom of the container (R9).
//
// It is deliberately not the bot's screen. The bot renders capacity as a message — a header, a
// usage line, the admission pair, then a bullet per env — and the operator asked to be rid of
// that shape here. What a panel gives instead is a label/value row per fact and one node the
// per-env breakdown folds into, so the view is four rows tall until the operator opens it.
//
// Two figures carry a warning of their own, and neither is invented here: an admission count at
// the node's cap is a node that refuses the next create or start (D023/D066), and a node with NO
// configured cap is the misconfiguration the gate refuses everything in (D140) — never "no
// limit". Everything else states what the wire said.
//
// `vscode`-free like the rest of lib/.

import type { CapacityEnvironment, CapacityView, EnvStatus } from '../contracts/contracts';
import type { ControllerOutcome } from './controller';
import { failureCause } from './controller';
import { statusRowIcon } from './env-row';
import type { RowIcon } from './rows';

export interface CapacityRow {
  id: string;
  label: string;
  description?: string;
  tooltip?: string;
  icon: RowIcon;
  children?: CapacityRow[];
}

// The panel's cadence. There is no refresh button (R11), so the figures are paced rather than
// pressed, and the two numbers are the whole of that pacing.
//
// The tick is what a quiet fleet is re-read on: `usedMemory` is a node-wide metrics sample that
// moves with no relation to the fleet's projections, so an idle fleet pushes no frame and the
// panel would otherwise go on presenting the reading taken when it was opened.
export const CAPACITY_TICK_MS = 5 * 60 * 1000;

// The floor under a fleet-change read. A move of the fleet is figures that moved and still reads
// at once, but a provisioning burst is many frames within seconds — so no fleet-change read starts
// within this of the last read, the further read a coalesced burst issues included. Nothing else
// is floored: a panel becoming visible and a credential landing are the operator's own moves and
// read at once whatever the gap says.
export const CAPACITY_MIN_READ_GAP_MS = 10 * 1000;

// k8s memory quantities arrive in mixed units — every memory figure on the contract is a free-form
// quantity string — so each is normalised to one uniform Gi display rather than shown as it came.
// Binary suffixes are powers of 1024 and decimal ones powers of 1000; a bare number is bytes. The
// multi-char binary suffixes precede the single-char decimal ones so the scan matches `Mi` before
// `M`. Mirrors the bot's `_MEMORY_UNIT_FACTORS`.
const MEMORY_UNIT_FACTORS: Array<[string, number]> = [
  ['Ki', 1024],
  ['Mi', 1024 ** 2],
  ['Gi', 1024 ** 3],
  ['Ti', 1024 ** 4],
  ['Pi', 1024 ** 5],
  ['Ei', 1024 ** 6],
  ['k', 1000],
  ['M', 1000 ** 2],
  ['G', 1000 ** 3],
  ['T', 1000 ** 4],
  ['P', 1000 ** 5],
  ['E', 1000 ** 6],
  ['m', 1e-3],
  ['u', 1e-6],
  ['n', 1e-9],
];

const GIB = 1024 ** 3;

// A k8s quantity as a byte count, or undefined when this scan cannot read it. `Number('')` is 0
// and `Number(' 1 ')` is 1, so the figure is matched rather than coerced.
function parseMemory(quantity: string): number | undefined {
  const text = quantity.trim();
  let factor = 1;
  let figure = text;
  for (const [suffix, unitFactor] of MEMORY_UNIT_FACTORS) {
    if (text.endsWith(suffix)) {
      factor = unitFactor;
      figure = text.slice(0, -suffix.length);
      break;
    }
  }
  if (!/^[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?$/.test(figure)) {
    return undefined;
  }
  return Number(figure) * factor;
}

// A quantity in a uniform `Gi` to one decimal. An unreadable one is returned verbatim rather than
// raising: a surprise value from the controller shows as itself and the panel still renders.
export function toGi(quantity: string): string {
  const bytes = parseMemory(quantity);
  if (bytes === undefined) {
    return quantity;
  }
  return (bytes / GIB).toFixed(1) + 'Gi';
}

// The ` · 35.0%` tail of the usage row. The ratio is not a wire field — it is computed from the
// two quantities — so it is dropped whenever either is unreadable or the total is zero: the row
// then carries its figures alone rather than a guessed one.
function percentTail(used: string, total: string): string {
  const top = parseMemory(used);
  const bottom = parseMemory(total);
  if (top === undefined || bottom === undefined || bottom === 0) {
    return '';
  }
  return ' · ' + ((top / bottom) * 100).toFixed(1) + '%';
}

function memoryRow(view: CapacityView): CapacityRow {
  const total = toGi(view.allocatableMemory);
  const description =
    view.usedMemory === undefined || view.usedMemory === null
      ? 'unavailable · ' + total + ' allocatable'
      : toGi(view.usedMemory) + ' / ' + total + percentTail(view.usedMemory, view.allocatableMemory);
  return {
    id: 'memory',
    label: 'Memory',
    description,
    // The header figure is the WHOLE node's, system pods included, so it may exceed the sum of
    // the rows below it.
    tooltip:
      "Measured memory usage across the whole node, system pods included, against the node's" +
      ' allocatable total. A metrics read that failed reports no usage rather than a zero.',
    icon: { icon: 'pulse', color: 'charts.blue' },
  };
}

function committedRow(view: CapacityView): CapacityRow {
  return {
    id: 'committed',
    label: 'Committed',
    description: toGi(view.committedMemory),
    tooltip:
      'Summed container limits — dev container and sidecars — of every environment holding a live' +
      ' pod. Admission is a count cap and deliberately overcommits, so this may exceed the' +
      ' allocatable total.',
    icon: { icon: 'layers', color: 'charts.purple' },
  };
}

// The parenthetical after the count, in the bot's words: the environments started on a timer
// overflow slot, then the capacity-exempt environments on the node outside the count — each only
// while it is above zero, and nothing while neither is.
function besideTheCount(view: CapacityView): string {
  const clauses: string[] = [];
  const overflow = view.overflowEnvironments;
  if (overflow > 0) {
    clauses.push(
      overflow === 1 ? '1 on a timer overflow slot' : overflow + ' on timer overflow slots'
    );
  }
  if (view.exemptEnvironments > 0) {
    clauses.push('+' + view.exemptEnvironments + ' exempt');
  }
  return clauses.length > 0 ? ' (' + clauses.join(', ') + ')' : '';
}

// The one row that states a limit. The numerator is the wire's own slot count and never the
// length of the list below it.
function environmentsRow(view: CapacityView, labelFor: (envId: string) => string): CapacityRow {
  const cap = view.maxEnvironments;
  const uncapped = cap === undefined || cap === null;
  const atCap = !uncapped && view.runningEnvironments >= cap;
  const row: CapacityRow = {
    id: 'environments',
    label: 'Running environments',
    description: uncapped
      ? view.runningEnvironments + ' · no configured cap' + besideTheCount(view)
      : view.runningEnvironments + ' / ' + cap + besideTheCount(view),
    tooltip: "The admission gate's slot count on this node.",
    icon: { icon: 'vm', color: 'charts.blue' },
    children: environmentRows(view.environments || [], labelFor),
  };
  if (uncapped) {
    row.tooltip =
      "This node carries no entry in the controller's node configuration. That is not an absent" +
      ' limit: the admission gate refuses every create and start on a node it cannot size.';
    row.icon = { icon: 'warning', color: 'charts.yellow' };
    return row;
  }
  if (atCap) {
    row.tooltip =
      'The node is at its configured cap: the admission gate refuses the next create or start' +
      " until a slot frees up; only a scheduled timer run's start may still take an overflow slot" +
      " above it, and a capacity-exempt environment's start is not held to the count.";
    row.icon = { icon: 'warning', color: 'charts.yellow' };
  }
  return row;
}

// The statuses the breakdown lists: running environments and those starting or stopping, a first
// start (`provisioning`) counting as starting. Everything else is left out.
const LISTED_STATUSES: ReadonlySet<EnvStatus> = new Set<EnvStatus>([
  'running',
  'starting',
  'stopping',
  'provisioning',
]);

// The per-env breakdown, ordered the way the fleet tree orders its rows so one env sits in the
// same place in both. A `CapacityEnvironment` carries no name, so the label is resolved through
// the fleet the window holds and falls back to the env-id.
function environmentRows(
  environments: CapacityEnvironment[],
  labelFor: (envId: string) => string
): CapacityRow[] {
  return environments
    .filter((environment) => LISTED_STATUSES.has(environment.status))
    .map((environment) => ({ label: labelFor(environment.envId), environment }))
    .sort((left, right) => {
      const byLabel = left.label.localeCompare(right.label);
      if (byLabel !== 0) {
        return byLabel;
      }
      return left.environment.envId < right.environment.envId ? -1 : 1;
    })
    .map(({ label, environment }) => ({
      id: 'environment:' + environment.envId,
      label,
      // An env with no pod contributes nothing measured and its committed figure is the
      // prospective one — the profile's memory limit.
      description:
        environment.usedMemory === undefined || environment.usedMemory === null
          ? toGi(environment.committedMemory) + ' committed'
          : toGi(environment.usedMemory) + ' / ' + toGi(environment.committedMemory),
      // The status icon the fleet tree draws for the same env. The warning override there is a
      // function of the issues channel, which this projection does not carry.
      icon: statusRowIcon(environment.status),
    }));
}

function nodeRow(view: CapacityView): CapacityRow {
  return {
    id: 'node',
    label: 'Node',
    description: view.node,
    icon: { icon: 'server', color: 'charts.blue' },
  };
}

// The view's whole row list, from the answer that was asked for. A refusal is a row and not a
// popup: nothing about capacity is worth interrupting the operator for (R31).
export function capacityRows(
  outcome: ControllerOutcome<CapacityView>,
  labelFor: (envId: string) => string
): CapacityRow[] {
  if (outcome.outcome !== 'ok') {
    return [
      {
        id: 'unavailable',
        label: 'Capacity unavailable',
        description: failureCause(outcome),
        icon: { icon: 'warning', color: 'charts.yellow' },
      },
    ];
  }
  const view = outcome.body;
  return [memoryRow(view), committedRow(view), environmentsRow(view, labelFor), nodeRow(view)];
}
