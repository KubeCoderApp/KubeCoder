import { test } from 'node:test';
import * as assert from 'node:assert';
import * as fs from 'node:fs';
import * as path from 'node:path';
import {
  ATTACH_SESSION_COMMAND_ID,
  CAPACITY_VIEW_ID,
  CLEAR_CREDENTIAL_COMMAND_ID,
  COMMAND_PREFIX,
  CREATE_ENVIRONMENT_COMMAND_ID,
  CREATE_SESSION_COMMAND_ID,
  CONFIG_SECTION,
  CONTROLLER_URL_SETTING,
  CREDENTIAL_STATE_CONTEXT_KEY,
  DELETE_ENVIRONMENT_COMMAND_ID,
  DELETE_TIMER_COMMAND_ID,
  ENROLL_MACHINE_COMMAND_ID,
  ENTER_CREDENTIAL_COMMAND_ID,
  ENVIRONMENTS_VIEW_ID,
  ENVIRONMENT_ROW_CONTEXT,
  HIDDEN_ENVIRONMENTS_CONTEXT_KEY,
  HIDDEN_LIST_CONTEXT_KEY,
  IN_POD_OPEN_SESSION_PANEL_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
  OPEN_HELP_COMMAND_ID,
  PROBE_SHARE_BEFORE_OPEN_SETTING,
  RENAME_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  RUN_TIMER_COMMAND_ID,
  SESSION_ROW_CONTEXT,
  SHOW_DEFAULT_LIST_COMMAND_ID,
  SHOW_HIDDEN_LIST_COMMAND_ID,
  SHOW_SSH_ACTIONS_SETTING,
  SHOW_TUNNEL_ACTIONS_SETTING,
  UPDATE_MANIFEST_URL_SETTING,
  START_ENVIRONMENT_COMMAND_ID,
  START_PENDING_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
  STOP_SESSION_COMMAND_ID,
  TIMERS_VIEW_ID,
  TIMER_ROW_CONTEXT,
  VIEW_CONTAINER_ID,
  environmentRowWhen,
  sessionRowWhen,
  timerRowWhen,
} from '../lib/views';
import {
  CREATE_SESSION_TOKEN,
  SSH_OPEN_NEW_TOKEN,
  SSH_OPEN_TOKEN,
  START_PENDING_TOKEN,
  TUNNEL_OPEN_NEW_TOKEN,
  TUNNEL_OPEN_TOKEN,
  environmentContextValue,
} from '../lib/env-actions';
import type { OpenActions } from '../lib/env-actions';
import { rowVerbs } from '../lib/env-pick';
import type { SessionRow } from '../lib/sessions';
import {
  SESSION_ATTACH_TOKEN,
  SESSION_STOP_TOKEN,
  sessionContextValue,
  sessionRows,
} from '../lib/sessions';
import { TIMER_DELETE_TOKEN, TIMER_RUN_TOKEN, timerContextValue } from '../lib/timers';
import type { EnvStatus, Environment, SessionView, Timer } from '../contracts/contracts';

// Both visibility settings on and this window attached to nothing — the out-of-the-box install.
const OPEN_ON: OpenActions = { ssh: true, tunnel: true };

// What these assertions read off each manifest. Only the members compared below are named: a
// manifest carries more, and naming what is not read would invite an assertion that drifts.
interface ContributedView {
  id: string;
  name: string;
  visibility?: string;
}

interface ContributedContainer {
  id: string;
  title: string;
  icon: string;
}

interface ContributedCommand {
  command: string;
  title?: string;
  category?: string;
  icon?: string;
}

interface ContributedWelcome {
  view: string;
  contents: string;
  when: string;
}

interface ContributedMenuEntry {
  command: string;
  when?: string;
  group?: string;
}

interface ContributedSetting {
  type: string;
  default: unknown;
  scope?: string;
}

interface DesktopManifest {
  publisher: string;
  name: string;
  main: string;
  extensionKind: string[];
  dependencies?: Record<string, string>;
  contributes: {
    viewsContainers: { activitybar: ContributedContainer[] };
    views: Record<string, ContributedView[]>;
    viewsWelcome: ContributedWelcome[];
    commands?: ContributedCommand[];
    menus: {
      'view/title': ContributedMenuEntry[];
      'view/item/context': ContributedMenuEntry[];
      commandPalette: ContributedMenuEntry[];
    };
    configuration: { properties: Record<string, ContributedSetting> };
  };
}

interface InPodManifest {
  publisher: string;
  name: string;
  contributes: { commands?: ContributedCommand[] };
}

// Both manifests are read from the SOURCE tree: the suite runs from the compiled mirror under
// out/, so this subproject's own sits two levels up rather than one (tsconfig.json), and the
// in-pod extension's one further. They are required rather than imported because those paths
// resolve from the emitted file, not from this one.
const manifest: DesktopManifest = require('../../package.json');
const inPod: InPodManifest = require('../../../vscode-extension/package.json');

const PROJECT_DIR = path.resolve(__dirname, '../..');

// The four open verbs, in the order the row carries them (R23: SSH pair first).
const OPEN_VERBS = [
  OPEN_ENVIRONMENT_SSH_COMMAND_ID,
  OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
  OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
];

// R16's row verbs, in the order the manifest contributes them. None is reachable from the palette.
const ROW_VERBS = [
  ...OPEN_VERBS,
  START_ENVIRONMENT_COMMAND_ID,
  START_PENDING_COMMAND_ID,
  RETRY_ENVIRONMENT_COMMAND_ID,
  STOP_ENVIRONMENT_COMMAND_ID,
  KILL_ENVIRONMENT_COMMAND_ID,
  OPEN_ENVIRONMENT_FILES_COMMAND_ID,
  RESTART_ENVIRONMENT_COMMAND_ID,
  RESET_ENVIRONMENT_COMMAND_ID,
  DELETE_ENVIRONMENT_COMMAND_ID,
  RENAME_ENVIRONMENT_COMMAND_ID,
  CREATE_SESSION_COMMAND_ID,
  ATTACH_SESSION_COMMAND_ID,
  STOP_SESSION_COMMAND_ID,
  RUN_TIMER_COMMAND_ID,
  DELETE_TIMER_COMMAND_ID,
];

// R1: the extension runs UI-side, in the operator's local VS Code, so it is reachable in a window
// attached to no remote at all. `workspace` — the in-pod extension's kind — would put it in the
// remote extension host and make it exactly the thing this slice exists not to be.
test('runs UI-side', () => {
  assert.deepStrictEqual(manifest.extensionKind, ['ui']);
  assert.strictEqual(manifest.main, './out/extension.js');
});

// R1/R9/R7: one Activity Bar container of its own, holding three views — the environment tree,
// the timers, then capacity at the bottom. The order is the manifest's and is what puts the timers
// between the two and capacity last.
test('contributes one activity bar container holding the three views, capacity last', () => {
  const containers = manifest.contributes.viewsContainers.activitybar;
  assert.strictEqual(containers.length, 1);
  assert.strictEqual(containers[0].id, VIEW_CONTAINER_ID);
  assert.strictEqual(containers[0].icon, 'media/kubecoder-activitybar.svg');
  assert.ok(fs.existsSync(path.join(PROJECT_DIR, containers[0].icon)), 'the container icon is missing');

  assert.deepStrictEqual(Object.keys(manifest.contributes.views), [VIEW_CONTAINER_ID]);
  assert.deepStrictEqual(
    manifest.contributes.views[VIEW_CONTAINER_ID].map((view) => view.id),
    [ENVIRONMENTS_VIEW_ID, TIMERS_VIEW_ID, CAPACITY_VIEW_ID]
  );
});

