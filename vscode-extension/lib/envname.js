'use strict';

// vscode-free read + change-watch of the per-pod env display-name file
// (/run/kubecoder/env-name), the single live source for the environment's name
// (slice 071, R4 / D175).
//
// The bring-up variable KUBECODER_ENVIRONMENT_NAME is NOT usable here: a pod's
// environment cannot be mutated, so it goes stale the moment `kc env rename` runs. The
// worker rewrites this file live instead (worker/internal/envname/envname.go `Write` /
// `Remove`, driven from startup and from the surface-③ POST /env-name route), and an
// ABSENT file means the name is unset (`Read` returns present=false on IsNotExist,
// envname.go:55-57).
//
// There is no push channel for a rename — the worker's localhost SSE carries session
// events only — so the change signal is an fs watch. It watches the DIRECTORY, not the
// file: `Write` is tmp-then-rename (envname.go:32-36), so a watch registered on the
// file's inode goes stale after the first rename. That same rename is why the `.tmp`
// write generates events of its own, which are filtered by filename below.
//
// node:fs only — no runtime dependency, and no `vscode`, so both halves are unit-testable
// under `node --test`.

const fs = require('node:fs');

// The dev container mounts a per-pod writable emptyDir here (podcomposer.py:103-110,
// RUN_KUBECODER_MOUNT_PATH), so the directory itself exists for the whole life of the pod
// even when no name has ever been written to it.
const ENV_NAME_DIR = '/run/kubecoder';
const ENV_NAME_FILE = 'env-name';

function envNamePath(dir) {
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
function readEnvName(dir) {
  let content;
  try {
    content = fs.readFileSync(envNamePath(dir), 'utf8');
  } catch (err) {
    if (!err || err.code !== 'ENOENT') {
      console.warn(
        '[kubecoder-session-restore] env-name read failed: ' +
          (err && err.message ? err.message : err)
      );
    }
    return '';
  }
  return content.endsWith('\n') ? content.slice(0, -1) : content;
}

// isEnvNameEvent decides whether a directory event concerns the name file. The
// tmp-then-rename write produces events for `env-name.tmp` too, and re-rendering the
// title off a half-written temp file is precisely what the atomic write exists to
// prevent.
//
// A null filename means the platform could not say which entry changed. The directory
// holds only the name file and its transient `.tmp` sibling, so the safe answer is to
// re-read: the read is cheap and setting the context key again is idempotent.
function isEnvNameEvent(filename) {
  if (typeof filename !== 'string') {
    return true;
  }
  return filename === ENV_NAME_FILE;
}

// watchEnvName calls onChange whenever the name file is created, rewritten or removed. It
// returns a closeable handle for context.subscriptions so a window reload does not leak
// the watcher.
//
// A watch that cannot be established degrades to no live tracking: the title still
// renders the name read at activation. Given the emptyDir above that is unreachable while
// the pod is up, so it is a degradation rather than a supported mode.
function watchEnvName(dir, onChange) {
  let watcher;
  try {
    watcher = fs.watch(dir, (eventType, filename) => {
      if (isEnvNameEvent(filename)) {
        onChange();
      }
    });
  } catch (err) {
    console.warn(
      '[kubecoder-session-restore] env-name watch failed, the title will not track a rename: ' +
        (err && err.message ? err.message : err)
    );
    return { close() {} };
  }

  // An FSWatcher is an EventEmitter, so an 'error' with no listener is rethrown as an
  // uncaught exception in the extension host. Losing the watch costs live tracking; it
  // must not take the host down with it.
  watcher.on('error', (err) => {
    console.warn(
      '[kubecoder-session-restore] env-name watch failed, the title will not track a rename: ' +
        (err && err.message ? err.message : err)
    );
    watcher.close();
  });

  return {
    close() {
      watcher.close();
    },
  };
}

module.exports = {
  readEnvName,
  watchEnvName,
  isEnvNameEvent,
  ENV_NAME_DIR,
  ENV_NAME_FILE,
};
