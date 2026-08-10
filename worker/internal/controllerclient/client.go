// Package controllerclient is the worker's outbound HTTP client to the controller's inbound REST
// API (surface ①). It serves the in-pod, operator- and agent-invoked `kc` introspection CLIs — `env
// sync` and `env rename` (D101), `catalog`, and `status` — never the long-lived worker server, which
// still originates no controller call (there is no worker->controller surface on the serve path;
// D002). It is deliberately SEPARATE from localclient (which is localhost-only and documents itself
// as the only caller) so the two surfaces — and their two distinct bearer tokens — never bleed
// together.
//
// The authenticated methods present the per-env SELF-ACTION token (KUBECODER_ENV_TOKEN) as the
// bearer; Catalog presents NO token (GET /catalog is an open route, D182). The client never touches
// the control token. It is stdlib-only (net/http + encoding/json) and decodes each response into a
// worker-LOCAL shape — SyncResult, CatalogView, Environment — none of which is in the worker codegen
// closure, so there is no internal/contracts change and the drift gate is unaffected.
package controllerclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

// SyncStatus is the wire-status classification the caller switches on to map exit codes. It folds
// the controller's responses into the five outcomes `env sync` cares about; the caller never sees a
// raw status code except through OtherStatus.HTTPStatus.
type SyncStatus int

const (
	// StatusOK is a 200: Result carries the decoded SyncResult.
	StatusOK SyncStatus = iota
	// StatusConflict is a 409 (BOTH the env-not-running `conflict` slug and the safe-sync
	// `restart-required` slug — treated identically for the exit code). RestartReason carries the
	// prose reason the restart-required problem body states (empty for env-not-running).
	StatusConflict
	// StatusForbidden is a 403 (cross-env / non-whitelisted self-action).
	StatusForbidden
	// StatusOther is any other non-2xx (401/404/422/500): HTTPStatus is preserved for the message.
	StatusOther
	// StatusTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	StatusTransport
)

// RenameStatus is the wire-status classification `env rename` switches on to map exit codes. It is
// DISTINCT from SyncStatus: rename folds BOTH 422 (invalid name) AND 409 (name-conflict / deleting)
// into one Refused outcome (both → exit 3), whereas Sync has only a 409 conflict and leaves 422 to
// the other-status path. The caller never sees a raw status code except through HTTPStatus.
type RenameStatus int

const (
	// RenameStatusOK is a 200: Name carries the controller's returned display name (string|null —
	// nil means the name was cleared).
	RenameStatusOK RenameStatus = iota
	// RenameStatusRefused folds 422 (invalid name) AND 409 (name-conflict / env-deleting) — both
	// map to exit 3. This is the deliberate divergence from Sync (which never folds 422).
	RenameStatusRefused
	// RenameStatusForbidden is a 403 (cross-env / non-whitelisted self-action).
	RenameStatusForbidden
	// RenameStatusOther is any other non-2xx (401/404/500): HTTPStatus is preserved for the message.
	RenameStatusOther
	// RenameStatusTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	RenameStatusTransport
)

// RenameResponse is the single typed classification Rename returns: the caller switches on Status
// and reads exactly the field that outcome populates.
type RenameResponse struct {
	Status RenameStatus
	// Name is the controller's returned display name, populated for RenameStatusOK. It is the poll
	// TARGET (nil → expect the file absent; non-nil → expect the file present with content *Name).
	Name *string
	// HTTPStatus is the raw status code, populated for RenameStatusOther (for the caller's message).
	HTTPStatus int
	// Err is the transport error, populated for RenameStatusTransport.
	Err error
}

// RepoSyncResult mirrors the controller's RepoSyncResult wire shape (worker-local, NOT a contract
// type). Post-slice-042 the wire carries a single outcome per repo: the repo path and its outcome
// (e.g. "cloned") — nothing else.
type RepoSyncResult struct {
	Path    string `json:"path"`
	Outcome string `json:"outcome"`
}