// R7: the view's name is the bare word, and nothing else in the manifest names the view.
test('the timers view is named Timers and carries no count in its title', () => {
  const timers = manifest.contributes.views[VIEW_CONTAINER_ID].find(
    (view) => view.id === TIMERS_VIEW_ID
  );
  assert.ok(timers !== undefined);
  assert.strictEqual(timers.name, 'Timers');
  assert.deepStrictEqual(
    manifest.contributes.menus['view/title'].filter((entry) =>
      (entry.when || '').includes(TIMERS_VIEW_ID)
    ),
    []
  );
});

// R9: the capacity view's collapsed state is remembered across restarts, and remembering it is
// the host's job. A `visibility` on a view contribution is an INITIAL state — declared, it is what
// the view comes up as the first time the container is rendered — and neither view declares one,
// so what the panel comes up as is what the operator last left it as. Nothing in the extension
// sets it either: the tree API offers no way to collapse a view, and this one asks for none.
test('neither view declares an initial state over the one the host remembers', () => {
  for (const view of manifest.contributes.views[VIEW_CONTAINER_ID]) {
    assert.strictEqual(view.visibility, undefined, view.id + ' declares an initial visibility');
  }
});

// R11: no refresh affordance anywhere — not a command, not a view-title button, not a menu entry.
// The whole `contributes` block is searched, so the rule holds over contributions this phase does
// not yet make.
test('contributes no refresh affordance', () => {
  assert.doesNotMatch(JSON.stringify(manifest.contributes), /refresh/i);
});

// Both extensions run in the same window, and a window has one command registry across its two
// extension hosts. The extension ids must differ and no command id may be contributed twice.
test('cannot collide with the in-pod extension in one window', () => {
  assert.notStrictEqual(
    manifest.publisher + '.' + manifest.name,
    inPod.publisher + '.' + inPod.name
  );

  const inPodCommands = (inPod.contributes.commands || []).map((entry) => entry.command);
  for (const entry of manifest.contributes.commands || []) {
    assert.ok(
      entry.command.startsWith(COMMAND_PREFIX),
      entry.command + ' does not carry the ' + COMMAND_PREFIX + ' prefix'
    );
    assert.ok(!inPodCommands.includes(entry.command), entry.command + ' is contributed twice');
  }
});

// The compiled tree is the whole of what ships: only the host-provided `vscode` module is
// available at runtime.
test('declares no runtime dependency', () => {
  assert.strictEqual(manifest.dependencies, undefined);
});

// R10/R16/R30/R33: the environment title's two verbs, the three palette entries the credential is
// held behind, and the nine verbs an environment row carries. Their ids are the same constants the
// host registrations use (test/extension.test.ts pins that half), so a rename on either side
// leaves a contributed command with nothing behind it and reddens here.
test('contributes the title verbs, the credential commands and the row verbs', () => {
  assert.deepStrictEqual(
    (manifest.contributes.commands || []).map((entry) => entry.command),
    [
      CREATE_ENVIRONMENT_COMMAND_ID,
      OPEN_HELP_COMMAND_ID,
      SHOW_HIDDEN_LIST_COMMAND_ID,
      SHOW_DEFAULT_LIST_COMMAND_ID,
      OPEN_ENVIRONMENT_COMMAND_ID,
      ENROLL_MACHINE_COMMAND_ID,
      ENTER_CREDENTIAL_COMMAND_ID,
      CLEAR_CREDENTIAL_COMMAND_ID,
      ...OPEN_VERBS,
      START_ENVIRONMENT_COMMAND_ID,
      START_PENDING_COMMAND_ID,
      RETRY_ENVIRONMENT_COMMAND_ID,
      STOP_ENVIRONMENT_COMMAND_ID,
      KILL_ENVIRONMENT_COMMAND_ID,
      OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      RESTART_ENVIRONMENT_COMMAND_ID,
      RESET_ENVIRONMENT_COMMAND_ID,
      DELETE_ENVIRONMENT_COMMAND_ID,
      RENAME_ENVIRONMENT_COMMAND_ID,
      CREATE_SESSION_COMMAND_ID,
      ATTACH_SESSION_COMMAND_ID,
      STOP_SESSION_COMMAND_ID,
      RUN_TIMER_COMMAND_ID,
      DELETE_TIMER_COMMAND_ID,
    ]
  );
  // A command reads as KubeCoder's either way round: the palette entries carry it in their title,
  // and a row verb carries it as a `category` so the label on the row's own button and in its
  // overflow menu is the verb alone.
  for (const entry of manifest.contributes.commands || []) {
    assert.ok(
      (entry.title || '').startsWith('KubeCoder: ') || entry.category === 'KubeCoder',
      entry.command + ' does not read as a KubeCoder entry'
    );
  }
});

// R2: the suffix split, which no other assertion reads. The four verbs the context menu carries
// read as the bare verb; the four lifecycle row buttons keep the " Environment" suffix — the
// operator scoped the rename to the menu. The identity check above is green either way round,
// since all fourteen row commands satisfy it through `category`, so both halves are pinned here:
// stripping the suffix from the buttons is as wrong as restoring it on the menu.
test('the context-menu verbs read bare and the lifecycle buttons keep their suffix', () => {
  const titles = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry.title || ''])
  );
  const menu: Array<[string, string]> = [
    [RESTART_ENVIRONMENT_COMMAND_ID, 'Restart'],
    [RESET_ENVIRONMENT_COMMAND_ID, 'Reset'],
    [DELETE_ENVIRONMENT_COMMAND_ID, 'Delete'],
    [RENAME_ENVIRONMENT_COMMAND_ID, 'Rename'],
  ];
  const buttons: Array<[string, string]> = [
    [START_ENVIRONMENT_COMMAND_ID, 'Start'],
    [RETRY_ENVIRONMENT_COMMAND_ID, 'Retry'],
    [STOP_ENVIRONMENT_COMMAND_ID, 'Stop'],
    [KILL_ENVIRONMENT_COMMAND_ID, 'Kill'],
  ];
  for (const [id, verb] of menu) {
    assert.strictEqual(titles.get(id), verb, id + ' does not read as the bare verb');
  }
  for (const [id, verb] of buttons) {
    assert.strictEqual(titles.get(id), verb + ' Environment', id + ' lost its suffix');
  }
});

// The welcome entries a credential state gates: the first-run surface, which every entry gated on
// anything but a `ready` credential is.
const FIRST_RUN_WELCOME = manifest.contributes.viewsWelcome.filter(
  (entry) => !entry.when.startsWith(CREDENTIAL_STATE_CONTEXT_KEY + ' == ready')
);

