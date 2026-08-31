package session

// ActivityRoutePath is the localhost route the turn-boundary hooks poke on every boundary of an
// interactive Claude session. Like ReportRoutePath it is a literal segment (distinct from the
// GET /local/sessions/{name} pattern; the methods differ) mounted ONLY on the localhost listener.
const ActivityRoutePath = "/local/sessions/activity"

// ActivityURL is the fixed loopback URL the turn-boundary hook curls and the handler serves. It
// points at the same unauthenticated localhost listener as ReportURL (127.0.0.1:44556), so the poke
// never leaves the pod, and lives beside it in package session so the hook renderer in package setup
// reads it without a new setup->localclient import edge.
const ActivityURL = "http://127.0.0.1:44556" + ActivityRoutePath