// SyncResult mirrors the controller's SyncResult wire shape (worker-local, NOT a contract type).
type SyncResult struct {
	Mode  string           `json:"mode"`
	Repos []RepoSyncResult `json:"repos"`
	// RestartReason is why a restart is needed, as the controller's own class-level prose (a
	// lowercase clause ending in "changed"); the wire type is string|null and a null decodes to "",
	// which is also what "nothing detected" means. It means DETECTED, not left-unapplied — a
	// full-sync returns it beside RestartPerformed.
	RestartReason    string `json:"restartReason"`
	RestartPerformed bool   `json:"restartPerformed"`
}

// SyncResponse is the single typed classification the client returns: the caller switches on Status
// and reads exactly the field that outcome populates.
type SyncResponse struct {
	Status SyncStatus
	// Result is the decoded SyncResult, populated for StatusOK.
	Result SyncResult
	// RestartReason is the prose reason a 409 restart-required problem body carries (empty for the
	// env-not-running conflict). Populated for StatusConflict, where its NON-EMPTINESS is what tells
	// the two 409 flavours apart — the controller sets the extension on the restart-required refusal
	// only, and both flavours share the same status code.
	RestartReason string
	// HTTPStatus is the raw status code, populated for StatusOther (for the caller's message).
	HTTPStatus int
	// Err is the transport error, populated for StatusTransport.
	Err error
}

// Client is the outbound surface-① client `env sync` depends on. It is an interface so the synccli
// decision logic fakes it (no real network in tests).
type Client interface {
	// Sync issues POST {baseURL}/environments/{envId}/sync with {"mode": mode} and the self-action
	// token as the bearer, returning the typed classification (it never returns an error — a
	// transport failure is folded into SyncResponse{Status: StatusTransport}).
	Sync(envId, mode string) SyncResponse
	// Rename issues POST {baseURL}/environments/{envId}/rename with {"name": name} and the
	// self-action token as the bearer, returning the typed classification (it never returns an error
	// — a transport failure is folded into RenameResponse{Status: RenameStatusTransport}).
	Rename(envId, name string) RenameResponse
}

// CatalogClient is the token-less catalog read `kc catalog` depends on. It is its OWN narrow
// interface (not folded into Client) so the catalog CLI fakes exactly one method and the existing
// Sync/Rename fakes are untouched. *HTTPClient satisfies it.
type CatalogClient interface {
	// Catalog issues GET {baseURL}/catalog with NO Authorization header (the route is open, D182),
	// returning the typed classification (it never returns an error — a transport failure is folded
	// into CatalogResponse{Status: CatalogTransport}).
	Catalog() CatalogResponse
}

// EnvReadClient is the authenticated env self-read `kc status` depends on (and `kc env describe`
// will, task 04). A narrow interface for the same reason as CatalogClient. *HTTPClient satisfies it.
type EnvReadClient interface {
	// SelfRead issues GET {baseURL}/environments/{envId} with the self-action token as the bearer —
	// the env self-reading its OWN snapshot (D184) — returning the typed classification (it never
	// returns an error — a transport failure is folded into EnvResponse{Status: EnvReadTransport}).
	SelfRead(envId string) EnvResponse
}

// CatalogStatus is the wire-status classification `kc catalog` switches on. GET /catalog always
// answers 200 by contract, so OK is the only expected outcome; the other two exist to fold a broken
// controller into a clean exit-1 rather than a panic.
type CatalogStatus int

const (
	// CatalogOK is a 200: View carries the decoded catalog.
	CatalogOK CatalogStatus = iota
	// CatalogOther is any non-2xx (or a malformed 200): HTTPStatus is preserved for the message.
	CatalogOther
	// CatalogTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	CatalogTransport
)

// CatalogPort is a worker-local decode of one catalog port (D084 type ∈ http|https|tcp|udp|tcp/udp).
type CatalogPort struct {
	Port int    `json:"port"`
	Type string `json:"type"`
}

// CatalogEntry is a worker-local decode of one service/toolchain: name, the operator-facing
// one-line description (D183; "" until the chart sets it), and its ports.
type CatalogEntry struct {
	Name        string        `json:"name"`
	Description string        `json:"description"`
	Ports       []CatalogPort `json:"ports"`
}