// R12: the first-run surface. Welcome contents are what an empty view shows, and they are gated
// on the credential state the extension publishes — one entry for a machine holding nothing, one
// for a credential the controller refused, one for storage that would not say which. A `when`
// naming a key nothing publishes renders nothing at all, so both halves are pinned against the
// same constant. The two entries after them are the empty default list's.
test('the environment view carries a first-run state for each credential state', () => {
  const welcome = manifest.contributes.viewsWelcome;

  assert.deepStrictEqual(
    welcome.map((entry) => entry.view),
    welcome.map(() => ENVIRONMENTS_VIEW_ID)
  );
  assert.deepStrictEqual(
    FIRST_RUN_WELCOME.map((entry) => entry.when),
    [
      CREDENTIAL_STATE_CONTEXT_KEY + ' == none',
      CREDENTIAL_STATE_CONTEXT_KEY + ' == refused',
      CREDENTIAL_STATE_CONTEXT_KEY + ' == unreadable',
    ]
  );
  assert.strictEqual(welcome.length, FIRST_RUN_WELCOME.length + 2);
});

// Ruling D1: the empty default list says so, of a fleet the window has read with a working
// credential — `hiddenEnvironments` is published `unloaded` until the fetch lands, and an entry
// gated on `none` or `some` matches neither that nor the key unpublished — and offers the way into
// the hidden list when that list holds anything. VS Code renders welcome contents only while the
// view has no children, and the hidden list is a view with none whenever it is empty, so both
// entries are gated on the default list being the one shown. The two are exclusive on the hidden
// state, so the host never stacks them.
test('the empty default list says nothing is running, and offers the hidden list when it holds any', () => {
  const ready = CREDENTIAL_STATE_CONTEXT_KEY + ' == ready && !' + HIDDEN_LIST_CONTEXT_KEY;
  const lists = manifest.contributes.viewsWelcome.filter(
    (entry) => !FIRST_RUN_WELCOME.includes(entry)
  );
  assert.deepStrictEqual(lists, [
    {
      view: ENVIRONMENTS_VIEW_ID,
      contents: 'No environments are running.',
      when: ready + ' && ' + HIDDEN_ENVIRONMENTS_CONTEXT_KEY + ' == none',
    },
    {
      view: ENVIRONMENTS_VIEW_ID,
      contents:
        'No environments are running.\n[Show stopped and managed environments](command:' +
        SHOW_HIDDEN_LIST_COMMAND_ID +
        ')',
      when: ready + ' && ' + HIDDEN_ENVIRONMENTS_CONTEXT_KEY + ' == some',
    },
  ]);
});

// A welcome button is a markdown command link, and a link naming a command the manifest does not
// contribute is a dead button. Every link in every entry is checked against the contributions.
test('every welcome button names a contributed command', () => {
  const contributed = (manifest.contributes.commands || []).map((entry) => entry.command);
  let links = 0;

  for (const entry of manifest.contributes.viewsWelcome) {
    for (const match of entry.contents.matchAll(/\(command:([^)]+)\)/g)) {
      links += 1;
      assert.ok(contributed.includes(match[1]), match[1] + ' is not a contributed command');
    }
  }
  assert.ok(links > 0, 'no welcome entry offers a way out of the first-run state');
});

// R35: enrolling is the way out of the first-run state that needs nothing pasted, so it is a
// button in the welcome contents of BOTH credential states — a machine holding nothing, and one
// whose credential the controller refused, which re-enrolling replaces. The manual entry stays
// beside it as the fallback (R35).
test('both first-run states offer enrolling and the manual entry', () => {
  for (const entry of FIRST_RUN_WELCOME) {
    const links = [...entry.contents.matchAll(/\(command:([^)]+)\)/g)].map((match) => match[1]);
    assert.deepStrictEqual(
      links,
      [ENROLL_MACHINE_COMMAND_ID, ENTER_CREDENTIAL_COMMAND_ID],
      entry.when
    );
  }
});

// R10, with ruling D1's swap: the environment view's title carries exactly four actions. Three are
// contributed here — the eye or the Back arrow, the `+` and the help icon, all drawn as icons
// because they sit in the `navigation` group and carry one. The eye and the Back arrow are two
// entries the title shows one at a time: their `when` clauses are inverse on the hidden-list key
// and otherwise the same. The fourth action is collapse-all, which the host draws for a tree view
// created with `showCollapseAll` (test/extension.test.ts pins that half) and which is contributed
// nowhere. So this menu holding these entries, for this view, IS the four-action rule: a fifth
// action could only arrive here.
//
// Help is the far-right one BECAUSE of the `@` ordinal on its group: the host orders a group's
// entries by that ordinal and, where an entry carries none, by comparing the entries' titles — so
// an unordinalled help entry would land either side of the `+` on how `KubeCoder: Open Help`
// happens to sort against `KubeCoder: Create Environment`. The swap's `@0` puts it left of both.
test('the environment view title carries the list swap, create and help, in that order', () => {
  const ready =
    'view == ' + ENVIRONMENTS_VIEW_ID + ' && ' + CREDENTIAL_STATE_CONTEXT_KEY + ' == ready';
  assert.deepStrictEqual(manifest.contributes.menus['view/title'], [
    {
      command: SHOW_HIDDEN_LIST_COMMAND_ID,
      when: ready + ' && !' + HIDDEN_LIST_CONTEXT_KEY,
      group: 'navigation@0',
    },
    {
      command: SHOW_DEFAULT_LIST_COMMAND_ID,
      when: ready + ' && ' + HIDDEN_LIST_CONTEXT_KEY,
      group: 'navigation@0',
    },
    {
      command: CREATE_ENVIRONMENT_COMMAND_ID,
      when:
        'view == ' +
        ENVIRONMENTS_VIEW_ID +
        ' && ' +
        CREDENTIAL_STATE_CONTEXT_KEY +
        ' == ready',
      group: 'navigation@1',
    },
    {
      command: OPEN_HELP_COMMAND_ID,
      when: 'view == ' + ENVIRONMENTS_VIEW_ID,
      group: 'navigation@2',
    },
  ]);

  // A title action with no icon renders as a text label in the overflow rather than as a button.
  for (const [command, icon] of [
    [SHOW_HIDDEN_LIST_COMMAND_ID, '$(eye)'],
    [SHOW_DEFAULT_LIST_COMMAND_ID, '$(arrow-left)'],
    [CREATE_ENVIRONMENT_COMMAND_ID, '$(add)'],
    [OPEN_HELP_COMMAND_ID, '$(question)'],
  ]) {
    const contributed = (manifest.contributes.commands || []).find(
      (entry) => entry.command === command
    );
    assert.strictEqual(contributed && contributed.icon, icon, command + ' is not drawn as a button');
  }
});

// Ruling D1's words: the eye reads as what it shows, and the arrow as Back. A title action's
// tooltip is its command's title, and the `category` keeps the KubeCoder prefix off it.
test('the eye reads as the hidden list it shows, and the arrow as Back', () => {
  const titles = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry])
  );
  for (const [command, title] of [
    [SHOW_HIDDEN_LIST_COMMAND_ID, 'Show hidden environments'],
    [SHOW_DEFAULT_LIST_COMMAND_ID, 'Back'],
  ]) {
    const entry = titles.get(command);
    assert.strictEqual(entry && entry.title, title);
    assert.strictEqual(entry && entry.category, 'KubeCoder');
  }
});

