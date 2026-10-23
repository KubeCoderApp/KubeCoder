// This extension's own client for the controller's REST surface ① — the one surface a desktop
// VS Code can reach. It is deliberately NOT shared with the in-pod extension
// (vscode-extension/lib/controller.ts): that client reads its configuration off the pod's
// environment variables and its stream reader carries the worker's loopback channel, neither of
// which exists on an operator's laptop, and there is no npm workspace to share a package through.
//
// The credential is a named client's (D224): opaque, unrestricted on every operator route, and
// presented as `Authorization: Bearer`. Its value never leaves that header — not in a log line,
// a message, a failure reason or a report.
//
// Node's built-in http/https only, over the origin's scheme — no global `fetch` assumption and no
// runtime dependency (the vsix ships the compiled tree and nothing else).
//
// Every call RESOLVES (it never rejects), to one of four shapes, so a caller can tell a decoded
// body, a refused credential, a controller answer and a transport failure apart:
//
//   { outcome: 'ok',              body }                    2xx, JSON-decoded, verbatim
//   { outcome: 'unauthenticated' }                          401 — the credential was refused
//   { outcome: 'problem', status, type, problem }           an RFC 9457 problem+json answer
//   { outcome: 'failed',  reason }                          a named transport/decode cause
//
// The fleet stream's dial settles on the same four shapes, decided on its response headers: a
// stream that opened is `ok` and carries the live connection.
//
// `unauthenticated` is its own arm rather than a problem the caller status-matches, because the
// panel's first-run state hangs off it and a 401 raised by anything between here and the
// controller carries no problem document to match on. Every other non-2xx hands back the stable
// `type` slug and the whole document, and decides nothing about what they mean: the caller
// discriminates on the slug, never on the status code, since several of the controller's slugs
// are 409s.
//
// Nothing here logs. Every outcome is returned for the caller to surface.

import * as http from 'node:http';
import * as https from 'node:https';

import type {
  CapacityView,
  ClientEnrollmentStatus,
  ClientEnrollmentTicket,
  CreateEnvironmentRequest,
  EnrollClientRequest,
  Environment,
  EnvironmentListResponse,
  ListResponse_RepoItem_,
  ListResponse_ScoredRepoItem_,
  Problem,
  RenameEnvironmentRequest,
  SessionCwdsResponse,
  SessionOpResult,
  SessionStartRequest,
  Timer,
  TunnelStatus,
} from '../contracts/contracts';
import { createSseReader } from './sse';
import type { SseFrame } from './sse';

// `kc`'s controller client applies one 10s timeout to every verb; this one follows it.
const DEFAULT_TIMEOUT_MS = 10000;

// What a call needs to reach surface ① as this machine: an origin and the credential. Not a wire
// shape — it is the setting and the secret, projected.
export interface ControllerConfig {
  baseUrl: string;
  credential: string;
}

// What a request is ADDRESSED with. Every operator-guarded route takes a whole `ControllerConfig`;
// the two enrollment routes take the origin alone, because a machine asking to be enrolled holds
// no credential to present. The bearer header rides on the credential's presence, so a target
// without one reaches the controller unauthenticated rather than with an empty bearer.
type RequestTarget = { baseUrl: string; credential?: string };

export interface ControllerConfigured {
  outcome: 'ok';
  config: ControllerConfig;
}

export interface ControllerUnconfigured {
  outcome: 'unconfigured';
  missing: string[];
  reason: string;
}

export type ControllerConfigRead = ControllerConfigured | ControllerUnconfigured;

// The four call shapes. `body` and `problem` are REQUIRED members, which is what keeps this
// union and ControllerConfigRead — which share the `ok` member name and nothing else — from
// being assignable to one another.
export interface ControllerOk<T> {
  outcome: 'ok';
  body: T;
}

export interface ControllerUnauthenticated {
  outcome: 'unauthenticated';
}

export interface ControllerProblem {
  outcome: 'problem';
  status: number;
  type: string;
  problem: Problem;
}

export interface ControllerFailed {
  outcome: 'failed';
  reason: string;
}

export type ControllerOutcome<T> =
  | ControllerOk<T>
  | ControllerUnauthenticated
  | ControllerProblem
  | ControllerFailed;