// CatalogView is the worker-local decode of GET /catalog (NOT a contracts type — the same
// worker-local-shape precedent as SyncResult). Its json tags double as `kc catalog --output=json`'s
// own render shape, which is deliberately the controller's catalog projection verbatim.
type CatalogView struct {
	Services   []CatalogEntry `json:"services"`
	Toolchains []CatalogEntry `json:"toolchains"`
	Secrets    []string       `json:"secrets"`
	Profiles   []string       `json:"profiles"`
}

// CatalogResponse is the single typed classification Catalog returns.
type CatalogResponse struct {
	Status CatalogStatus
	// View is the decoded catalog, populated for CatalogOK.
	View CatalogView
	// HTTPStatus is the raw status code, populated for CatalogOther (for the caller's message).
	HTTPStatus int
	// Err is the transport (or malformed-body) error, populated for CatalogTransport / CatalogOther.
	Err error
}

// EnvReadStatus is the wire-status classification the env self-read switches on. It distinguishes
// "reachable but not authenticated" (401/403) from "unreachable" (transport) — the split `kc status`
// must surface.
type EnvReadStatus int

const (
	// EnvReadOK is a 200: Env carries the decoded snapshot; the controller was reachable AND the
	// self-action token was accepted.
	EnvReadOK EnvReadStatus = iota
	// EnvReadUnauthenticated folds 401 (absent/garbage bearer) AND 403 (a token for a different env):
	// the controller is reachable but did not accept this env's token for its own read.
	EnvReadUnauthenticated
	// EnvReadOther is any other non-2xx (404/500) or a malformed 200: HTTPStatus is preserved.
	EnvReadOther
	// EnvReadTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	EnvReadTransport
)

// ExposedPort is the worker-local decode of one service exposed port. Its type is the D084 five-member
// enum (http|https|tcp|udp|tcp/udp); URL is empty (wire null) for the L4 types (tcp/udp), which are
// addressed as a bare host:port.
type ExposedPort struct {
	Port int    `json:"port"`
	Type string `json:"type"`
	URL  string `json:"url"`
}

// ServiceStatus is the worker-local decode of one composed sidecar service (D029): its name, lifecycle
// state, and the ports it opts into the env LoadBalancer Service (empty when it exposes none).
type ServiceStatus struct {
	Name         string        `json:"name"`
	State        string        `json:"state"`
	ExposedPorts []ExposedPort `json:"exposedPorts"`
}

// Port is the worker-local decode of one application port the repo exposes. Like ExposedPort its type
// is the D084 five-member enum and only http/https carry a URL.
type Port struct {
	Name string `json:"name"`
	Port int    `json:"port"`
	Type string `json:"type"`
	URL  string `json:"url"`
}

// Endpoints is the worker-local decode of the env's addressing block; `kc env describe` reads only the
// DNS name (the other members — loadBalancerIP — are not in its field set).
type Endpoints struct {
	DNSName string `json:"dnsName"`
}

// TunnelCapability, GithubCapability, SambaCapability, and Capabilities are the TOLERANT subset of the
// env capability block `kc env describe` renders: the GitHub grant level, the code-tunnel state/url,
// and whether the Samba /work sidecar is composed. `capabilities.claudeCode` is deliberately not
// decoded — it is not in the describe field set (slice.md §3 #2).
type TunnelCapability struct {
	State string `json:"state"`
	URL   string `json:"url"`
}

type GithubCapability struct {
	Level string `json:"level"`
}

type SambaCapability struct {
	Enabled bool `json:"enabled"`
}

type Capabilities struct {
	CodeTunnel TunnelCapability `json:"codeTunnel"`
	Github     GithubCapability `json:"github"`
	Samba      SambaCapability  `json:"samba"`
}

// Issue is the worker-local decode of one entry in the env's single error/warning channel (D165).
// An entry is pure prose with no machine-readable discriminator, so every `kc` surface renders the
// channel generically and NEVER branches on issue identity — the recovery-mode refusal arrives as
// one of these entries and is rendered, not parsed. `time` is deliberately not decoded: no kc
// surface prints it.
type Issue struct {
	Severity string `json:"severity"`
	Title    string `json:"title"`
	Detail   string `json:"detail"`
}