// A verb that cannot work is not offered: creating needs a credential this window knows is held
// and unrefused — `ready` alone, so the window whose read failed is out too, nothing having
// refused anything there — while clearing needs one that MAY be held, which is every state but
// the one that knows nothing is stored, the window whose read failed included. Both read the same
// key the welcome contents are gated on.
test('the palette offers each verb only where it can work', () => {
  assert.deepStrictEqual(manifest.contributes.menus.commandPalette, [
    {
      command: CREATE_ENVIRONMENT_COMMAND_ID,
      when: CREDENTIAL_STATE_CONTEXT_KEY + ' == ready',
    },
    // The pick lists the fleet the window holds, which a window with no working credential holds
    // none of.
    {
      command: OPEN_ENVIRONMENT_COMMAND_ID,
      when: CREDENTIAL_STATE_CONTEXT_KEY + ' == ready',
    },
    { command: CLEAR_CREDENTIAL_COMMAND_ID, when: CREDENTIAL_STATE_CONTEXT_KEY + ' != none' },
    // The list swap acts on what the view shows, and is drawn in the view's own title.
    { command: SHOW_HIDDEN_LIST_COMMAND_ID, when: 'false' },
    { command: SHOW_DEFAULT_LIST_COMMAND_ID, when: 'false' },
    ...ROW_VERBS.map((command) => ({ command, when: 'false' })),
  ]);
});

// The two enrollment routes are unauthenticated, so enrolling works in every credential state:
// holding nothing, holding one the controller refused, and holding a working one it replaces. It
// therefore carries no palette gate at all, which is what its absence from the list above states.
test('enrolling is offered in every credential state', () => {
  const gated = manifest.contributes.menus.commandPalette.some(
    (entry) => entry.command === ENROLL_MACHINE_COMMAND_ID
  );
  assert.ok(!gated, 'enrolling is gated in the palette');
});

// Help reads a setting and opens a URL: it needs no credential and no fleet, and the operator who
// cannot enroll is exactly who reaches for it. So neither of its two surfaces is gated — unlike
// the create action it sits beside in the title.
test('help is offered in every credential state', () => {
  const gated = manifest.contributes.menus.commandPalette.some(
    (entry) => entry.command === OPEN_HELP_COMMAND_ID
  );
  assert.ok(!gated, 'help is gated in the palette');

  const title = manifest.contributes.menus['view/title'].find(
    (entry) => entry.command === OPEN_HELP_COMMAND_ID
  );
  assert.ok(title, 'the environment view title carries no help action');
  assert.doesNotMatch(title.when || '', new RegExp(CREDENTIAL_STATE_CONTEXT_KEY));
});

// Every row verb acts on the environment the pressed row addresses, and the palette hands a
// command no argument at all — so a palette entry for one of them could only fire on nothing.
// `when: false` is how the manifest says a contributed command is reachable from its menus alone.
test('no row verb is reachable from the palette', () => {
  const palette = new Map(
    manifest.contributes.menus.commandPalette.map((entry) => [entry.command, entry.when])
  );
  for (const command of ROW_VERBS) {
    assert.strictEqual(palette.get(command), 'false', command + ' is offered in the palette');
  }
});

// The controller's origin is a setting, contributed under the section the extension reads it from.
// `application` scope is R4 stated in the manifest: one controller and one fleet, so there is no
// per-workspace or per-window override of which controller a window talks to.
test('contributes the controller URL as an application-scoped setting', () => {
  const key = CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING;
  const setting = manifest.contributes.configuration.properties[key];

  assert.ok(setting !== undefined, key + ' is not contributed');
  assert.strictEqual(setting.type, 'string');
  assert.strictEqual(setting.default, 'https://kubecoder.home');
  assert.strictEqual(setting.scope, 'application');
});

// R19: two settings, both defaulting ON, so an untouched install shows exactly what the deployment
// composes. They live in the section this extension reads (P3's), not the in-pod extension's
// `kubecoder.` one, and they are `application`-scoped for the same reason the controller URL is —
// one fleet panel, identical in every window.
test('contributes the two open-action settings, both defaulting on', () => {
  for (const key of [SHOW_SSH_ACTIONS_SETTING, SHOW_TUNNEL_ACTIONS_SETTING]) {
    const id = CONFIG_SECTION + '.' + key;
    const setting = manifest.contributes.configuration.properties[id];

    assert.ok(setting !== undefined, id + ' is not contributed');
    assert.strictEqual(setting.type, 'boolean');
    assert.strictEqual(setting.default, true, id + ' does not default on');
    assert.strictEqual(setting.scope, 'application');
  }
});

// R37: the self-update's manifest URL is a setting, `application`-scoped like the rest of this
// section — one machine runs one installed extension, so there is no per-window override — and a
// string rather than a flag, because emptying it is what turns the check off. Its DEFAULT is not
// written out here: test/publish.test.ts derives that from the packaging script's own constants,
// which is what holds it to the file CI publishes.
test('contributes the update manifest url as an application-scoped setting', () => {
  const key = CONFIG_SECTION + '.' + UPDATE_MANIFEST_URL_SETTING;
  const setting = manifest.contributes.configuration.properties[key];

  assert.ok(setting !== undefined, key + ' is not contributed');
  assert.strictEqual(setting.type, 'string');
  assert.strictEqual(setting.scope, 'application');
});

// #829's off switch for the Windows share check is UNDECLARED, which is the whole of what makes it
// undocumented: a key with no `contributes.configuration` entry is in no Settings UI and completes
// nowhere, while VS Code still reads it out of settings.json. It has no manifest default either, so
// its default-on lives at the read site (extension.ts). The key is spelled out here because it is
// deliberately in no doc — this and P1's done-record are the only route back to it.
test('contributes no entry for the share check switch, and nothing else', () => {
  assert.strictEqual(
    CONFIG_SECTION + '.' + PROBE_SHARE_BEFORE_OPEN_SETTING,
    'kubecoderDesktop.probeShareBeforeOpen'
  );
  assert.deepStrictEqual(Object.keys(manifest.contributes.configuration.properties).sort(), [
    CONFIG_SECTION + '.' + CONTROLLER_URL_SETTING,
    CONFIG_SECTION + '.' + SHOW_SSH_ACTIONS_SETTING,
    CONFIG_SECTION + '.' + SHOW_TUNNEL_ACTIONS_SETTING,
    CONFIG_SECTION + '.' + UPDATE_MANIFEST_URL_SETTING,
  ].sort());
});

