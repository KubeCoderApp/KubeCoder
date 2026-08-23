'use strict';

const { test } = require('node:test');
const assert = require('node:assert');
const { composeWindowTitle, composeEnvironmentName } = require('../lib/title');

const ENV_ID = 'pvginkel-iotsupport-123456';
const FOLDER_NAME = 'IoTSupport';
const DISPLAY_NAME = 'IoTSupport-Env-1';
const WORKSPACE_FILE = {
  scheme: 'file',
  path: '/work/IoTSupport/IoTSupport.code-workspace',
};

// ---------------------------------------------------------------------------
// The operator's rendering table (qa_log.md Q8) — one test per row, asserting the
// rendered string exactly. These four ARE the requirement (CT-12 … CT-14); everything
// below covers the edges the table does not reach.
// ---------------------------------------------------------------------------

// TS-06-01 (CT-12) — folder open, no display name: the folder label, then the bracketed
// env-id suffix, and NO workspace indicator.
test('folder open with no display name renders the folder label and the suffix', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: FOLDER_NAME,
      workspaceFile: null,
      envId: ENV_ID,
    }),
    'IoTSupport [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-02 (CT-13) — workspace open, no display name: the " (Workspace)" indicator is
// appended, and the label comes from the .code-workspace basename minus its extension.
test('workspace open with no display name renders the workspace indicator', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: FOLDER_NAME,
      workspaceFile: WORKSPACE_FILE,
      envId: ENV_ID,
    }),
    'IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-03 (CT-14) — folder open, display name set: the display name replaces the label.
test('folder open with a display name renders the display name', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: DISPLAY_NAME,
      folderName: FOLDER_NAME,
      workspaceFile: null,
      envId: ENV_ID,
    }),
    'IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-04 (CT-14) — workspace open, display name set: byte-identical to the folder case.
// This is the load-bearing negative of the whole table — the indicator must NOT survive a
// set display name, which is exactly what Q8 was asked to settle.
test('workspace open with a display name drops the workspace indicator', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: DISPLAY_NAME,
      folderName: FOLDER_NAME,
      workspaceFile: WORKSPACE_FILE,
      envId: ENV_ID,
    }),
    'IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// ---------------------------------------------------------------------------
// Edge behaviour
// ---------------------------------------------------------------------------

// TS-06-05 — an empty window (no folder, no workspace) has no label at all. The suffix
// stands alone: no leading space, and no literal `undefined`.
test('an empty window renders the suffix alone', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: '',
      workspaceFile: null,
      envId: ENV_ID,
    }),
    '[KubeCoder: pvginkel-iotsupport-123456]'
  );
  // vscode.workspace.workspaceFolders is `undefined` — not `[]` — in an empty window, so
  // a missing folderName must behave identically to an empty one.
  assert.strictEqual(
    composeWindowTitle({ displayName: '', workspaceFile: null, envId: ENV_ID }),
    '[KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-06 — a whitespace-only display name is treated as unset, not as an empty label:
// `kc env rename` writes verbatim, so " " would otherwise erase the label entirely.
test('a blank display name falls back to the workspace label', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '   ',
      folderName: FOLDER_NAME,
      workspaceFile: null,
      envId: ENV_ID,
    }),
    'IoTSupport [KubeCoder: pvginkel-iotsupport-123456]'
  );
  assert.strictEqual(
    composeWindowTitle({
      displayName: '\n',
      folderName: FOLDER_NAME,
      workspaceFile: WORKSPACE_FILE,
      envId: ENV_ID,
    }),
    'IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-07 — a missing env-id degrades to the bare label rather than rendering
// `KubeCoder: undefined`. A usable title beats a broken one.
test('a missing env-id drops the suffix instead of rendering undefined', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: FOLDER_NAME,
      workspaceFile: null,
      envId: undefined,
    }),
    'IoTSupport'
  );
  assert.strictEqual(
    composeWindowTitle({
      displayName: DISPLAY_NAME,
      folderName: FOLDER_NAME,
      workspaceFile: WORKSPACE_FILE,
      envId: '  ',
    }),
    'IoTSupport-Env-1'
  );
});

