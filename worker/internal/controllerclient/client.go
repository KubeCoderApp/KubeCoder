// Package controllerclient is the worker's outbound HTTP client to the controller's inbound REST
// API (surface ①). It serves the in-pod, operator- and agent-invoked `kc` CLIs — `env restart`, `env
// stop` and `env rename` (D101), `env check`, `env describe`, `catalog`, `status` and `timer` — never the long-lived
// worker server, which still originates no controller call (there is no worker->controller surface
// on the serve path; D002). It is deliberately SEPARATE from localclient (which is localhost-only and
// documents itself as the only caller) so the two surfaces — and their two distinct bearer tokens —
// never bleed together.
//
// The authenticated methods present the per-env SELF-ACTION token (KUBECODER_ENV_TOKEN) as the
// bearer; Catalog presents NO token (GET /catalog is an open route, D182). The client never touches
// the control token. It is stdlib-only and decodes each response into a worker-LOCAL shape —
// CatalogView, Environment, Timer, Problem — none of which is in the worker codegen closure, so there is
// no internal/contracts change and the drift gate is unaffected.
package controllerclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"mime"
	"net/http"
	"time"
)

// LifecycleStatus is the wire-status classification the two request-less lifecycle self-actions —
// `env restart` and `env stop` — and `env check` and the `kc timer` verbs switch on to map exit codes.
type LifecycleStatus int

const (
	// LifecycleOK is any 2xx. The controller accepted the action; the Environment body it answers
	// with is not decoded (see lifecycle).
	LifecycleOK LifecycleStatus = iota
	// LifecycleRefused is a 409 (`conflict` not-running / `admission-blocked`), a 422
	// (`validation-error`, whose detail IS the composition error) or a 503 that carried a problem
	// document (`secret-catalog-unavailable`) — the three refusals these verbs are contracted to
	// render. Problem carries the controller's own words.
	LifecycleRefused
	// LifecycleForbidden is a 403 (cross-env / non-whitelisted self-action).
	LifecycleForbidden
	// LifecycleUnavailable is a 503 that carried no problem document (see unavailable): nothing
	// considered the request, so it maps to exit 5 as a transport failure does, never to the exit 3
	// that says the env said no.
	LifecycleUnavailable
	// LifecycleOther is any other non-2xx (401/404/500): Problem is still populated when the answer
	// carried a problem document, and HTTPStatus is the fallback when it did not.
	LifecycleOther
	// LifecycleTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	LifecycleTransport
)

// LifecycleResponse is the single typed classification Restart and Stop return: the caller switches
// on Status and reads exactly the field that outcome populates.
type LifecycleResponse struct {
	Status LifecycleStatus
	// Problem is the RFC 9457 document the answer carried, decoded for EVERY non-2xx. Printing it is
	// the point of the two verbs (a 422's Detail is the full composition error the dev must fix from
	// inside their still-running pod).
	Problem Problem
	// HTTPStatus is the raw status code, populated for every non-2xx — the caller's fallback when the
	// answer carried no problem document at all.
	HTTPStatus int
	// Err is the transport error, populated for LifecycleTransport.
	Err error
}

// RenameStatus is the wire-status classification `env rename` switches on to map exit codes: it
// folds BOTH 422 (invalid name) AND 409 (name-conflict / deleting) into one Refused outcome (both →
// exit 3). The caller never sees a raw status code except through HTTPStatus.
type RenameStatus int