// R16: what an environment row offers, and where. The host draws row buttons for the `inline`
// group alone; every other group is reached by right-click (or Shift+F10) and by nothing else, so
// the group name is the whole of the visible/context-menu split — Start, Stop, Kill and Retry are
// inline and Restart, Reset, Delete and Rename are not.
//
// The `@N` order numbers leave the row's earlier slots free for the phases that fill them
// (vscode-desktop/docs/row-actions.md): 1-2 the SSH pair, 3-4 the tunnel pair, 5-6 the lifecycle
// slot, 7 create-session, 8 the Samba folder. A gap is a reservation, not an omission.
test('an environment row carries the lifecycle slot inline and the rest in the overflow', () => {
  assert.deepStrictEqual(manifest.contributes.menus['view/item/context'], [
    {
      command: OPEN_ENVIRONMENT_SSH_COMMAND_ID,
      when: environmentRowWhen(SSH_OPEN_TOKEN),
      group: 'inline@1',
    },
    {
      command: OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID,
      when: environmentRowWhen(SSH_OPEN_NEW_TOKEN),
      group: 'inline@2',
    },
    {
      command: OPEN_ENVIRONMENT_TUNNEL_COMMAND_ID,
      when: environmentRowWhen(TUNNEL_OPEN_TOKEN),
      group: 'inline@3',
    },
    {
      command: OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID,
      when: environmentRowWhen(TUNNEL_OPEN_NEW_TOKEN),
      group: 'inline@4',
    },
    {
      command: START_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('start'),
      group: 'inline@5',
    },
    {
      command: START_PENDING_COMMAND_ID,
      when: environmentRowWhen(START_PENDING_TOKEN),
      group: 'inline@5',
    },
    {
      command: RETRY_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('retry'),
      group: 'inline@5',
    },
    { command: STOP_ENVIRONMENT_COMMAND_ID, when: environmentRowWhen('stop'), group: 'inline@5' },
    { command: KILL_ENVIRONMENT_COMMAND_ID, when: environmentRowWhen('kill'), group: 'inline@6' },
    {
      command: CREATE_SESSION_COMMAND_ID,
      when: environmentRowWhen(CREATE_SESSION_TOKEN),
      group: 'inline@7',
    },
    {
      command: OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      when: environmentRowWhen('samba'),
      group: 'inline@8',
    },
    {
      command: RESTART_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('restart'),
      group: '9_environment@1',
    },
    {
      command: RESET_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('reset'),
      group: '9_environment@2',
    },
    {
      command: DELETE_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('delete'),
      group: '9_environment@3',
    },
    {
      command: RENAME_ENVIRONMENT_COMMAND_ID,
      when: environmentRowWhen('rename'),
      group: '9_environment@4',
    },
    {
      command: ATTACH_SESSION_COMMAND_ID,
      when: sessionRowWhen(SESSION_ATTACH_TOKEN),
      group: 'inline@1',
    },
    {
      command: STOP_SESSION_COMMAND_ID,
      when: sessionRowWhen(SESSION_STOP_TOKEN),
      group: 'inline@2',
    },
    {
      command: RUN_TIMER_COMMAND_ID,
      when: timerRowWhen(TIMER_RUN_TOKEN),
      group: 'inline@1',
    },
    {
      command: DELETE_TIMER_COMMAND_ID,
      when: timerRowWhen(TIMER_DELETE_TOKEN),
      group: '9_timer@1',
    },
  ]);
});

// The environment view holds two kinds of row, and a menu entry that named the view alone would
// put an environment's buttons on the session rows under it. Every entry names the row KIND too,
// which is what the `viewItem` half of each clause is — and a timer row's entries name the timers
// view and its kind.
test('every row menu entry is scoped to the view and to a row kind', () => {
  const scopes = [
    'view == ' + ENVIRONMENTS_VIEW_ID + ' && viewItem =~ /^' + ENVIRONMENT_ROW_CONTEXT + '\\b',
    'view == ' + ENVIRONMENTS_VIEW_ID + ' && viewItem =~ /^' + SESSION_ROW_CONTEXT + '\\b',
    'view == ' + TIMERS_VIEW_ID + ' && viewItem =~ /^' + TIMER_ROW_CONTEXT + '\\b',
  ];
  for (const entry of manifest.contributes.menus['view/item/context']) {
    assert.ok(
      scopes.some((scope) => (entry.when || '').startsWith(scope)),
      entry.command + ' is not scoped to a view and a row kind'
    );
  }
});

// An inline button renders as an icon; a menu entry with no icon renders as a text label. So the
// verbs in the slot carry one and the overflow's four do not — an overflow entry is read as a
// word in a context menu, which is where its icon would never be drawn.
test('every inline verb carries an icon and no overflow verb does', () => {
  const icons = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry.icon])
  );
  for (const entry of manifest.contributes.menus['view/item/context']) {
    const inline = (entry.group || '').startsWith('inline');
    assert.strictEqual(
      icons.get(entry.command) !== undefined,
      inline,
      entry.command + (inline ? ' has no icon for its button' : ' carries an unrenderable icon')
    );
  }
});

// R23: both pairs wear the SAME two icons, SSH first, so on the four-button row nothing but a
// button's hover distinguishes the SSH arrow from the tunnel one — and that hover is the
// command's own title. So the two arrows share an icon, the two new-window buttons share theirs,
// the two icons differ from each other, and each title names its transport and only its own.
test('both open pairs wear the same two icons and are told apart by their titles', () => {
  const contributed = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry])
  );
  const open = OPEN_VERBS.map((id) => {
    const entry = contributed.get(id);
    assert.ok(entry !== undefined, id + ' is not contributed');
    return entry;
  });
  const [sshHere, sshNew, tunnelHere, tunnelNew] = open;

  assert.strictEqual(
    sshHere.icon,
    tunnelHere.icon,
    'the two arrows wear different icons: ' + sshHere.icon + ' and ' + tunnelHere.icon
  );
  assert.strictEqual(
    sshNew.icon,
    tunnelNew.icon,
    'the two new-window buttons wear different icons: ' + sshNew.icon + ' and ' + tunnelNew.icon
  );
  assert.notStrictEqual(
    sshHere.icon,
    sshNew.icon,
    'both buttons of a pair wear one icon, so the pair reads as one verb twice'
  );

  const titles = open.map((entry) => entry.title || '');
  assert.strictEqual(
    new Set(titles).size,
    titles.length,
    'two open buttons carry the same hover: ' + titles.join(' / ')
  );
  for (const [entry, mine, theirs] of [
    [sshHere, 'ssh', 'tunnel'],
    [sshNew, 'ssh', 'tunnel'],
    [tunnelHere, 'tunnel', 'ssh'],
    [tunnelNew, 'tunnel', 'ssh'],
  ] as Array<[ContributedCommand, string, string]>) {
    const title = (entry.title || '').toLowerCase();
    assert.ok(title.includes(mine), entry.command + ' does not name its transport: ' + entry.title);
    assert.ok(!title.includes(theirs), entry.command + ' names the other: ' + entry.title);
  }
});

// The join between the two halves of R16's mechanism. Which buttons a row carries is a match the
// HOST performs: each menu entry's `when` against the row's own `contextValue`. The clause is
// written in views.ts and copied into the manifest; the value is emitted by env-actions.ts. Every
// assertion above pins one half to itself, so a builder that goes wrong writes the same wrong
// clause into the manifest and into the comparison. The match below is read off the manifest's
// RAW string and run against the value a row really emits, which is the one place the two can be
// seen to disagree.
function matchesRow(when: string, view: string, contextValue: string): boolean {
  const clause = /^view == ([\w.]+) && viewItem =~ \/(.+)\/$/.exec(when);
  assert.ok(clause !== null, 'unrecognised when clause: ' + when);
  return clause[1] === view && new RegExp(clause[2]).test(contextValue);
}

function buttonsOn(view: string, contextValue: string): string[] {
  return manifest.contributes.menus['view/item/context']
    .filter((entry) => matchesRow(entry.when || '', view, contextValue))
    .map((entry) => entry.command);
}

function environment(overrides: Partial<Environment> = {}): Environment {
  return {
    envId: 'env-a',
    repo: 'pvginkel/KubeCoder',
    repos: [
      { url: 'https://github.com/pvginkel/KubeCoder.git', dir: '/work/KubeCoder', shared: false, ref: null },
    ],
    profile: 'default',
    status: 'running',
    mode: 'normal',
    setupRunning: false,
    capabilities: {
      capacityExempt: { enabled: false },
      codeTunnel: { enabled: false },
      fleetAdmin: { enabled: false },
      github: { level: 'rw' },
      samba: { enabled: true },
      sshd: { enabled: false },
    },
    endpoints: { dnsName: 'env-a.home' },
    memoryLimit: '8Gi',
    storage: { envFolder: '/envs/env-a' },
    createdAt: '2026-08-01T09:00:00Z',
    updatedAt: '2026-08-01T09:00:00Z',
    lastEnvActivity: null,
    managedBy: null,
    ...overrides,
  };
}