// TS-06-08 — no env-id AND no label: the title contributes nothing rather than a stray
// space or a bracket fragment.
test('no env-id and no label renders the empty string', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: '',
      workspaceFile: null,
      envId: '',
    }),
    ''
  );
});

// TS-06-09 — the display name is rendered verbatim: spaces and brackets are part of a
// name the operator chose, and must not be escaped, trimmed or reformatted.
test('a display name with spaces and brackets survives verbatim', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: 'My Env [staging]',
      folderName: FOLDER_NAME,
      workspaceFile: null,
      envId: ENV_ID,
    }),
    'My Env [staging] [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-10 — the workspace label is the basename minus the `.code-workspace` extension,
// not the full path, and not the folder name. A workspace file whose name does NOT carry
// the extension keeps its basename intact.
test('the workspace label is the basename minus the .code-workspace extension', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: 'ignored',
      workspaceFile: { scheme: 'file', path: '/work/deep/nested/Team Project.code-workspace' },
      envId: ENV_ID,
    }),
    'Team Project (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: 'ignored',
      workspaceFile: { scheme: 'file', path: '/work/plain' },
      envId: ENV_ID,
    }),
    'plain (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-11 — an untitled workspace's path is a timestamp, not a name, so it renders as
// "Untitled (Workspace)" the way VS Code's own label service does rather than exposing
// the timestamp.
test('an untitled workspace renders as Untitled (Workspace)', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: '',
      workspaceFile: { scheme: 'untitled', path: '1555503116870' },
      envId: ENV_ID,
    }),
    'Untitled (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// TS-06-12 — the workspace path takes precedence over the folder name whenever a
// workspace is open: a multi-root workspace has folders too, and using folders[0] there
// would render one member folder as if it were the whole window.
test('an open workspace wins over the folder name', () => {
  assert.strictEqual(
    composeWindowTitle({
      displayName: '',
      folderName: 'first-member-folder',
      workspaceFile: WORKSPACE_FILE,
      envId: ENV_ID,
    }),
    'IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]'
  );
});

// ---------------------------------------------------------------------------
// ${kubecoderEnvironmentName} (slice 174, R2) — the environment's name alone, beside
// ${kubecoderRootName} rather than in place of it. Resolution order: the display name,
// then the env-id, then the empty string.
// ---------------------------------------------------------------------------

// The display name wins, and it is the WHOLE value: none of the composition
// ${kubecoderRootName} adds — folder label, workspace indicator, bracketed suffix —
// appears here, which is the requirement.
test('a display name renders as the environment name alone', () => {
  assert.strictEqual(
    composeEnvironmentName({ displayName: DISPLAY_NAME, envId: ENV_ID }),
    'IoTSupport-Env-1'
  );
});

// The env-id is the fallback the card names, and it renders bare: no `KubeCoder: `
// lead, no brackets.
test('an unset display name falls back to the bare env-id', () => {
  assert.strictEqual(composeEnvironmentName({ displayName: '', envId: ENV_ID }), ENV_ID);
});

// A whitespace-only name is not a name — the same rule composeWindowTitle applies, and
// what the rename path itself does: a whitespace-only rename trims to a clear
// (rename_service.py:60-61) and removes the file rather than writing blanks.
test('a whitespace-only display name falls back to the env-id', () => {
  assert.strictEqual(composeEnvironmentName({ displayName: '   ', envId: ENV_ID }), ENV_ID);
});

// Neither input yields a name: the empty string, with no special case. An unset context
// key already resolves to the empty string, so this is what the API does on its own
// (operator ruling, slice 174).
test('no display name and no env-id renders the empty string', () => {
  assert.strictEqual(composeEnvironmentName({ displayName: '', envId: '' }), '');
  assert.strictEqual(composeEnvironmentName({ displayName: '  ', envId: ' ' }), '');
  assert.strictEqual(composeEnvironmentName({}), '');
});

// A name's own spaces and brackets are part of it and survive verbatim, exactly as they
// do in ${kubecoderRootName}'s label.
test('a display name with spaces and brackets survives verbatim in the environment name', () => {
  assert.strictEqual(
    composeEnvironmentName({ displayName: 'My Env [staging]', envId: ENV_ID }),
    'My Env [staging]'
  );
});
