// Reaching a remote URI, and knowing which environment this window is attached to. Two halves of
// one mechanism (docs/open-transports.md), and `vscode`-free like the rest of lib/: this
// module turns strings into strings, and the entry point turns the result into a `vscode.Uri`, a
// `vscode.openFolder` and a row decoration.

import type { Environment } from '../contracts/contracts';

// The two transports an environment can be opened over.
export type OpenTransport = 'ssh' | 'tunnel';

// The scheme a remote folder is opened on, and the handler prefix both transports' deep links wear.
// The SSH one and the tunnel's have the same form — `vscode://vscode-remote/<authority>/<path>
// ?windowId=_blank` (controller/src/kubecoder_controller/store.py,
// worker/internal/capability/codetunnel.go).
export const REMOTE_URI_SCHEME = 'vscode-remote';
const DEEP_LINK_PREFIX = 'vscode://' + REMOTE_URI_SCHEME + '/';

// A remote folder as `vscode.openFolder` takes it. The authority names the transport and the
// machine; the path is the launch folder — or the single `.code-workspace` file the worker found
// sitting in it, which is an in-pod scan no client can reproduce.
export interface RemoteTarget {
  authority: string;
  path: string;
}

// The deep link the controller's `307` points at, rewritten into the URI a client opens with.
//
// Two things happen here and nothing else: the `vscode://vscode-remote/` handler prefix becomes
// the `vscode-remote://` scheme, and the query goes. That query is `windowId=_blank`, which forces
// a NEW window — which is why following the redirect could only ever serve the new-window half of
// each pair. Which window the folder lands in is the caller's `forceNewWindow` instead.
//
// The deep link's path is deliberately RELATIVE (`work/<project>`), so splitting on the first `/`
// past the authority is what restores its leading slash. Anything not in that shape is not one of
// the two links and there is nothing to open.
export function remoteTarget(deepLink: string): RemoteTarget | undefined {
  if (!deepLink.startsWith(DEEP_LINK_PREFIX)) {
    return undefined;
  }
  const rest = deepLink.slice(DEEP_LINK_PREFIX.length).split(/[?#]/, 1)[0];
  const cut = rest.indexOf('/');
  if (cut <= 0) {
    return undefined;
  }
  return { authority: rest.slice(0, cut), path: rest.slice(cut) };
}

// The authority prefixes VS Code builds a remote window's URIs on. `ssh-remote+` carries the deep
// link's own `ubuntu@<host>` (`ubuntu` is a worker constant,
// worker/internal/capability/sshd.go); `tunnel+` carries the controller-minted tunnel name, which
// is on no surface-① field.
const SSH_AUTHORITY_PREFIX = 'ssh-remote+';
const TUNNEL_AUTHORITY_PREFIX = 'tunnel+';

export interface WindowAuthority {
  transport: OpenTransport;
  authority: string;
}

// This window's own authority, classified — `workspace.workspaceFolders[0].uri.authority`, not
// `vscode.env.remoteName`: `remoteName` carries the remote's KIND (`ssh-remote`, `tunnel`) and
// names no environment, so a marker keyed on it lands on the wrong row of any fleet with two
// environments open.
//
// Undefined is a window attached to neither transport, which includes one with no folder open at
// all. That is the right answer rather than a fallback.
export function windowAuthority(authority: string | undefined): WindowAuthority | undefined {
  if (authority === undefined || authority === '') {
    return undefined;
  }
  if (authority.startsWith(SSH_AUTHORITY_PREFIX)) {
    return { transport: 'ssh', authority };
  }
  if (authority.startsWith(TUNNEL_AUTHORITY_PREFIX)) {
    return { transport: 'tunnel', authority };
  }
  return undefined;
}

// The host an `ssh-remote+` authority names. The user is dropped — the deep link's is a worker
// constant and an operator's own `Host` stanza may name another — and DNS is case-insensitive, so
// the compare runs in lower case, which an IP address is already in.
function sshAuthorityHost(authority: string): string {
  const rest = authority.slice(SSH_AUTHORITY_PREFIX.length);
  const at = rest.lastIndexOf('@');
  return (at === -1 ? rest : rest.slice(at + 1)).toLowerCase();
}

// The environment an `ssh-remote+` window is attached to. `endpoints.host` is on surface ①, so
// this needs nothing the snapshot does not already carry. An environment without one is no match.
export function sshAttachment(authority: string, environments: Environment[]): string | undefined {
  const host = sshAuthorityHost(authority);
  const found = environments.find((env) => env.endpoints.host?.toLowerCase() === host);
  return found === undefined ? undefined : found.envId;
}

// The environments a `tunnel+` window could be attached to. The tunnel's authority is on no
// surface-① field, so a candidate is resolved through the same `307`-`Location` read the open
// buttons perform — and only an ACTIVE tunnel has one to read.
export function tunnelCandidates(environments: Environment[]): string[] {
  return environments
    .filter((env) => env.capabilities.codeTunnel.state === 'active')
    .map((env) => env.envId);
}