// What the context menu carries on a `running` row — the tail every case below that fixes the
// status at `running` ends with. The whole per-status gate is written out in the table further
// down; this is the one row of it the other tests reuse.
const RUNNING_MENU = [
  RESTART_ENVIRONMENT_COMMAND_ID,
  DELETE_ENVIRONMENT_COMMAND_ID,
  RENAME_ENVIRONMENT_COMMAND_ID,
];

// The two verbs a SESSION row carries. Nothing else may reach one, and neither may reach anything
// else.
const SESSION_VERBS: string[] = [ATTACH_SESSION_COMMAND_ID, STOP_SESSION_COMMAND_ID];

// The button set the host lands on, per status — vscode-desktop/docs/row-actions.md's two tables,
// written out rather than derived, so a change to either mapping has to be made here too. `menu`
// is the bot's own gate verb for verb (bot/docs/ux/button-rows.md): Restart on `running`, Reset on
// `stopped`, Delete everywhere but `stopping`, Rename everywhere but `deleting`.
test('the manifest matches a row value into the button set that status calls for', () => {
  const rows: Array<{ status: EnvStatus; slot: string[]; menu: string[] }> = [
    {
      status: 'running',
      slot: [
        STOP_ENVIRONMENT_COMMAND_ID,
        CREATE_SESSION_COMMAND_ID,
        OPEN_ENVIRONMENT_FILES_COMMAND_ID,
      ],
      menu: [
        RESTART_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
      ],
    },
    {
      status: 'stopped',
      slot: [START_ENVIRONMENT_COMMAND_ID],
      menu: [
        RESET_ENVIRONMENT_COMMAND_ID,
        DELETE_ENVIRONMENT_COMMAND_ID,
        RENAME_ENVIRONMENT_COMMAND_ID,
      ],
    },
    {
      status: 'error',
      slot: [RETRY_ENVIRONMENT_COMMAND_ID, KILL_ENVIRONMENT_COMMAND_ID],
      menu: [DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID],
    },
    {
      status: 'provisioning',
      slot: [KILL_ENVIRONMENT_COMMAND_ID],
      menu: [DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID],
    },
    {
      status: 'starting',
      slot: [KILL_ENVIRONMENT_COMMAND_ID],
      menu: [DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID],
    },
    {
      status: 'stopping',
      slot: [KILL_ENVIRONMENT_COMMAND_ID],
      menu: [RENAME_ENVIRONMENT_COMMAND_ID],
    },
    { status: 'deleting', slot: [], menu: [DELETE_ENVIRONMENT_COMMAND_ID] },
  ];

  for (const row of rows) {
    const contextValue = environmentContextValue(
      environment({ status: row.status }),
      OPEN_ON,
      false
    );
    assert.deepStrictEqual(
      buttonsOn(ENVIRONMENTS_VIEW_ID, contextValue),
      [...row.slot, ...row.menu],
      row.status + ' carries the wrong buttons for ' + JSON.stringify(contextValue)
    );
  }
});

// A start this window sent and the controller has not answered: the spinner stands where Start
// was and nothing else moves. On any status but `stopped` the slot carries no Start to replace.
test('the manifest matches a pending start into the spinner in Start\'s place', () => {
  assert.deepStrictEqual(
    buttonsOn(
      ENVIRONMENTS_VIEW_ID,
      environmentContextValue(environment({ status: 'stopped' }), OPEN_ON, true)
    ),
    [
      START_PENDING_COMMAND_ID,
      RESET_ENVIRONMENT_COMMAND_ID,
      DELETE_ENVIRONMENT_COMMAND_ID,
      RENAME_ENVIRONMENT_COMMAND_ID,
    ]
  );
  assert.deepStrictEqual(
    buttonsOn(
      ENVIRONMENTS_VIEW_ID,
      environmentContextValue(environment({ status: 'starting' }), OPEN_ON, true)
    ),
    [KILL_ENVIRONMENT_COMMAND_ID, DELETE_ENVIRONMENT_COMMAND_ID, RENAME_ENVIRONMENT_COMMAND_ID]
  );
});

// The spinner is the one inline button that is no verb: it reads as the start under way, and wears
// the host's spinning icon.
test('the pending start reads as starting and spins', () => {
  const contributed = (manifest.contributes.commands || []).find(
    (entry) => entry.command === START_PENDING_COMMAND_ID
  );
  assert.strictEqual(contributed && contributed.title, 'Starting Environment…');
  assert.strictEqual(contributed && contributed.icon, '$(loading~spin)');
});

// R17/R18/R19/R22, matched by the host rather than compared to itself: the same table
// vscode-desktop/docs/row-actions.md states, run through the manifest's own raw clauses against
// the value a row really emits. A pair is present iff the deployment composes that transport AND
// its setting is on; the attached row loses that transport's whole pair and keeps the other's.
test('the manifest matches the open pairs the deployment and the settings allow', () => {
  const running = environment({ status: 'running' });
  const composing = (sshd: boolean, codeTunnel: boolean): Environment => ({
    ...running,
    capabilities: {
      ...running.capabilities,
      sshd: { enabled: sshd },
      codeTunnel: { enabled: codeTunnel },
    },
  });
  const tail = [
    STOP_ENVIRONMENT_COMMAND_ID,
    CREATE_SESSION_COMMAND_ID,
    OPEN_ENVIRONMENT_FILES_COMMAND_ID,
    ...RUNNING_MENU,
  ];
  const [sshHere, sshNew, tunnelHere, tunnelNew] = OPEN_VERBS;

  const cases: Array<{ name: string; env: Environment; open: OpenActions; buttons: string[] }> = [
    { name: 'neither composed', env: composing(false, false), open: OPEN_ON, buttons: [] },
    { name: 'sshd alone', env: composing(true, false), open: OPEN_ON, buttons: [sshHere, sshNew] },
    {
      name: 'tunnel alone',
      env: composing(false, true),
      open: OPEN_ON,
      buttons: [tunnelHere, tunnelNew],
    },
    {
      name: 'both composed',
      env: composing(true, true),
      open: OPEN_ON,
      buttons: [sshHere, sshNew, tunnelHere, tunnelNew],
    },
    {
      name: 'both composed, the SSH setting off',
      env: composing(true, true),
      open: { ssh: false, tunnel: true },
      buttons: [tunnelHere, tunnelNew],
    },
    {
      name: 'both composed, the tunnel setting off',
      env: composing(true, true),
      open: { ssh: true, tunnel: false },
      buttons: [sshHere, sshNew],
    },
    {
      name: 'attached over SSH',
      env: composing(true, true),
      open: { ...OPEN_ON, attachedOver: 'ssh' },
      buttons: [tunnelHere, tunnelNew],
    },
    {
      name: 'attached over the tunnel',
      env: composing(true, true),
      open: { ...OPEN_ON, attachedOver: 'tunnel' },
      buttons: [sshHere, sshNew],
    },
  ];

  for (const row of cases) {
    const contextValue = environmentContextValue(row.env, row.open, false);
    assert.deepStrictEqual(
      buttonsOn(ENVIRONMENTS_VIEW_ID, contextValue),
      [...row.buttons, ...tail],
      row.name + ' carries the wrong buttons for ' + JSON.stringify(contextValue)
    );
  }
});