// Environment is the worker-local decode of the controller's Environment self-read (NOT a contracts
// type — the SyncResult precedent). It is a TOLERANT subset: only the fields the `kc` introspection
// commands render. `kc status` reads Name + Status + Mode + Issues; `kc env describe` additionally
// reads Services, Ports, Endpoints, Capabilities, and MemoryLimit. Adding fields leaves the
// name+status decode `kc status` depends on unchanged.
type Environment struct {
	// Name is the env's display name (string|null on the wire); nil when unset → callers fall back
	// to the env-id.
	Name   *string `json:"name"`
	Status string  `json:"status"`
	// Mode is the env's declared mode (D205), "normal" or "recovery". A recovery env's pod is the
	// constant floor, which is why an in-pod agent sees no services, no ports and `github: none`
	// whatever this env's config.yaml says; the Issues entry the controller derives from the mode
	// carries the refusal that put it there.
	Mode         string          `json:"mode"`
	Issues       []Issue         `json:"issues"`
	Services     []ServiceStatus `json:"services"`
	Ports        []Port          `json:"ports"`
	Endpoints    Endpoints       `json:"endpoints"`
	Capabilities Capabilities    `json:"capabilities"`
	// MemoryLimit is the dev container's memory limit read from the main-container YAML (D030),
	// e.g. "8Gi". There is deliberately no CPU limit (slice.md §3 #4).
	MemoryLimit string `json:"memoryLimit"`
}

// EnvResponse is the single typed classification SelfRead returns.
type EnvResponse struct {
	Status EnvReadStatus
	// Env is the decoded snapshot, populated for EnvReadOK.
	Env Environment
	// HTTPStatus is the raw status code, populated for EnvReadUnauthenticated / EnvReadOther.
	HTTPStatus int
	// Err is the transport (or malformed-body) error, populated for EnvReadTransport / EnvReadOther.
	Err error
}

// HTTPClient is the production Client over net/http against the controller's in-cluster base URL.
type HTTPClient struct {
	baseURL string
	token   string
	http    *http.Client
}

// New builds a production client pointed at the controller base URL, presenting the self-action
// token as the bearer. The 10s timeout mirrors localclient.
func New(baseURL, selfActionToken string) *HTTPClient {
	return &HTTPClient{
		baseURL: baseURL,
		token:   selfActionToken,
		http:    &http.Client{Timeout: 10 * time.Second},
	}
}

// syncRequest is the request body shape: the chosen sync mode, always sent explicitly.
type syncRequest struct {
	Mode string `json:"mode"`
}

// renameRequest is the EP-01 request body shape: the verbatim CLI argument (EP-01 owns
// trim/clear/validation — the worker passes it through).
type renameRequest struct {
	Name string `json:"name"`
}

// renameResult is the tolerant decode target for EP-01's 200 Environment — only `name` is read
// (string|null). It is WORKER-LOCAL (NOT a contract type), mirroring SyncResult being worker-local.
type renameResult struct {
	Name *string `json:"name"`
}

// problemBody is the tolerant decode target for a 409 problem document — only restartReason is
// read (absent => empty, the env-not-running flavour).
type problemBody struct {
	RestartReason string `json:"restartReason"`
}

func (c *HTTPClient) Sync(envId, mode string) SyncResponse {
	body, err := json.Marshal(syncRequest{Mode: mode})
	if err != nil {
		// Marshalling a fixed-shape struct cannot fail; treat any failure as transport.
		return SyncResponse{Status: StatusTransport, Err: err}
	}

	url := c.baseURL + "/environments/" + envId + "/sync"
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return SyncResponse{Status: StatusTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return SyncResponse{Status: StatusTransport, Err: err}
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusOK:
		var out SyncResult
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			// A malformed 200 body is genuinely exceptional — surface it as an other-status so the
			// caller prints a clear message and exits 1 (the status code is the only signal we have).
			return SyncResponse{Status: StatusOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode sync result: %w", err)}
		}
		return SyncResponse{Status: StatusOK, Result: out}
	case http.StatusConflict:
		var p problemBody
		// Decode tolerantly: the env-not-running conflict body omits restartReason (absent =>
		// empty), and a decode failure simply leaves RestartReason empty. Either way the status is
		// Conflict and the exit code is 3.
		_ = json.NewDecoder(resp.Body).Decode(&p)
		return SyncResponse{Status: StatusConflict, RestartReason: p.RestartReason}
	case http.StatusForbidden:
		return SyncResponse{Status: StatusForbidden}
	default:
		return SyncResponse{Status: StatusOther, HTTPStatus: resp.StatusCode}
	}
}