// The non-ok outcomes, which is what a caller rendering a failure cause is handed.
export type ControllerRefusal = ControllerUnauthenticated | ControllerProblem | ControllerFailed;

export interface ControllerCallOptions {
  timeoutMs?: number;
}

// The origin as a call may use it, or undefined when the setting holds nothing usable. Unlike
// the in-pod client — handed a controller-composed origin, which it concatenates raw — this one
// reads a value an operator typed into a settings box, so a trailing slash (which would reach
// the controller as `//environments`) and surrounding whitespace are taken off here. Nothing else
// is inferred: no scheme is added and no host is guessed.
function normalizeBaseUrl(baseUrl: string | undefined): string | undefined {
  if (typeof baseUrl !== 'string') {
    return undefined;
  }
  const trimmed = baseUrl.trim().replace(/\/+$/, '');
  return trimmed === '' ? undefined : trimmed;
}

// readControllerConfig projects the controller-URL setting and the held credential into the two
// values a call needs, or reports which of them this machine is missing. A missing one is not a
// request failure — it is a state in which no request can be made. The report names what is
// absent and never a value: the credential is reported by role, never echoed.
export function readControllerConfig(
  baseUrl: string | undefined,
  credential: string | undefined
): ControllerConfigRead {
  const origin = normalizeBaseUrl(baseUrl);

  if (origin === undefined || !isPresent(credential)) {
    const missing: string[] = [];
    if (origin === undefined) {
      missing.push(NO_CONTROLLER_URL);
    }
    if (!isPresent(credential)) {
      missing.push('this machine holds no credential');
    }
    return {
      outcome: 'unconfigured',
      missing,
      reason: missing.join(', '),
    };
  }
  return { outcome: 'ok', config: { baseUrl: origin, credential } };
}

function isPresent(value: string | undefined): value is string {
  return typeof value === 'string' && value.trim() !== '';
}

const NO_CONTROLLER_URL = 'no controller URL is configured';

// The origin alone, which is the whole of what the two enrollment routes need: they are what a
// machine holding NO credential calls, so readControllerConfig's second half cannot apply to them
// and would report the very absence the flow exists to end.
export type ControllerOriginRead =
  | { outcome: 'ok'; baseUrl: string }
  | { outcome: 'unconfigured'; reason: string };

// The manual's prefix on the controller's own origin: one pod, whose ingress routes /help/ to the
// manual sidecar and everything else to the controller (controller/ingress/nginx.conf, D158/D159;
// test/publish.test.ts holds the two ends together). So the help verb composes its URL off the
// controller setting and needs none of its own — the manual follows whichever controller a window
// is pointed at.
export const HELP_PATH = '/help/';

export function readControllerOrigin(baseUrl: string | undefined): ControllerOriginRead {
  const origin = normalizeBaseUrl(baseUrl);
  return origin === undefined
    ? { outcome: 'unconfigured', reason: NO_CONTROLLER_URL }
    : { outcome: 'ok', baseUrl: origin };
}

// Turn a status + raw body into one of the four outcomes.
//
// The 401 arm is taken BEFORE the body is looked at: a refused credential is the same state
// whether the controller answered with its `unauthenticated` problem document or an intermediary
// answered with an HTML page.
//
// Below it, a non-2xx is a problem only when it decodes to a document carrying a `type` slug —
// that slug is what the caller branches on, so a non-2xx without one is a failure, not a problem
// the caller could discriminate.
//
// The two shape checks are the parse boundary: a decoded body is whatever the socket delivered,
// so the declared wire types are reached only past them.
function decodeResponse<T>(status: number, text: string): ControllerOutcome<T> {
  if (status === 401) {
    return { outcome: 'unauthenticated' };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with an undecodable body' };
  }
  if (status >= 200 && status < 300) {
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return { outcome: 'failed', reason: 'HTTP ' + status + ' with a non-object body' };
    }
    return { outcome: 'ok', body: parsed as T };
  }
  const type = typeof parsed === 'object' && parsed !== null ? (parsed as Problem).type : undefined;
  if (typeof type !== 'string') {
    return { outcome: 'failed', reason: 'HTTP ' + status + ' with no problem type' };
  }
  return { outcome: 'problem', status, type, problem: parsed as Problem };
}

