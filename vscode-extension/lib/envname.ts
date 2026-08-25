// vscode-free read of the per-pod env display-name file (/run/kubecoder/env-name).
//
// The file is the window's SEED for the environment's display name, not its live source:
// extension.ts reads it once, at activation, so the first title paint is populated before
// any frame has arrived, and every value after that comes off the controller's pushed
// environment record (slice 173).
//
// The bring-up variable KUBECODER_ENVIRONMENT_NAME is NOT usable even for that seed: a
// pod's environment cannot be mutated, so it goes stale the moment `kc env rename` runs.
// The worker rewrites this file live instead (worker/internal/envname/envname.go `Write` /
// `Remove`, driven from startup and from the surface-③ POST /env-name route), and an
// ABSENT file means the name is unset (`Read` returns present=false on IsNotExist,
// envname.go:55-57).
//
// node:fs only — no runtime dependency, and no `vscode`, so it is unit-testable under
// `node --test`.

import * as fs from 'node:fs';

// The dev container mounts a per-pod writable emptyDir here (podcomposer.py:103-110,
// RUN_KUBECODER_MOUNT_PATH), so the directory itself exists for the whole life of the pod
// even when no name has ever been written to it.
export const ENV_NAME_DIR = '/run/kubecoder';
export const ENV_NAME_FILE = 'env-name';

function envNamePath(dir: string): string {
  return dir + '/' + ENV_NAME_FILE;
}

// readEnvName returns the environment's display name, or '' when it is unset.
//
// An absent file is the normal unset state and is silent. Any other read failure logs
// once and degrades identically, so an unreadable file costs the display name rather
// than the activation (EX-08).
//
// Exactly one trailing newline is trimmed, mirroring the writer's `name + "\n"` and the
// Go reader's TrimSuffix (envname.go:31, :60) — a name's own spaces and brackets survive
// verbatim.
export function readEnvName(dir: string): string {
  let content: string;
  try {
    content = fs.readFileSync(envNamePath(dir), 'utf8');
  } catch (err) {
    // Node's errno rides on the Error as `code`, which the Error type does not declare.
    const code = err instanceof Error ? (err as NodeJS.ErrnoException).code : undefined;
    if (code !== 'ENOENT') {
      console.warn(
        '[kubecoder-session-restore] env-name read failed: ' +
          (err instanceof Error && err.message ? err.message : String(err))
      );
    }
    return '';
  }
  return content.endsWith('\n') ? content.slice(0, -1) : content;
}