// The 2026-08-31 ruling on R3, matched by the host: both pairs are `running`-only, whatever the
// deployment composes — the footing the two buttons beside them, create-session and the Samba
// folder, are already on. Not that every other status is a row without a pod (an errored
// environment may still hold one): `running` is simply the only status the pairs are offered on.
test('the manifest matches no open button on a row that is not running', () => {
  const composed = (status: EnvStatus): Environment => ({
    ...environment({ status }),
    capabilities: {
      ...environment().capabilities,
      sshd: { enabled: true },
      codeTunnel: { enabled: true },
    },
  });
  const openOn = (status: EnvStatus): string[] =>
    buttonsOn(
      ENVIRONMENTS_VIEW_ID,
      environmentContextValue(composed(status), OPEN_ON, false)
    ).filter((command) => OPEN_VERBS.includes(command));
  const elsewhere: EnvStatus[] = [
    'provisioning',
    'starting',
    'stopping',
    'stopped',
    'deleting',
    'error',
  ];

  assert.deepStrictEqual(openOn('running'), [...OPEN_VERBS]);
  for (const status of elsewhere) {
    assert.deepStrictEqual(openOn(status), [], status + ' carries open buttons');
  }
});

// The Samba folder is the one button off the status: it rides the share's three gates, so a
// running environment whose deployment composes no Samba loses it and keeps the rest.
test('a row with no share is matched by every clause but the Samba one', () => {
  const contextValue = environmentContextValue(
    environment({ capabilities: { ...environment().capabilities, samba: { enabled: false } } }),
    OPEN_ON,
    false
  );
  assert.deepStrictEqual(buttonsOn(ENVIRONMENTS_VIEW_ID, contextValue), [
    STOP_ENVIRONMENT_COMMAND_ID,
    CREATE_SESSION_COMMAND_ID,
    ...RUNNING_MENU,
  ]);
});

// The `\b` boundaries, matched rather than read: a clause that lost them would take `start` out of
// a row carrying `restart`, which every `running` row now does. The values below are pared down to
// the one token each probe is about — the boundaries are what is under test, not a row's shape.
test('no clause matches a token inside a longer word', () => {
  assert.deepStrictEqual(buttonsOn(ENVIRONMENTS_VIEW_ID, ENVIRONMENT_ROW_CONTEXT + ' restart'), [
    RESTART_ENVIRONMENT_COMMAND_ID,
  ]);
  // The spinner's token starts with `start`: a Start clause matching inside it would draw the play
  // button beside the spinner.
  assert.deepStrictEqual(
    buttonsOn(ENVIRONMENTS_VIEW_ID, ENVIRONMENT_ROW_CONTEXT + ' ' + START_PENDING_TOKEN),
    [START_PENDING_COMMAND_ID]
  );
  // The open tokens are camelCase pairs sharing a prefix, so each clause has to match its own
  // token alone: `sshNew` must not draw the arrow `sshHere` does. Since P3 no row emits one half
  // without the other, so these two values are probes rather than row shapes.
  assert.deepStrictEqual(
    buttonsOn(ENVIRONMENTS_VIEW_ID, ENVIRONMENT_ROW_CONTEXT + ' ' + SSH_OPEN_NEW_TOKEN),
    [OPEN_ENVIRONMENT_SSH_NEW_WINDOW_COMMAND_ID]
  );
  assert.deepStrictEqual(
    buttonsOn(ENVIRONMENTS_VIEW_ID, ENVIRONMENT_ROW_CONTEXT + ' ' + TUNNEL_OPEN_NEW_TOKEN),
    [OPEN_ENVIRONMENT_TUNNEL_NEW_WINDOW_COMMAND_ID]
  );
});

// R6: the pick is a palette command, named as the requirement names it, and the view's title
// carries no button for it.
test('Open Environment is a palette command and no title action', () => {
  const contributed = (manifest.contributes.commands || []).find(
    (entry) => entry.command === OPEN_ENVIRONMENT_COMMAND_ID
  );
  assert.strictEqual(contributed && contributed.title, 'KubeCoder: Open Environment…');
  assert.ok(
    !manifest.contributes.menus['view/title'].some(
      (entry) => entry.command === OPEN_ENVIRONMENT_COMMAND_ID
    ),
    'the pick is a title action'
  );
});

// D232 for the pick's second step, matched by the host: the verbs it offers on an environment are
// exactly the buttons and menu entries the manifest's raw clauses draw on that environment's row,
// in the row's order, each labelled with the title the row's tooltip or menu entry reads. The one
// button it leaves out is the spinner a pending start shows, which is no verb.
test('the pick offers the verbs the host draws on the row, under their titles', () => {
  const titles = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry.title])
  );
  const statuses: EnvStatus[] = [
    'provisioning',
    'running',
    'stopping',
    'stopped',
    'starting',
    'deleting',
    'error',
  ];
  const opens: OpenActions[] = [
    OPEN_ON,
    { ssh: false, tunnel: true },
    { ssh: true, tunnel: false },
    { ...OPEN_ON, attachedOver: 'ssh' },
    { ...OPEN_ON, attachedOver: 'tunnel' },
  ];
  for (const status of statuses) {
    for (const samba of [true, false]) {
      for (const open of opens) {
        const base = environment({ status });
        const env: Environment = {
          ...base,
          capabilities: {
            ...base.capabilities,
            sshd: { enabled: true },
            codeTunnel: { enabled: true },
            samba: { enabled: samba },
          },
        };
        for (const startPending of [false, true]) {
          const verbs = rowVerbs(env, open, startPending);
          const name =
            status +
            (samba ? '' : ', no share') +
            (startPending ? ', start pending' : '') +
            ', ' +
            JSON.stringify(open);
          assert.deepStrictEqual(
            verbs.map((verb) => verb.command),
            buttonsOn(
              ENVIRONMENTS_VIEW_ID,
              environmentContextValue(env, open, startPending)
            ).filter((command) => command !== START_PENDING_COMMAND_ID),
            name
          );
          for (const verb of verbs) {
            assert.strictEqual(verb.label, titles.get(verb.command), name + ': ' + verb.command);
          }
        }
      }
    }
  }
});

// A session as the controller's unified list carries one. `mode` and `state` are what the attach
// gate reads, so each case below overrides only those.
function session(overrides: Partial<SessionView> = {}): SessionView {
  return {
    name: 'claude',
    title: 'Reviewing the deploy chart',
    state: 'running',
    mode: 'interactive',
    cwd: '/work/DesignAssistant',
    lastActivityAt: '2026-08-01T09:00:00Z',
    working: false,
    ...overrides,
  };
}

// The row that session becomes under an environment, built by the tree's own constructor so the
// `lingering` half of the gate is the one the rows really carry.
function row(view: SessionView, lingering: boolean): SessionRow {
  return sessionRows('env-a', [view], lingering)[0];
}

