// vscode-free, quiet-failure HTTP read of the worker's unauthenticated localhost
// surface GET http://127.0.0.1:44556/local/sessions (D071). It uses Node's
// built-in http module only (no global fetch assumption) and returns the parsed
// SessionView array, or [] on EVERY failure mode — connection refused, timeout,
// non-200 status, invalid/non-JSON body, non-object body, non-array sessions.
// It NEVER rejects/throws (EX-08).
//
// An ABSENT `sessions` key is not a failure mode: the worker's empty body on this
// surface is a bare `{}`, because Go's `omitempty` drops a zero-length slice. That
// case is an empty list and settles [] with no warning — and it is why the wire
// envelope's `sessions` is optional on the generated declaration.
//
// The promise settles exactly once: a single-settle guard makes any second event
// (e.g. a late 'error' emitted by the timeout-driven socket destroy) a harmless
// no-op rather than a double-resolve or unhandled exception. On every terminal
// path the request listeners are removed and the request/socket destroyed so no
// late callback runs and `node --test` exits cleanly.

import * as http from 'node:http';

import type { SessionListResponse, SessionView } from '../contracts/contracts';

const DEFAULT_TIMEOUT_MS = 1500;

// Where to dial and how long to wait — the extension's own call options, not a wire
// shape: nothing here is sent to or read from the surface.
export interface SessionFetchOptions {
  host?: string;
  port?: number;
  path?: string;
  timeoutMs?: number;
}

// The localhost surface carries NO bearer token by design — the 127.0.0.1 bind is
// the security boundary (D071). The extension must never send a token.
export function fetchSessions(options?: SessionFetchOptions): Promise<SessionView[]> {
  const host = (options && options.host) || '127.0.0.1';
  const port = (options && options.port) || 44556;
  const path = (options && options.path) || '/local/sessions';
  const timeoutMs =
    options && typeof options.timeoutMs === 'number'
      ? options.timeoutMs
      : DEFAULT_TIMEOUT_MS;

  return new Promise((resolve) => {
    let settled = false;

    const req = http.request({ host, port, path, method: 'GET' });

    // Tear down the response listener + the socket so the process exits cleanly.
    // The 'error' listener stays attached deliberately: destroying the request
    // can emit a late 'error' (e.g. the socket-close ECONNRESET after a
    // timeout-driven destroy), and an http.ClientRequest with no 'error' listener
    // throws it as an unhandled exception. Keeping onError attached — guarded by
    // the single-settle flag — makes that late error a harmless no-op instead.
    function cleanup(): void {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(value: SessionView[], reason?: string): void {
      if (settled) {
        return;
      }
      settled = true;
      if (reason) {
        console.warn('[kubecoder-session-restore] session read failed: ' + reason);
      }
      cleanup();
      resolve(value);
    }

    function onResponse(res: http.IncomingMessage): void {
      if (res.statusCode !== 200) {
        // Drain so the socket can be reused/closed, then settle empty.
        res.resume();
        settle([], 'non-200 status ' + res.statusCode);
        return;
      }
      res.setEncoding('utf8');
      let body = '';
      res.on('data', (chunk: string) => {
        body += chunk;
      });
      res.on('end', () => {
        let parsed: unknown;
        try {
          parsed = JSON.parse(body);
        } catch {
          settle([], 'invalid JSON body');
          return;
        }
        if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
          settle([], 'body is not a JSON object');
          return;
        }
        // The parse boundary: the declared envelope names what the surface sends, and
        // the two checks below are what a body is actually held to. Neither is
        // redundant — a decoded body is whatever the socket delivered, so a
        // `sessions` that is a string or a number reaches here and settles [] with a
        // named cause rather than being handed on as a list.
        const envelope = parsed as SessionListResponse;
        if (envelope.sessions === undefined) {
          settle([]);
          return;
        }
        if (!Array.isArray(envelope.sessions)) {
          settle([], 'non-array sessions field');
          return;
        }
        settle(envelope.sessions);
      });
      res.on('error', () => {
        settle([], 'response stream error');
      });
    }

    function onError(err: unknown): void {
      const message = err instanceof Error && err.message ? err.message : err;
      settle([], 'request error: ' + String(message));
    }

    function onTimeout(): void {
      // Destroying the request may emit a late 'error'; the single-settle guard
      // absorbs it.
      settle([], 'timeout after ' + timeoutMs + 'ms');
    }

    req.on('response', onResponse);
    req.on('error', onError);
    req.setTimeout(timeoutMs, onTimeout);

    req.end();
  });
}
