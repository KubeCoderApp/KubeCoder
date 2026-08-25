// Pure, vscode-free composition of the two window-title variables this extension
// contributes: ${kubecoderRootName} (slice 071, R4 / D175) and ${kubecoderEnvironmentName}
// (slice 174, R2). Each takes plain inputs — the environment's display name, the window's
// folder/workspace shape, and the env-id — and returns the exact string the extension
// pushes into the context key that variable resolves through. It imports nothing and does
// no I/O, so every row of the operator's rendering table is assertable under `node --test`
// with no live VS Code host.
//
// ${kubecoderRootName} is a COMPLETE replacement for the built-in ${rootName}, so it
// mirrors that variable's own composition — label, then workspace indicator, then a
// bracketed suffix — and substitutes `KubeCoder: <env-id>` where ${rootName} puts the
// remote name.
//
// It deliberately does NOT build on `vscode.workspace.name`. That value is
// `labelService.getWorkspaceLabel(workspace)` called with no options
// (mainThreadWorkspace.ts:137, VS Code 1.93.0), i.e. default verbosity — so it ALREADY
// carries both the " (Workspace)" indicator (labelService.ts:363) and the remote
// ` [suffix]` (appendWorkspaceSuffix, :492-497) that this variable exists to replace.
// Composing on top of it would double the indicator and leave the remote suffix stranded
// in the title. The short, suffix-free label is rebuilt here from the same basename rules
// the SHORT-verbosity branch uses: for a workspace file, the basename minus the
// `.code-workspace` extension (labelService.ts:348-351); for a folder, the basename of
// the folder uri (:383), which is what `WorkspaceFolder.name` already defaults to.

const WORKSPACE_INDICATOR = ' (Workspace)';
const WORKSPACE_EXTENSION = '.code-workspace';
const UNTITLED_SCHEME = 'untitled';
const UNTITLED_LABEL = 'Untitled';
const SUFFIX_LEAD = 'KubeCoder: ';

// The open `.code-workspace`, reduced to plain data by extension.ts. It is a projection of
// a `vscode.Uri` and NOT a wire shape: naming the host type here would tie the one module
// that must stay host-free to the host's typings.
export interface WorkspaceFileShape {
  scheme: string;
  path: string;
}

// The window's whole title input. `displayName` is `null` on the wire when the name is
// unset and '' from the activation seed; `folderName` is absent in an empty window, where
// `vscode.workspace.workspaceFolders` is `undefined` rather than `[]`; `envId` is absent
// when the pod spec's variable is missing.
export interface WindowTitleInputs {
  displayName?: string | null;
  folderName?: string;
  workspaceFile?: WorkspaceFileShape | null;
  envId?: string;
}

// ${kubecoderEnvironmentName} reads only these two of them.
export interface EnvironmentNameInputs {
  displayName?: string | null;
  envId?: string;
}

function asString(value: string | null | undefined): string {
  return typeof value === 'string' ? value : '';
}

function isBlank(value: string | null | undefined): boolean {
  return asString(value).trim().length === 0;
}

// The trailing segment of a Uri path, which is always '/'-separated regardless of host
// platform.
function basename(path: string): string {
  const segments = path.split('/');
  return segments[segments.length - 1];
}

// The label VS Code shows for an open .code-workspace: its basename minus the extension,
// plus the indicator (labelService.ts:348-351, :363). An untitled workspace has no
// meaningful filename — its path is a timestamp — and renders as "Untitled (Workspace)"
// (labelService.ts:338-339).
function workspaceLabel(workspaceFile: WorkspaceFileShape): string {
  if (workspaceFile.scheme === UNTITLED_SCHEME) {
    return UNTITLED_LABEL + WORKSPACE_INDICATOR;
  }
  let name = basename(workspaceFile.path);
  if (name.endsWith(WORKSPACE_EXTENSION)) {
    name = name.slice(0, -WORKSPACE_EXTENSION.length);
  }
  return name.length === 0 ? '' : name + WORKSPACE_INDICATOR;
}

// The label shown when the environment has no display name. This is the ONLY path the
// " (Workspace)" indicator appears on (qa_log.md Q8): a display name replaces the whole
// label, regardless of how the window was opened.
function fallbackLabel(inputs: WindowTitleInputs): string {
  if (inputs.workspaceFile) {
    return workspaceLabel(inputs.workspaceFile);
  }
  return asString(inputs.folderName);
}

// composeWindowTitle renders `<label> [KubeCoder: <env-id>]`.
export function composeWindowTitle(inputs: WindowTitleInputs): string {
  const displayName = asString(inputs.displayName);
  // A whitespace-only name is treated as unset rather than as an empty label: a name is
  // carried verbatim, spaces included, so an all-space one would otherwise render a title
  // that is nothing but the bracketed suffix.
  const label = isBlank(displayName) ? fallbackLabel(inputs) : displayName;

  const envId = asString(inputs.envId);
  if (isBlank(envId)) {
    // Degrade to the bare label rather than rendering `KubeCoder: undefined` — a usable
    // title beats a broken one. The pod spec always sets KUBECODER_ENVIRONMENT_ID
    // (podcomposer.py:1038), so this is a degradation, not a supported mode.
    return label;
  }

  const suffix = '[' + SUFFIX_LEAD + envId + ']';
  // An empty window (no folder, no workspace) has no label at all: render the suffix
  // alone rather than leading the title with a stray space.
  return label.length === 0 ? suffix : label + ' ' + suffix;
}

// composeEnvironmentName renders the environment's name and nothing else — no folder or
// workspace label, no workspace indicator, no bracketed suffix — for an operator's own
// window.title template. It is an alternative beside composeWindowTitle, not a stage of
// it: the two share only the rule that a whitespace-only display name is not a name.
//
// The resolution order is the display name, then the env-id, then the empty string. An
// unset context key already resolves to the empty string rather than to a fallback, so
// the empty resolution needs no special case (operator ruling, slice 174).
export function composeEnvironmentName(inputs: EnvironmentNameInputs): string {
  const displayName = asString(inputs.displayName);
  if (!isBlank(displayName)) {
    return displayName;
  }
  const envId = asString(inputs.envId);
  return isBlank(envId) ? '' : envId;
}