const (
	// RenameStatusOK is a 200: Name carries the controller's returned display name (string|null —
	// nil means the name was cleared).
	RenameStatusOK RenameStatus = iota
	// RenameStatusRefused folds 422 (invalid name) AND 409 (name-conflict / env-deleting) — both
	// map to exit 3.
	RenameStatusRefused
	// RenameStatusForbidden is a 403 (cross-env / non-whitelisted self-action).
	RenameStatusForbidden
	// RenameStatusUnavailable is a 503 that carried no problem document (see unavailable): it maps
	// to exit 5, the same code the transport failure it is a variant of maps to.
	RenameStatusUnavailable
	// RenameStatusOther is any other non-2xx (401/404/500): Problem carries the controller's own
	// words and HTTPStatus is the fallback for an answer that carried no problem document.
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
	// Problem is the RFC 9457 document the answer carried, decoded for EVERY non-2xx: the controller
	// has already told the refusals apart (an invalid name, a name in use, an env being deleted), so
	// the caller quotes it rather than guessing between them.
	Problem Problem
	// HTTPStatus is the raw status code, populated for every non-2xx — the caller's fallback when the
	// answer carried no problem document at all.
	HTTPStatus int
	// Err is the transport error, populated for RenameStatusTransport.
	Err error
}

// LifecycleClient is the pair of request-less self-actions `kc env restart` and `kc env stop` depend
// on. It is an interface so the lifecyclecli decision logic fakes it (no real network in tests).
type LifecycleClient interface {
	// Restart issues POST {baseURL}/environments/{envId}/restart with no body and the self-action
	// token as the bearer, returning the typed classification (it never returns an error — a
	// transport failure is folded into LifecycleResponse{Status: LifecycleTransport}).
	Restart(envId string) LifecycleResponse
	// Stop issues POST {baseURL}/environments/{envId}/stop the same way.
	Stop(envId string) LifecycleResponse
}

// RenameClient is the outbound surface-① client `env rename` depends on. It is an interface so the
// renamecli decision logic fakes it (no real network in tests).
type RenameClient interface {
	// Rename issues POST {baseURL}/environments/{envId}/rename with {"name": name} and the
	// self-action token as the bearer, returning the typed classification (it never returns an error
	// — a transport failure is folded into RenameResponse{Status: RenameStatusTransport}).
	Rename(envId, name string) RenameResponse
}

// CatalogClient is the token-less catalog read `kc catalog` depends on. It is its OWN narrow
// interface so the catalog CLI fakes exactly one method and the other CLIs' fakes are untouched.
// *HTTPClient satisfies it.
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
	// CatalogOther is any non-2xx (or a malformed 200): Problem carries the controller's own words
	// and HTTPStatus is the fallback for an answer that carried no problem document.
	CatalogOther
	// CatalogUnavailable is a 503 that carried no problem document (see unavailable). `kc catalog`
	// keeps its exit 1 — it has no 5 arm — and names the answer as unreachable rather than quoting
	// a status the controller never composed.
	CatalogUnavailable
	// CatalogTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	CatalogTransport
)

// CatalogPort is a worker-local decode of one catalog port (D084 type ∈ http|https|tcp|udp|tcp/udp).
type CatalogPort struct {
	Port int    `json:"port"`
	Type string `json:"type"`
}

// CatalogService is a worker-local decode of one catalog service: name, the operator-facing one-line
// description (D183; "" until the chart sets it), its ports, the memory ceiling its sidecar runs under,
// and whether that sidecar mounts the env's `/work` read-write. The controller sends MemoryLimit and
// MountWork on every service — a service container without a memory limit refuses controller startup
// (docs/api/controller-api.md, `GET /catalog`).
type CatalogService struct {
	Name        string        `json:"name"`
	Description string        `json:"description"`
	Ports       []CatalogPort `json:"ports"`
	MemoryLimit string        `json:"memoryLimit"`
	MountWork   bool          `json:"mountWork"`
}

// CatalogToolchain is a worker-local decode of one catalog toolchain: the name, description, ports and
// memory ceiling a service carries too, plus the home paths it already supplies, so a repo author can
// tell from the catalog what selecting the entry brings. The two sections decode into SEPARATE shapes
// rather than one shared entry because these json tags double as `--output=json`'s render shape and
// that shape is the controller's projection verbatim: a service carries no `homeOverlays`, and a
// toolchain no `mountWork`. MemoryLimit is always populated — a toolchain container without a memory
// limit refuses controller startup (docs/api/controller-api.md, `GET /catalog`).
type CatalogToolchain struct {
	Name         string        `json:"name"`
	Description  string        `json:"description"`
	Ports        []CatalogPort `json:"ports"`
	MemoryLimit  string        `json:"memoryLimit"`
	HomeOverlays []string      `json:"homeOverlays"`
}