func (c *HTTPClient) Rename(envId, name string) RenameResponse {
	body, err := json.Marshal(renameRequest{Name: name})
	if err != nil {
		// Marshalling a fixed-shape struct cannot fail; treat any failure as transport.
		return RenameResponse{Status: RenameStatusTransport, Err: err}
	}

	url := c.baseURL + "/environments/" + envId + "/rename"
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return RenameResponse{Status: RenameStatusTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return RenameResponse{Status: RenameStatusTransport, Err: err}
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusOK:
		var out renameResult
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			// A malformed 200 body is genuinely exceptional — surface it as an other-status so the
			// caller prints a clear message and exits 1 (the status code is the only signal we have).
			return RenameResponse{Status: RenameStatusOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode rename result: %w", err)}
		}
		return RenameResponse{Status: RenameStatusOK, Name: out.Name}
	case http.StatusUnprocessableEntity, http.StatusConflict:
		// The two-case fold: 422 (invalid name) AND 409 (name-conflict / env-deleting) are BOTH a
		// refusal → exit 3. This is the deliberate divergence from Sync, which leaves 422 to the
		// other-status path (exit 1).
		return RenameResponse{Status: RenameStatusRefused, HTTPStatus: resp.StatusCode}
	case http.StatusForbidden:
		return RenameResponse{Status: RenameStatusForbidden}
	default:
		return RenameResponse{Status: RenameStatusOther, HTTPStatus: resp.StatusCode}
	}
}

// Catalog issues GET {baseURL}/catalog. It sets NO Authorization header — GET /catalog is an open
// route (D182), so the read works in a pod whose self-action token is unset; this is the deliberate
// divergence from Sync/Rename, which unconditionally present the bearer.
func (c *HTTPClient) Catalog() CatalogResponse {
	req, err := http.NewRequest(http.MethodGet, c.baseURL+"/catalog", nil)
	if err != nil {
		return CatalogResponse{Status: CatalogTransport, Err: err}
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return CatalogResponse{Status: CatalogTransport, Err: err}
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return CatalogResponse{Status: CatalogOther, HTTPStatus: resp.StatusCode}
	}
	var out CatalogView
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		// GET /catalog is contractually always 200, so a malformed body is genuinely exceptional —
		// surface it as an other-status so the caller prints a clear message and exits 1.
		return CatalogResponse{Status: CatalogOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode catalog: %w", err)}
	}
	return CatalogResponse{Status: CatalogOK, View: out}
}

// SelfRead issues GET {baseURL}/environments/{envId} with the self-action token as the bearer — an
// env reading its OWN snapshot (D184). A 200 proves the controller reachable AND the token accepted;
// 401/403 fold into EnvReadUnauthenticated (reachable, not authenticated); a dial failure into
// EnvReadTransport (unreachable).
func (c *HTTPClient) SelfRead(envId string) EnvResponse {
	req, err := http.NewRequest(http.MethodGet, c.baseURL+"/environments/"+envId, nil)
	if err != nil {
		return EnvResponse{Status: EnvReadTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)

	resp, err := c.http.Do(req)
	if err != nil {
		return EnvResponse{Status: EnvReadTransport, Err: err}
	}
	defer resp.Body.Close()

	switch resp.StatusCode {
	case http.StatusOK:
		var out Environment
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			return EnvResponse{Status: EnvReadOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode environment: %w", err)}
		}
		return EnvResponse{Status: EnvReadOK, Env: out}
	case http.StatusUnauthorized, http.StatusForbidden:
		return EnvResponse{Status: EnvReadUnauthenticated, HTTPStatus: resp.StatusCode}
	default:
		return EnvResponse{Status: EnvReadOther, HTTPStatus: resp.StatusCode}
	}
}