function failureReason(err: unknown): string {
  return 'request error: ' + String(err instanceof Error && err.message ? err.message : err);
}

// The named cause a refusal is reported with, for the one surface that reports one: an action
// the operator themselves took (R31 leaves that feedback in place). A problem is reported by its
// authored title, falling back to the slug when the document carries none.
export function failureCause(refusal: ControllerRefusal): string {
  if (refusal.outcome === 'unauthenticated') {
    return 'the controller refused this credential';
  }
  if (refusal.outcome === 'problem') {
    const problem = refusal.problem;
    const title =
      typeof problem.title === 'string' && problem.title !== '' ? problem.title : refusal.type;
    if (typeof problem.detail === 'string' && problem.detail !== '') {
      return title + ' — ' + problem.detail;
    }
    return title;
  }
  return refusal.reason;
}

// Build the ClientRequest. Node parses the origin, checks the scheme against the module dialling
// it and validates every header value here, and THROWS on any of them — so this is the one part
// of a call that can fail synchronously.
function openRequest(
  config: RequestTarget,
  method: string,
  path: string,
  bodyText: string | null,
  accept = 'application/json'
): http.ClientRequest {
  const target = new URL(config.baseUrl + path);

  const headers: http.OutgoingHttpHeaders = { accept };
  if (config.credential !== undefined) {
    headers.authorization = 'Bearer ' + config.credential;
  }
  if (bodyText !== null) {
    headers['content-type'] = 'application/json';
    headers['content-length'] = Buffer.byteLength(bodyText);
  }
  return target.protocol === 'https:'
    ? https.request(target, { method, headers })
    : http.request(target, { method, headers });
}

// How one answer becomes an outcome. Every route but the two `open` redirects decodes its BODY;
// those two decode a header instead, which is what keeps the `307` from being followed.
type Decoder<T> = (
  status: number,
  headers: http.IncomingHttpHeaders,
  text: string
) => ControllerOutcome<T>;