// CatalogView is the worker-local decode of GET /catalog (NOT a contracts type). Its json tags
// double as `kc catalog --output=json`'s own render shape, which is deliberately the controller's
// catalog projection verbatim. DeploymentSecrets maps a catalog key to every variable each env's dev
// container receives it as; the controller sends every one of its keys in Secrets too.
type CatalogView struct {
	Services          []CatalogService    `json:"services"`
	Toolchains        []CatalogToolchain  `json:"toolchains"`
	Secrets           []string            `json:"secrets"`
	DeploymentSecrets map[string][]string `json:"deploymentSecrets"`
	Profiles          []string            `json:"profiles"`
}

// CatalogResponse is the single typed classification Catalog returns.
type CatalogResponse struct {
	Status CatalogStatus
	// View is the decoded catalog, populated for CatalogOK.
	View CatalogView
	// Problem is the RFC 9457 document the answer carried, decoded for every non-2xx.
	Problem Problem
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
	// EnvReadOther is any other non-2xx (404/500) or a malformed 200: Problem carries the
	// controller's own words and HTTPStatus is the fallback for an answer that carried no problem
	// document.
	EnvReadOther
	// EnvReadUnavailable is a 503 that carried no problem document (see unavailable). `kc status`
	// and `kc env describe` keep their exit 1 — neither has a 5 arm — and name the answer as
	// unreachable in their text.
	EnvReadUnavailable
	// EnvReadTransport is "no HTTP response" — the http.Client.Do error. Err carries it.
	EnvReadTransport
)

// ServiceStatus is the worker-local decode of one composed sidecar service (D029): its name, its
// lifecycle state and its container's last termination. The ports it publishes and its memory limit
// are NOT decoded here — they are compose-time facts `kc env describe` reads from the pod's own
// mounted env file, so the only things this carries beyond the join key are what the controller alone
// can know: the service's readiness, and how its container last stopped.
type ServiceStatus struct {
	Name  string `json:"name"`
	State string `json:"state"`
	// LastTermination is nil for a service whose container has not terminated.
	LastTermination *ServiceTermination `json:"lastTermination"`
}

// ServiceTermination is the pod's record of a service container's most recent termination. Each
// field is nil where the pod's status carries none. FinishedAt is the controller's RFC 3339 instant,
// kept as the string it arrived as.
type ServiceTermination struct {
	Reason     *string `json:"reason"`
	ExitCode   *int    `json:"exitCode"`
	FinishedAt *string `json:"finishedAt"`
}

// TunnelCapability, SshdCapability, CapacityExemptCapability and Capabilities are the TOLERANT subset
// of the env capability block `kc env describe` renders FROM THE SELF-READ: the code-tunnel's
// state/url, the SSH transport's state/url, and the capacity exemption. The first two are
// worker-reported lifecycle facts of the running pod, which is why the controller is their only
// source. The exemption is composed into nothing: the controller resolves it from the env's
// config.yaml as it stands now, which is the value its admission gate applies.
//
// The block's other three leaves — the GitHub grant level, fleet reach and whether the Samba /work
// sidecar is composed — are deliberately NOT decoded: they are compose-time facts `kc env describe`
// reads from the pod's own mounted env file, so a config edit still waiting on a restart cannot
// reach the rundown. Their absence here is what makes that structural rather than a convention.
type TunnelCapability struct {
	State string `json:"state"`
	URL   string `json:"url"`
}