// R24/R26, matched by the host rather than compared to itself: the session row's own two buttons,
// run through the manifest's raw clauses against the value a row really emits. Stop is on every
// row; the arrow is on a running INTERACTIVE session of the environment this window is attached
// to, and nothing else — a tmux attach reaches no other row.
test('the manifest matches the session buttons the attach gate allows', () => {
  const cases: Array<{
    name: string;
    row: SessionRow;
    attached: boolean;
    buttons: string[];
  }> = [
    {
      name: 'attached, running, interactive',
      row: row(session(), false),
      attached: true,
      buttons: [ATTACH_SESSION_COMMAND_ID, STOP_SESSION_COMMAND_ID],
    },
    {
      name: 'a window attached to another environment',
      row: row(session(), false),
      attached: false,
      buttons: [STOP_SESSION_COMMAND_ID],
    },
    {
      name: 'headless',
      row: row(session({ mode: 'headless' }), false),
      attached: true,
      buttons: [STOP_SESSION_COMMAND_ID],
    },
    {
      name: 'stopped',
      row: row(session({ state: 'stopped' }), false),
      attached: true,
      buttons: [STOP_SESSION_COMMAND_ID],
    },
    // The lingering row an environment that is not running still holds. It is the manifest that
    // has to leave it button-less: the row drops both tokens, and every session entry is gated on
    // one of them.
    {
      name: 'lingering, under an environment that is not running',
      row: row(session(), true),
      attached: true,
      buttons: [],
    },
    {
      name: 'lingering and headless',
      row: row(session({ mode: 'headless', state: 'stopped' }), true),
      attached: true,
      buttons: [],
    },
  ];

  for (const entry of cases) {
    const contextValue = sessionContextValue(entry.row, entry.attached);
    assert.deepStrictEqual(
      buttonsOn(ENVIRONMENTS_VIEW_ID, contextValue),
      entry.buttons,
      entry.name + ' carries the wrong buttons for ' + JSON.stringify(contextValue)
    );
  }
});

// The three row kinds, kept apart by their markers and their views, and the capacity view. An
// environment's buttons may not reach the session rows under it, a session's may not reach the
// environment, a timer's reach neither and neither's reaches a timer, and none belongs to the
// capacity panel.
test('no button reaches another row kind or the capacity view', () => {
  const environmentRow = environmentContextValue(environment(), OPEN_ON, false);
  const sessionRow = sessionContextValue(row(session(), false), true);
  const timerRow = timerContextValue(timer());

  for (const command of buttonsOn(ENVIRONMENTS_VIEW_ID, environmentRow)) {
    assert.ok(!SESSION_VERBS.includes(command), command + ' reaches an environment row');
    assert.ok(!TIMER_VERBS.includes(command), command + ' reaches an environment row');
  }
  for (const command of buttonsOn(ENVIRONMENTS_VIEW_ID, sessionRow)) {
    assert.ok(SESSION_VERBS.includes(command), command + ' reaches a session row');
  }
  assert.deepStrictEqual(buttonsOn(TIMERS_VIEW_ID, timerRow), TIMER_VERBS);
  assert.deepStrictEqual(buttonsOn(ENVIRONMENTS_VIEW_ID, timerRow), []);
  assert.deepStrictEqual(buttonsOn(TIMERS_VIEW_ID, environmentRow), []);
  assert.deepStrictEqual(buttonsOn(TIMERS_VIEW_ID, sessionRow), []);
  assert.deepStrictEqual(buttonsOn(ENVIRONMENTS_VIEW_ID, SESSION_ROW_CONTEXT), []);
  assert.deepStrictEqual(buttonsOn(TIMERS_VIEW_ID, TIMER_ROW_CONTEXT), []);
  assert.deepStrictEqual(buttonsOn(CAPACITY_VIEW_ID, environmentRow), []);
  assert.deepStrictEqual(buttonsOn(CAPACITY_VIEW_ID, sessionRow), []);
  assert.deepStrictEqual(buttonsOn(CAPACITY_VIEW_ID, timerRow), []);
});

// A timer as the stream carries one, for the rows the timer table below matches.
function timer(overrides: Partial<Timer> = {}): Timer {
  return {
    timerId: 't-1',
    repo: 'pvginkel/KubeCoder',
    title: 'Nightly triage',
    prompt: 'Triage the inbox.',
    cron: '0 3 * * *',
    timezone: 'Europe/Amsterdam',
    createdAt: '2026-09-18T08:00:00Z',
    lastForcedStop: null,
    ...overrides,
  };
}

// R7's two verbs, in the order the manifest contributes them: Run now inline, Delete in the context
// menu.
const TIMER_VERBS: string[] = [RUN_TIMER_COMMAND_ID, DELETE_TIMER_COMMAND_ID];

// The timer row's buttons, matched by the host against the value a row really emits: Run now and
// Delete on an idle row whatever its records say, Delete alone while a run is in flight.
test('the manifest matches the timer buttons a run in flight allows', () => {
  const running = {
    scheduledFor: '2026-09-19T01:00:00Z',
    startedAt: '2026-09-19T01:00:05Z',
    startedEnvironment: false,
  };
  const cases: Array<{ name: string; timer: Timer; buttons: string[] }> = [
    { name: 'never run', timer: timer(), buttons: TIMER_VERBS },
    {
      name: 'last run failed',
      timer: timer({
        lastFailure: {
          scheduledFor: '2026-09-19T01:00:00Z',
          startedAt: '2026-09-19T01:00:05Z',
          endedAt: '2026-09-19T01:00:06Z',
          outcome: 'failed',
          reason: 'timeout',
        },
      }),
      buttons: TIMER_VERBS,
    },
    { name: 'running', timer: timer({ running }), buttons: [DELETE_TIMER_COMMAND_ID] },
  ];
  for (const entry of cases) {
    const contextValue = timerContextValue(entry.timer);
    assert.deepStrictEqual(
      buttonsOn(TIMERS_VIEW_ID, contextValue),
      entry.buttons,
      entry.name + ' carries the wrong buttons for ' + JSON.stringify(contextValue)
    );
  }
});

// Run now reads as the verb it is on the row's button, and Delete as the bare verb in the context
// menu, as the environment's menu verbs do.
test('the timer verbs read as Run Now and Delete', () => {
  const titles = new Map(
    (manifest.contributes.commands || []).map((entry) => [entry.command, entry.title || ''])
  );
  assert.strictEqual(titles.get(RUN_TIMER_COMMAND_ID), 'Run Now');
  assert.strictEqual(titles.get(DELETE_TIMER_COMMAND_ID), 'Delete');
});

// R27: the attach is a command the IN-POD extension contributes, and the two projects meet on that
// id alone. This is the join, read off the other project's own manifest — the same file the
// collision guard above reads — so a rename on either side reddens here.
test('the attach names a command the in-pod extension contributes', () => {
  const inPodCommands = (inPod.contributes.commands || []).map((entry) => entry.command);
  assert.ok(
    inPodCommands.includes(IN_POD_OPEN_SESSION_PANEL_COMMAND_ID),
    IN_POD_OPEN_SESSION_PANEL_COMMAND_ID + ' is not contributed by the in-pod extension'
  );
  // It is the other project's command, so this manifest must not contribute it: two registrations
  // for one id in one window is what the prefix rule exists to prevent.
  assert.ok(
    !(manifest.contributes.commands || []).some(
      (entry) => entry.command === IN_POD_OPEN_SESSION_PANEL_COMMAND_ID
    )
  );
});