// One JSON request against surface ①: the ordinary shape, body-decoded.
function sendRequest<T>(
  config: RequestTarget,
  method: string,
  path: string,
  payload: unknown,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<T>> {
  return send<T>(
    config,
    method,
    path,
    payload,
    (status, _headers, text) => decodeResponse<T>(status, text),
    options
  );
}

// One request against surface ①. The promise settles exactly once: a single-settle guard makes
// any second event (e.g. the late 'error' emitted by the timeout-driven socket destroy) a
// harmless no-op, and on every terminal path the listeners are removed and the socket destroyed
// so no late callback runs and `node --test` exits cleanly.
function send<T>(
  config: RequestTarget,
  method: string,
  path: string,
  payload: unknown,
  decode: Decoder<T>,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<T>> {
  const timeoutMs =
    options && typeof options.timeoutMs === 'number' ? options.timeoutMs : DEFAULT_TIMEOUT_MS;
  const bodyText = payload === null ? null : JSON.stringify(payload);

  // Catching the construction throw is what makes the never-rejects contract above hold: past
  // this point the executor registers listeners, writes the body and ends the request, and it
  // binds no `reject`.
  let req: http.ClientRequest;
  try {
    req = openRequest(config, method, path, bodyText);
  } catch (err) {
    return Promise.resolve({ outcome: 'failed', reason: failureReason(err) });
  }

  return new Promise((resolve) => {
    let settled = false;

    // The 'error' listener stays attached deliberately: destroying the request can emit a late
    // 'error', and an http.ClientRequest with no 'error' listener throws it as an unhandled
    // exception. The single-settle guard makes it a no-op.
    function cleanup(): void {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(value: ControllerOutcome<T>): void {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      resolve(value);
    }

    function onResponse(res: http.IncomingMessage): void {
      // `statusCode` is optional on IncomingMessage because the same class carries server-side
      // requests; Node has always set it by the time a client request emits 'response'.
      const status = res.statusCode as number;
      res.setEncoding('utf8');
      let text = '';
      res.on('data', (chunk: string) => {
        text += chunk;
      });
      res.on('end', () => {
        settle(decode(status, res.headers, text));
      });
      res.on('error', () => {
        settle({ outcome: 'failed', reason: 'response stream error' });
      });
    }

    function onError(err: unknown): void {
      settle({ outcome: 'failed', reason: failureReason(err) });
    }

    function onTimeout(): void {
      settle({ outcome: 'failed', reason: 'timeout after ' + timeoutMs + 'ms' });
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(timeoutMs, onTimeout);

    if (bodyText !== null) {
      req.write(bodyText);
    }
    req.end();
  });
}

// The fleet, as an operator-guarded route: a named client's credential authorizes it and an
// env-scoped one does not. Its envelope is the fleet's own, not the generic one the repo routes
// answer: `unprojectable` names the environments the controller could not project this time, and
// they are present, not gone. Both fields are optional on the wire, so a caller reads them as
// such — the declaration is not a parse check.
export function listEnvironments(
  config: ControllerConfig,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<EnvironmentListResponse>> {
  return sendRequest<EnvironmentListResponse>(config, 'GET', '/environments', null, options);
}

// The controller's own MRU: the last repos an environment was created for. It seeds the create
// picker before the operator has typed anything, and carries `repo`/`namespace`/`name` only.
export function listRecentRepos(
  config: ControllerConfig,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<ListResponse_RepoItem_>> {
  return sendRequest<ListResponse_RepoItem_>(config, 'GET', '/repos/recent', null, options);
}

// The controller's fuzzy match over the whitelisted namespaces (D076). The query is the
// operator's raw text — the one value this client puts on the wire that is not drawn from a
// contract-shaped id, so it is percent-encoded into the query string.
export function searchRepos(
  config: ControllerConfig,
  query: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<ListResponse_ScoredRepoItem_>> {
  return sendRequest<ListResponse_ScoredRepoItem_>(
    config,
    'GET',
    '/repos?q=' + encodeURIComponent(query),
    null,
    options
  );
}

// Create an environment. The desktop sends the GitHub reference alone (D027, D038): the profile,
// the branch, the services, the ports and the memory all come from the repo's own manifest, read
// during bring-up and never sent over this surface. Validated synchronously and executed
// asynchronously, so the `202` carries a `provisioning` env and the pod does not exist yet — the
// environment reaches the panel on the stream, like every other move (R6).
export function createEnvironment(
  config: ControllerConfig,
  repo: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  const request: CreateEnvironmentRequest = { repo };
  return sendRequest<Environment>(config, 'POST', '/environments', request, options);
}

// The lifecycle and management verbs an environment row carries (R16). Every one of them takes
// the env-id in the path as it stands — env-ids are DNS-label-safe (D027) — and answers with the
// updated `Environment`; what a refusal MEANS is the caller's, read off the problem document's
// slug.
//
// There is no retry route and this client does not invent one: an errored env is recovered with
// `/start` (api/controller-api.md), which is what the row's Retry button posts.
export function startEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/start',
    null,
    options
  );
}

export function stopEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/stop',
    null,
    options
  );
}

// The zero-grace escape hatch: identical to stop, except the pod goes immediately and from any
// state.
export function killEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/kill',
    null,
    options
  );
}

// The one verb that applies a `.kubecoder/config.yaml` edit. It validates before it stops, so a
// manifest the controller refuses comes back as a `422` with the running env untouched.
export function restartEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/restart',
    null,
    options
  );
}

// Re-provision under the same env-id. Refused with `409 conflict` on every status but `stopped`,
// `error` included.
export function resetEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/reset',
    null,
    options
  );
}

export function deleteEnvironment(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  return sendRequest<Environment>(
    config,
    'DELETE',
    '/environments/' + envId,
    null,
    options
  );
}