// SshdCapability carries the worker-reported lifecycle state of the env's sshd and the controller's
// https `ssh/open` link, which the snapshot fills only while that state is `running`. The block's
// deployment-wide `enabled` switch is deliberately not decoded: a pod carrying no sshd reports
// `state: disabled`, which is what the rundown renders.
type SshdCapability struct {
	State string `json:"state"`
	URL   string `json:"url"`
}

// CapacityExemptCapability says whether the env's config.yaml exempts it from the node's environment
// count (`capabilities.capacityExempt`); an env with no readable config.yaml reads false.
type CapacityExemptCapability struct {
	Enabled bool `json:"enabled"`
}

type Capabilities struct {
	CapacityExempt CapacityExemptCapability `json:"capacityExempt"`
	CodeTunnel     TunnelCapability         `json:"codeTunnel"`
	Sshd           SshdCapability           `json:"sshd"`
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

// DeclaredRepo is the worker-local decode of one entry of the self-read's `repos` list: a repo the
// env's config.yaml declares as it stands now, the primary first. Dir is the absolute in-pod checkout
// directory; Ref is nil when the manifest names none.
type DeclaredRepo struct {
	URL    string  `json:"url"`
	Dir    string  `json:"dir"`
	Shared bool    `json:"shared"`
	Ref    *string `json:"ref"`
}

// Environment is the worker-local decode of the controller's Environment self-read (NOT a contracts
// type). It is a TOLERANT subset: only the fields the `kc` introspection commands render. `kc status`
// reads Name + Status + Mode + Issues and the setup state; `kc env describe` additionally reads the
// two live capability leaves, the service states and the declared repos. Adding fields leaves the
// name+status decode `kc status` depends on unchanged.
//
// Repos and the capacity exemption are re-derived from the env's on-disk config.yaml, and they are
// what `kc env describe` reports as the file declares now rather than as the pod was composed from.
// Other fields derived the same way — the application ports, the endpoints block, the memory limit and the three
// compose-time capability leaves (github, fleetAdmin, samba) — are deliberately NOT decoded:
// `kc env describe` reads those from the pod's own mounted env file instead, so a config edit still
// waiting on a restart cannot reach them. Their absence here is what makes that structural rather
// than a convention.
type Environment struct {
	// Name is the env's display name (string|null on the wire); nil when unset → callers fall back
	// to the env-id.
	Name   *string `json:"name"`
	Status string  `json:"status"`
	// Setup is the advisory setup sequence as the worker last reported it; nil for the wire's
	// null, an env the controller holds no worker status for.
	Setup *SetupStatus `json:"setup"`
	// SetupRunning is whether that sequence is still running. It is false too when the controller
	// holds no worker status, so false with a nil Setup is "not reported yet", never "ended".
	SetupRunning bool `json:"setupRunning"`
	// Mode is the env's declared mode (D205), "normal" or "recovery". A recovery env's pod is the
	// constant floor, which is why an in-pod agent sees no services, no ports and `github: none`
	// whatever this env's config.yaml says; the Issues entry the controller derives from the mode
	// carries the refusal that put it there.
	Mode         string          `json:"mode"`
	Issues       []Issue         `json:"issues"`
	Services     []ServiceStatus `json:"services"`
	Capabilities Capabilities    `json:"capabilities"`
	Repos        []DeclaredRepo  `json:"repos"`
}

// EnvResponse is the single typed classification SelfRead returns.
type EnvResponse struct {
	Status EnvReadStatus
	// Env is the decoded snapshot, populated for EnvReadOK.
	Env Environment
	// Problem is the RFC 9457 document the answer carried, decoded for every non-2xx.
	Problem Problem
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

// renameRequest is the EP-01 request body shape: the verbatim CLI argument (EP-01 owns
// trim/clear/validation — the worker passes it through).
type renameRequest struct {
	Name string `json:"name"`
}

// renameResult is the tolerant decode target for EP-01's 200 Environment — only `name` is read
// (string|null). It is WORKER-LOCAL (NOT a contract type), mirroring Environment being worker-local.
type renameResult struct {
	Name *string `json:"name"`
}

// problemMediaType is RFC 9457's media type. The controller sets it on every problem it raises;
// an answer that does not carry it is not a problem document, whatever its body looks like.
const problemMediaType = "application/problem+json"

// Problem is what a non-2xx answer carried, decoded for every method. Title and Detail are the
// controller's own words (`detail` is string|null on the wire — a null decodes to ""). Node,
// RunningEnvironments and MaxEnvironments are `admission-blocked`'s extension members: the at-cap
// refusal passes NO detail and carries its whole substance there (it is the wire contract's
// canonical problem document, api/README.md), so reading Title/Detail alone renders it as a bare
// title. The counts are pointers because a node capped at 0 refuses at 0 running — an absent member
// and a zero one are different facts. OverflowEnvironments is the at-cap refusal's count of the
// node's environments on a timer overflow slot, and ExemptEnvironments its count of the node's
// capacity-exempt environments, which no slot count includes; for each, zero and absent read the
// same. Errors is
// `validation-error`'s extension member: a request model's refusal carries a generic title and no
// detail, so the failing fields are its only reason.
type Problem struct {
	// Document is true only for an answer whose media type was problem+json AND whose body decoded.
	// It is the "did this answer carry a problem document?" signal a caller classifies on: a
	// proxy's bare 503 and an incidental JSON body both leave it false.
	Document bool `json:"-"`

	Type   string `json:"type"`
	Title  string `json:"title"`
	Detail string `json:"detail"`

	Node                 string `json:"node"`
	RunningEnvironments  *int   `json:"runningEnvironments"`
	MaxEnvironments      *int   `json:"maxEnvironments"`
	OverflowEnvironments int    `json:"overflowEnvironments"`
	ExemptEnvironments   int    `json:"exemptEnvironments"`

	Errors []FieldError `json:"errors"`
}

// FieldError is one entry of a `validation-error`'s `errors` list — the pydantic projection
// `{loc, msg, type}`, of which `kc` reads the two it renders. A loc element is a field name or a list
// index, so it decodes as `any`.
type FieldError struct {
	Loc []any  `json:"loc"`
	Msg string `json:"msg"`
}

// decodeProblem reads the problem document a non-2xx answer carried. It is GATED on the media type:
// an incidental JSON body that happens to carry a `detail` key — FastAPI's own
// {"detail": "Not Found"} for a route the router refuses before any handler runs — is not the
// controller's curated prose and must not land in the slot reserved for it. The read stays
// TOLERANT: an answer that is no problem document leaves every field zero and the status code is
// then the caller's only signal.
func decodeProblem(resp *http.Response) Problem {
	mediaType, _, err := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if err != nil || mediaType != problemMediaType {
		return Problem{}
	}
	var p Problem
	if err := json.NewDecoder(resp.Body).Decode(&p); err != nil {
		return Problem{}
	}
	p.Document = true
	return p
}

// unavailable tells apart the two answers that share the 503 status: the controller's own
// `secret-catalog-unavailable` refusal, which carries a problem document, and a bare 503 from in
// front of it — an ingress answering while the controller rolls, with nothing behind it to consider
// the request. Only the first is a refusal. Every controller-talking verb classifies the second as
// unreachable, so the fleet agrees on what a document-less 503 means (worker/docs/cli-exit-codes.md).
func unavailable(status int, p Problem) bool {
	return status == http.StatusServiceUnavailable && !p.Document
}

// Restart and Stop are the two request-less lifecycle self-actions. They differ only in the route
// segment, so they share one implementation.
func (c *HTTPClient) Restart(envId string) LifecycleResponse { return c.lifecycle(envId, "restart") }

func (c *HTTPClient) Stop(envId string) LifecycleResponse { return c.lifecycle(envId, "stop") }

func (c *HTTPClient) lifecycle(envId, action string) LifecycleResponse {
	req, err := http.NewRequest(http.MethodPost, c.baseURL+"/environments/"+envId+"/"+action, nil)
	if err != nil {
		return LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+c.token)

	resp, err := c.http.Do(req)
	if err != nil {
		return LifecycleResponse{Status: LifecycleTransport, Err: err}
	}
	defer resp.Body.Close()

	// Any 2xx is acceptance, and the Environment body is deliberately not decoded: restart always
	// answers 202 while stop answers 200 for an already-stopped env, and neither snapshot says
	// anything the caller prints. Pinning 202 would make the CLI's success depend on a distinction
	// the caller has no use for.
	if resp.StatusCode/100 == 2 {
		return LifecycleResponse{Status: LifecycleOK}
	}
	return lifecycleFailure(resp)
}

// lifecycleFailure classifies a non-2xx answer into the lifecycle verbs' outcomes, which the `kc
// timer` verbs share.
func lifecycleFailure(resp *http.Response) LifecycleResponse {
	out := LifecycleResponse{Problem: decodeProblem(resp), HTTPStatus: resp.StatusCode}
	if unavailable(resp.StatusCode, out.Problem) {
		out.Status = LifecycleUnavailable
		return out
	}
	switch resp.StatusCode {
	case http.StatusConflict, http.StatusUnprocessableEntity, http.StatusServiceUnavailable:
		out.Status = LifecycleRefused
	case http.StatusForbidden:
		out.Status = LifecycleForbidden
	default:
		out.Status = LifecycleOther
	}
	return out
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

	if resp.StatusCode == http.StatusOK {
		var res renameResult
		if err := json.NewDecoder(resp.Body).Decode(&res); err != nil {
			// A malformed 200 body is genuinely exceptional — surface it as an other-status so the
			// caller prints a clear message and exits 1 (the status code is the only signal we have).
			return RenameResponse{Status: RenameStatusOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode rename result: %w", err)}
		}
		return RenameResponse{Status: RenameStatusOK, Name: res.Name}
	}

	out := RenameResponse{Problem: decodeProblem(resp), HTTPStatus: resp.StatusCode}
	if unavailable(resp.StatusCode, out.Problem) {
		out.Status = RenameStatusUnavailable
		return out
	}
	switch resp.StatusCode {
	case http.StatusUnprocessableEntity, http.StatusConflict:
		// The two-case fold: 422 (invalid name) AND 409 (name-conflict / env-deleting) are BOTH a
		// refusal → exit 3. Which of them it was is in the problem document, not in the class.
		out.Status = RenameStatusRefused
	case http.StatusForbidden:
		out.Status = RenameStatusForbidden
	default:
		out.Status = RenameStatusOther
	}
	return out
}

// Catalog issues GET {baseURL}/catalog. It sets NO Authorization header — GET /catalog is an open
// route (D182), so the read works in a pod whose self-action token is unset; this is the deliberate
// divergence from the self-action methods, which unconditionally present the bearer.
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
		res := CatalogResponse{Status: CatalogOther, Problem: decodeProblem(resp), HTTPStatus: resp.StatusCode}
		if unavailable(resp.StatusCode, res.Problem) {
			res.Status = CatalogUnavailable
		}
		return res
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

	if resp.StatusCode == http.StatusOK {
		var env Environment
		if err := json.NewDecoder(resp.Body).Decode(&env); err != nil {
			return EnvResponse{Status: EnvReadOther, HTTPStatus: resp.StatusCode, Err: fmt.Errorf("decode environment: %w", err)}
		}
		return EnvResponse{Status: EnvReadOK, Env: env}
	}

	out := EnvResponse{Problem: decodeProblem(resp), HTTPStatus: resp.StatusCode}
	switch {
	case resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden:
		out.Status = EnvReadUnauthenticated
	case unavailable(resp.StatusCode, out.Problem):
		out.Status = EnvReadUnavailable
	default:
		out.Status = EnvReadOther
	}
	return out
}
