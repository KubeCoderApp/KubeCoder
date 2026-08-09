'use strict';

// vscode-free, quiet-failure HTTP read of the worker's unauthenticated localhost
// surface GET http://127.0.0.1:44556/local/sessions (D071). It uses Node's
// built-in http module only (no global fetch assumption) and returns the parsed
// SessionView array, or [] on EVERY failure mode — connection refused, timeout,
// non-200 status, invalid/non-JSON body, non-object body, non-array sessions.
// It NEVER rejects/throws (EX-08).
//
// An ABSENT `sessions` key is not a failure mode: the worker's empty body on this
// surface is a bare `{}`, because Go's `omitempty` drops a zero-length slice. That
// case is an empty list and settles [] with no warning.
//
// The promise settles exactly once: a single-settle guard makes any second event
// (e.g. a late 'error' emitted by the timeout-driven socket destroy) a harmless
// no-op rather than a double-resolve or unhandled exception. On every terminal
// path the request listeners are removed and the request/socket destroyed so no
// late callback runs and `node --test` exits cleanly.

const http = require('node:http');

const DEFAULT_TIMEOUT_MS = 1500;

// The localhost surface carries NO bearer token by design — the 127.0.0.1 bind is
// the security boundary (D071). The extension must never send a token.
function fetchSessions(options) {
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
    function cleanup() {
      req.removeListener('response', onResponse);
      req.removeListener('timeout', onTimeout);
      req.destroy();
    }

    function settle(value, reason) {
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

    function onResponse(res) {
      if (res.statusCode !== 200) {
        // Drain so the socket can be reused/closed, then settle empty.
        res.resume();
        settle([], 'non-200 status ' + res.statusCode);
        return;
      }
      res.setEncoding('utf8');
      let body = '';
      res.on('data', (chunk) => {
        body += chunk;
      });
      res.on('end', () => {
        let parsed;
        try {
          parsed = JSON.parse(body);
        } catch (err) {
          settle([], 'invalid JSON body');
          return;
        }
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          settle([], 'body is not a JSON object');
          return;
        }
        if (parsed.sessions === undefined) {
          settle([]);
          return;
        }
        if (!Array.isArray(parsed.sessions)) {
          settle([], 'non-array sessions field');
          return;
        }
        settle(parsed.sessions);
      });
      res.on('error', () => {
        settle([], 'response stream error');
      });
    }

    function onError(err) {
      settle([], 'request error: ' + (err && err.message ? err.message : err));
    }

    function onTimeout() {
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

module.exports = { fetchSessions };