// Set or clear the display name (D112). The name crosses as the operator typed it: the trim, the
// 64-character ceiling, the printability rule and the uniqueness check are all the controller's,
// and this client reimplements none of them — an empty or whitespace-only value is the contract's
// own way to clear the name.
export function renameEnvironment(
  config: ControllerConfig,
  envId: string,
  name: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Environment>> {
  const request: RenameEnvironmentRequest = { name };
  return sendRequest<Environment>(
    config,
    'POST',
    '/environments/' + envId + '/rename',
    request,
    options
  );
}

// The launch-cwd candidates the create-session picker is built from (D104). Each entry is already
// the `/work`-relative D087 display form, so a caller renders one verbatim and posts it back the
// same way.
export function listSessionCwds(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<SessionCwdsResponse>> {
  return sendRequest<SessionCwdsResponse>(
    config,
    'GET',
    '/environments/' + envId + '/sessions/cwds',
    null,
    options
  );
}

// Start a session. The body is OPTIONAL and its absence is the contract's own cwd-less start — the
// worker launches in the environment's configured cwd — so an unchosen folder sends no body rather
// than an empty one or a null `cwd`.
//
// The answer is optimistic (D157): `sessionId` is typically empty and converges moments later, so
// `name` is the usable handle and nothing here waits for the id.
export function startSession(
  config: ControllerConfig,
  envId: string,
  cwd: string | undefined,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<SessionOpResult>> {
  const request: SessionStartRequest | null = cwd === undefined ? null : { cwd };
  return sendRequest<SessionOpResult>(
    config,
    'POST',
    '/environments/' + envId + '/sessions',
    request,
    options
  );
}

// The decoder for a route whose success is a `204` with no body. A body-decoding route would read
// the empty answer as an undecodable one, so this is what tells the two apart: any 2xx is done,
// and everything else decodes as any other route's answer.
function decodeNoContent(
  status: number,
  _headers: http.IncomingHttpHeaders,
  text: string
): ControllerOutcome<void> {
  if (status >= 200 && status < 300) {
    return { outcome: 'ok', body: undefined };
  }
  return decodeResponse<void>(status, text);
}

// The end of a session — `204`, no body, idempotent, and kind-agnostic.
//
// The name goes into the path as it stands. Session names are ALLOCATED by the worker out of the
// one `claude`, `claude-2`, … space (worker/internal/session/authority.go), so there is nothing in
// one to encode — the same reason an env-id crosses verbatim.
export function stopSession(
  config: ControllerConfig,
  envId: string,
  name: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<void>> {
  return send<void>(
    config,
    'DELETE',
    '/environments/' + envId + '/sessions/' + name,
    null,
    decodeNoContent,
    options
  );
}

// A timer's two operator routes, the timer row's verbs. A timer id is opaque rather than drawn from
// a safe alphabet, so it is percent-encoded into the path.
//
// Run now answers `202` with the timer, its `running` set — the row moves when the timer's frame
// lands, like every other move — and `409 conflict` while a run is in flight.
export function runTimer(
  config: ControllerConfig,
  timerId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<Timer>> {
  return sendRequest<Timer>(
    config,
    'POST',
    '/timers/' + encodeURIComponent(timerId) + '/run',
    null,
    options
  );
}

// `204`, no body.
export function deleteTimer(
  config: ControllerConfig,
  timerId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<void>> {
  return send<void>(
    config,
    'DELETE',
    '/timers/' + encodeURIComponent(timerId),
    null,
    decodeNoContent,
    options
  );
}

// The node's capacity view — the whole model of the panel pinned to the bottom of the container
// (R9). Read-only, and operator-guarded like the fleet.
export function readCapacity(
  config: ControllerConfig,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<CapacityView>> {
  return sendRequest<CapacityView>(config, 'GET', '/capacity', null, options);
}

// The code tunnel's two authenticated routes, which the tunnel open buttons run BEFORE they read
// the redirect below (R20). The start is a POST with no body and both answer the same tunnel
// status, so `state` is the whole answer either way; the device-login fields ride on it only while
// it is `login_required`.
//
// Both sit behind the worker-proxied family's shared gate, so an environment that is not `running`
// is refused `409 conflict` and a deployment that composes no tunnel `409 capability-unavailable`
// — two different slugs on the same status, which is why nothing here reads a status code.
export function startTunnel(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<TunnelStatus>> {
  return sendRequest<TunnelStatus>(
    config,
    'POST',
    '/environments/' + envId + '/tunnel',
    null,
    options
  );
}

export function readTunnelStatus(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<TunnelStatus>> {
  return sendRequest<TunnelStatus>(
    config,
    'GET',
    '/environments/' + envId + '/tunnel',
    null,
    options
  );
}

// A press against a transport that is not up. Both `open` routes answer a BARE 404 with no body,
// deliberately indistinguishable from an unknown environment (controller/src/kubecoder_controller/
// app.py), so the cause names both readings rather than picking one.
const NO_OPEN_LINK =
  'the controller offers no link for it — the transport is not up, or the environment is gone';

// The redirect, read rather than followed. The whole answer is one header: a `307` carries the
// worker's own deep link in `Location`, and nothing else on the response matters.
function decodeOpenRedirect(
  status: number,
  headers: http.IncomingHttpHeaders,
  text: string
): ControllerOutcome<string> {
  if (status === 307) {
    const location = headers.location;
    return typeof location === 'string' && location !== ''
      ? { outcome: 'ok', body: location }
      : { outcome: 'failed', reason: 'the controller redirected to nowhere' };
  }
  if (status === 404) {
    return { outcome: 'failed', reason: NO_OPEN_LINK };
  }
  // Every other answer decodes as any other route's does — a `401` reaches the credential state
  // through the same arm a refused fetch does — except that a 2xx here is not the deep link the
  // caller asked for.
  const outcome = decodeResponse<never>(status, text);
  return outcome.outcome === 'ok'
    ? { outcome: 'failed', reason: 'HTTP ' + status + ' carries no deep link' }
    : outcome;
}

// The two open routes (R40). Both are UNAUTHENTICATED and both answer `307` with the WORKER's own
// deep link in `Location` — the only source that is right in every case. The authority carries a
// worker constant and a controller-minted tunnel name, and the path names the single
// `.code-workspace` file in the project root where there is one, which is an in-pod scan no
// client can reproduce; nothing here composes either locally.
//
// Node follows no redirect on its own, which is what makes reading the `Location` the whole call:
// the deep link carries `windowId=_blank`, so following it could only ever open a NEW window.
export function readSshOpenLink(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<string>> {
  return send<string>(
    config,
    'GET',
    '/environments/' + envId + '/ssh/open',
    null,
    decodeOpenRedirect,
    options
  );
}

export function readTunnelOpenLink(
  config: ControllerConfig,
  envId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<string>> {
  return send<string>(
    config,
    'GET',
    '/environments/' + envId + '/tunnel/open',
    null,
    decodeOpenRedirect,
    options
  );
}

// The two enrollment routes (R35), and the only calls this client makes with NO bearer: they are
// what a machine holding no credential has to reach, and the controller declares both open
// (api/controller-api.md). A credential is on the wire exactly once here — on the poll that
// collects an approval — and it goes straight into SecretStorage.
//
// Neither route is a resource lookup: the poll answers `200` for every request id, so an unknown
// one is `gone` rather than a `404`, and nothing here can probe which ids exist.
export function enrollClient(
  baseUrl: string,
  name: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<ClientEnrollmentTicket>> {
  const request: EnrollClientRequest = { name };
  return sendRequest<ClientEnrollmentTicket>(
    { baseUrl },
    'POST',
    '/clients/enrollments',
    request,
    options
  );
}

// The poll. `requestId` is the one secret guarding the handoff and it comes off the wire, so it is
// percent-encoded into the path rather than concatenated the way a contract-shaped id is.
export function readEnrollment(
  baseUrl: string,
  requestId: string,
  options?: ControllerCallOptions
): Promise<ControllerOutcome<ClientEnrollmentStatus>> {
  return sendRequest<ClientEnrollmentStatus>(
    { baseUrl },
    'GET',
    '/clients/enrollments/' + encodeURIComponent(requestId),
    null,
    options
  );
}

// The fleet stream's dial (R6): `GET /stream`, one connection held open for the life of the
// window. The response headers alone decide the outcome — a stream's body has not started when
// the answer is known — so a `401` on the dial reaches the same credential state a refused fetch
// does, through the same caller.
//
// `ok` carries the live connection: `closed` resolves when it ends, however it ends, and `close()`
// ends it. Each parsed frame is handed to `onFrame` as it arrives; what a frame MEANS is
// lib/fleet.ts's, and the reconnect policy is lib/stream.ts's.
export interface StreamHandle {
  closed: Promise<void>;
  close(): void;
}

// The stream's inactivity timeout. The controller writes a `: keepalive` comment every 20s
// (api/controller-api.md, `GET /stream`), so a connection that has delivered nothing for a whole
// minute is a half-open socket rather than a quiet fleet — the timeout is what turns it back into
// a reconnect instead of a panel that silently stops moving.
const STREAM_IDLE_TIMEOUT_MS = 60000;

export function connectFleetStream(
  config: ControllerConfig,
  onFrame: (frame: SseFrame) => void
): Promise<ControllerOutcome<StreamHandle>> {
  // As in sendRequest: building the request is the one part that throws synchronously, and
  // catching it here is what makes the never-rejects contract hold.
  let req: http.ClientRequest;
  try {
    req = openRequest(config, 'GET', '/stream', null, 'text/event-stream');
  } catch (err) {
    return Promise.resolve({ outcome: 'failed', reason: failureReason(err) });
  }

  return new Promise((resolve) => {
    // One parser per connection: its line buffer holds the tail of a frame split across chunks,
    // and a reconnect takes a new one.
    const push = createSseReader(onFrame);
    let settled = false;
    let ended = false;
    // Resolves the handle's `closed`. A Promise executor runs synchronously, so this is the real
    // resolve from the next statement on.
    let end: () => void = () => undefined;
    const closed = new Promise<void>((resolveClosed) => {
      end = resolveClosed;
    });

    // Ends the connection, once. The handlers below are guarded on `ended` rather than detached,
    // so data already buffered in the socket cannot deliver a frame after the caller closed. Both
    // 'error' listeners stay attached deliberately: destroying the request emits a late 'error',
    // and a ClientRequest with no listener for it throws that as an unhandled exception.
    function finish(): void {
      if (ended) {
        return;
      }
      ended = true;
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
      end();
    }

    function settle(outcome: ControllerOutcome<StreamHandle>): void {
      if (settled) {
        return;
      }
      settled = true;
      if (outcome.outcome !== 'ok') {
        finish();
      }
      resolve(outcome);
    }

    function onResponse(response: http.IncomingMessage): void {
      const status = response.statusCode as number;
      response.setEncoding('utf8');
      // Attached before the non-200 return: finish() destroys the socket under an in-flight
      // response, and an IncomingMessage with no 'error' listener throws that.
      response.on('error', onStreamError);

      if (status !== 200) {
        // Not a stream. The body is read to the end and decoded as any other answer, so a refusal
        // arrives on the arm it belongs on — the 401 the credential state hangs off, or the
        // problem document a caller reports.
        let text = '';
        response.on('data', (chunk: string) => {
          text += chunk;
        });
        response.on('end', () => {
          const outcome = decodeResponse<never>(status, text);
          settle(
            outcome.outcome === 'ok'
              ? { outcome: 'failed', reason: 'HTTP ' + status + ' is not a stream' }
              : outcome
          );
        });
        return;
      }

      response.on('data', (chunk: string) => {
        if (!ended) {
          push(chunk);
        }
      });
      response.on('end', () => {
        finish();
      });
      // The controller flushes the 200 and its headers before any frame, so this is the whole of
      // "connected" — there is no snapshot to wait for (R6).
      settle({ outcome: 'ok', body: { closed, close: finish } });
    }

    function onStreamError(): void {
      if (settled) {
        finish();
        return;
      }
      settle({ outcome: 'failed', reason: 'response stream error' });
    }

    function onError(err: unknown): void {
      if (settled) {
        finish();
        return;
      }
      settle({ outcome: 'failed', reason: failureReason(err) });
    }

    function onTimeout(): void {
      if (settled) {
        // An open stream that has gone quiet past the keepalive interval: end it, and let the
        // caller's reconnect open a fresh one.
        finish();
        return;
      }
      settle({ outcome: 'failed', reason: 'timeout after ' + STREAM_IDLE_TIMEOUT_MS + 'ms' });
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(STREAM_IDLE_TIMEOUT_MS, onTimeout);
    req.end();
  });
}
