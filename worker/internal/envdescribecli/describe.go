// Package envdescribecli is the testable decision/output/exit-mapping logic for the in-pod
// `kc env describe` command — the full rundown of THIS environment an in-pod agent reads to learn what
// its env is and can do. It JOINS two sources the pod already has, split by NATURE rather than by
// convenience:
//
//   - the mounted env.json, for every COMPOSE-TIME fact — the env-level `preamble.instructions` and
//     the per-service/tool `instructionSections` (D147), the application ports, the composed service
//     list with the ports each publishes and the memory limit each runs under, the dev container's
//     memory limit, the host the env is reached at, its DNS name, the image-builder flag and
//     the three composed capabilities (the github grant level, fleet reach, the Samba sidecar).
//     That file is written only immediately before the pod that mounts it is created
//     (worker-api.md), so what it carries is what THIS pod was composed from: a `.kubecoder/config.yaml`
//     edit still waiting on a restart cannot reach any of these facts.
//   - the controller's env self-read (`GET /environments/{envId}`, D184) presented with the per-env
//     self-action token, for what is genuinely LIVE — status, mode, name, the issues channel, the
//     code-tunnel and sshd lifecycle states, and each composed service's readiness and its
//     container's last termination — and for the
//     repos the env declares and its capacity exemption. Both are the controller's live read of
//     config.yaml as it stands now: a repo added there is listed before the restart that clones it,
//     and the exemption is the one the admission gate applies, which no pod is composed from.
//
// Two blocks join the sources rather than taking one: `services:` pairs the composed list with the
// self-read's readiness and last termination, and `capabilities:` splits leaf by leaf — the three composed grants off the
// file, the capacity exemption and the two lifecycle states off the wire. The fleet-facing surfaces keep reading the
// controller's whole capability block, so between a config edit and the restart that applies it this
// command and an env card may disagree about a grant.
//
// One local fact is neither: whether the primary repo's config.yaml still matches the hash the worker
// recorded as the pod started (internal/confighash). It only ever adds a warning to the human rundown.
// So does a third read, the controller's image drift (`GET /environments/{envId}/image-drift`): the
// containers and the image volume on an older image than their tag resolves to now. It is asked for only for the
// human rundown and only after a good self-read, and any failure of it — an unreachable or slow
// registry, an older controller's 404 — leaves the rundown without the warning, never without exit 0.
//
// The self-read is required either way: an unreachable controller is exit 1 with no output, even
// though most of the rundown is local.
//
// It is a short-lived foreground CLI process, off the worker server's serve path. It prints to Out/Err
// (never slog — the CLI convention, D155) and returns a process exit code; it NEVER calls os.Exit. Dev
// credentials appear ONLY where the operator-authored D147 blurb already carries them (Option A,
// blurb-carried) — there is no structured credentials field and nothing is sourced from ESO / Secrets
// (slice.md §3 #3).
package envdescribecli

import (
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/clitext"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/confighash"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// Client is the pair of authenticated reads describe makes: the env self-read and its image drift.
// *controllerclient.HTTPClient satisfies it.
type Client interface {
	controllerclient.EnvReadClient
	controllerclient.ImageDriftClient
}

// Deps are the injectable seams Run depends on. Production wires the local instruction fields + the
// authenticated self-read client (NewDeps); tests inject the fields, a faked Client, buffer writers and
// (for the precondition path) an explicit LoadErr with a nil Client.
type Deps struct {
	// EnvId is the pod's OWN env-id (cfg.Env.EnvId); the {env-id} in the self-read route and the
	// display fall-back for a null name.
	EnvId string
	// Instructions is the env-level blurb (cfg.Env.Preamble.Instructions; "" when unset).
	Instructions string
	// InstructionSections are the per-service/tool blurbs (cfg.Env.InstructionSections), read locally
	// and joined by name with Services for their ports.
	InstructionSections []contracts.InstructionSection
	// Host, DNSName, MemoryLimit, Ports, Services, ImageBuilder, Github, FleetAdmin and Samba are the
	// compose-time half, read straight off the mounted env.json (cfg.Env): the host the env is reached
	// at and its DNS name, each "" where the file holds null, the dev container's memory limit
	// (D030 — there is deliberately no CPU limit), the application ports the manifest declared, the
	// service sidecars the pod carries with the ports each publishes, whether this pod carries the
	// image builder, the github grant level this pod's token was composed for, whether it carries fleet
	// reach, and whether the deployment composed the Samba /work sidecar.
	Host         string
	DNSName      string
	MemoryLimit  string
	Ports        []contracts.Port
	Services     []contracts.WorkerService
	ImageBuilder bool
	Github       string
	FleetAdmin   bool
	Samba        bool
	// ConfigChanged says the primary checkout's config.yaml no longer matches the hash the worker
	// recorded when this pod started (confighash.Changed); the human rundown then warns that a restart
	// is needed to apply it.
	ConfigChanged bool
	// Client is the authenticated env self-read and image-drift read. It is nil when LoadErr != "".
	Client Client
	// Out is the rendered-rundown sink; Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps): a config.Load
	// error, or an empty KUBECODER_CONTROLLER_URL / KUBECODER_ENV_TOKEN / env-id. Empty string means
	// "preconditions OK". Run maps a non-empty LoadErr to exit 1.
	LoadErr string
}

// describeView is kc's OWN projected describe shape — a local Go struct with lowercase json keys,
// assembled from the join. It is deliberately NOT the raw controller Environment (slice.md §3 #5):
// the env file's composed repoDirs and packages are excluded, and the shape matches the
// `kc project list` / `kc session status` projection idiom. Its json tags double as
// `--output=json`'s render shape.
type describeView struct {
	EnvId string `json:"envId"`
	Name  string `json:"name"`
	// Status and Mode are two independent facts: a recovery env (D205) derives `running` like any
	// other, and the mode is the only thing that says its pod is the constant floor — which is why
	// the sections below it are empty.
	Mode   string `json:"mode"`
	Status string `json:"status"`
	// Setup is where pod-start setup stands (running, done, failed or not-reported), a fact beside
	// Status rather than a value of it: the env is `running` throughout. StatusText is the human
	// rundown's status line, which carries both.
	Setup       string `json:"setup"`
	StatusText  string `json:"-"`
	MemoryLimit string `json:"memoryLimit"`
	// Host is what the env is reached at, and DNSName its name; each is null where there is none. The
	// human rundown says the host alone. A program outside this repository reads `dnsName` to address
	// the env by.
	Host         *string          `json:"host"`
	DNSName      *string          `json:"dnsName"`
	Issues       []issueView      `json:"issues"`
	Capabilities capabilitiesView `json:"capabilities"`
	Instructions string           `json:"instructions"`
	// ImageBuilder says whether this pod carries the image builder. It is a flag rather than a
	// `sections` entry because `sections` holds operator-authored D147 blurbs and the builder is in
	// neither catalog, so it has none anywhere; the human rundown names it under `tools & services`
	// with kc's own words.
	ImageBuilder bool          `json:"imageBuilder"`
	Sections     []sectionView `json:"sections"`
	Services     []serviceView `json:"services"`
	Ports        []appPortView `json:"ports"`
	Repos        []repoView    `json:"repos"`
	// ConfigChanged is the local config.yaml-vs-startup-hash comparison; the human rundown alone
	// carries it.
	ConfigChanged bool `json:"-"`
	// StaleImages are the images the image-drift read names, each warned about; the human rundown
	// alone carries them.
	StaleImages []controllerclient.ComposedImage `json:"-"`
}

// issueView is one entry of the env's error/warning channel (D165), projected verbatim.
type issueView struct {
	Severity string `json:"severity"`
	Title    string `json:"title"`
	Detail   string `json:"detail"`
}

// capabilitiesView is the one projection assembled from BOTH sources: Github, FleetAdmin and Samba
// are the pod's own compose-time flags, CapacityExempt the self-read's reading of config.yaml now, and
// CodeTunnel and Sshd the self-read's lifecycle states.
type capabilitiesView struct {
	Github         string       `json:"github"`
	FleetAdmin     bool         `json:"fleetAdmin"`
	CapacityExempt bool         `json:"capacityExempt"`
	CodeTunnel     stateURLView `json:"codeTunnel"`
	Samba          bool         `json:"samba"`
	Sshd           stateURLView `json:"sshd"`
}

// stateURLView is the projection the two worker-derived capabilities share: a lifecycle state, plus
// the controller's https link — the tunnel's access URL, the transport's `ssh/open` redirect — which
// each snapshot carries only while that capability is up.
type stateURLView struct {
	State string `json:"state"`
	URL   string `json:"url"`
}

// sectionView is one per-service/tool instruction blurb (name + verbatim D147 body) joined with the
// ports of the self-read service that shares its name (empty for a tool with no service ports).
type sectionView struct {
	Name         string     `json:"name"`
	Instructions string     `json:"instructions"`
	Ports        []portView `json:"ports"`
}

// serviceView is one composed service. MemoryLimit is the limit its container was composed with, off
// the env file; State and LastTermination are the self-read's. LastTermination is null for a service
// whose container has not terminated, and for one the self-read does not name.
type serviceView struct {
	Name            string           `json:"name"`
	State           string           `json:"state"`
	MemoryLimit     string           `json:"memoryLimit"`
	LastTermination *terminationView `json:"lastTermination"`
	Ports           []portView       `json:"ports"`
}

// terminationView is a service container's most recent termination, projected one-to-one from the
// self-read: each field stays null where the pod reported none, and FinishedAt is an RFC 3339
// instant.
type terminationView struct {
	Reason     *string `json:"reason"`
	ExitCode   *int    `json:"exitCode"`
	FinishedAt *string `json:"finishedAt"`
}

type portView struct {
	Port int    `json:"port"`
	Type string `json:"type"`
	URL  string `json:"url"`
}

type appPortView struct {
	Name string `json:"name"`
	Port int    `json:"port"`
	Type string `json:"type"`
	URL  string `json:"url"`
}

// repoView is one declared repo, projected one-to-one from the self-read's `repos` entry: Dir is the
// absolute in-pod checkout directory, and Ref stays null where the manifest names none.
type repoView struct {
	URL    string  `json:"url"`
	Dir    string  `json:"dir"`
	Shared bool    `json:"shared"`
	Ref    *string `json:"ref"`
}

// Run self-reads this env, joins it with the local instruction fields, maps the response to an exit
// code, and prints. jsonOutput (--output=json) swaps the human rundown for a two-space-indented JSON
// object of kc's projected describe view. It returns the process exit code and NEVER calls os.Exit:
// 0 on render, 1 on a precondition / unreachable (a transport failure or a document-less 503) /
// unauthenticated / unexpected-status failure.
func Run(d Deps, jsonOutput bool) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}

	res := d.Client.SelfRead(d.EnvId)
	switch res.Status {
	case controllerclient.EnvReadOK:
		view := buildView(d, res.Env)
		if jsonOutput {
			enc := json.NewEncoder(d.Out)
			enc.SetIndent("", "  ")
			if err := enc.Encode(view); err != nil {
				fmt.Fprintln(d.Err, "kc env describe: failed to encode describe view:", err)
				return 1
			}
			return 0
		}
		if drift := d.Client.ImageDrift(d.EnvId); drift.OK {
			view.StaleImages = drift.Stale
		}
		renderHuman(d.Out, view)
		return 0
	case controllerclient.EnvReadUnauthenticated:
		fmt.Fprintf(d.Err, "kc env describe: controller reachable but not authenticated (HTTP %d)\n", res.HTTPStatus)
		return 1
	case controllerclient.EnvReadUnavailable:
		fmt.Fprintln(d.Err, "kc env describe: controller unreachable:", cliproblem.Unavailable)
		return 1
	case controllerclient.EnvReadTransport:
		fmt.Fprintln(d.Err, "kc env describe: controller unreachable:", res.Err)
		return 1
	default: // EnvReadOther
		cliproblem.Report(d.Err, "kc env describe", res.Problem, res.HTTPStatus, res.Err)
		return 1
	}
}

// buildView assembles the projected view from the pod's own compose-time facts (d) joined with the
// live self-read (env). The composed service list is d's, each entry with the memory limit it was
// composed with — a service the self-read names but the pod does not carry is not this pod's — and
// each entry's state and last termination are the self-read's, matched by name. The
// declared repos are the self-read's alone. An instruction section's ports come from the composed
// service that shares its name (empty for a tool with no service ports). All slices are non-nil (make with len 0) so an empty section/service/port
// set renders `[]` under --output=json, the `kc project list` idiom.
func buildView(d Deps, env controllerclient.Environment) describeView {
	sections := make([]sectionView, 0, len(d.InstructionSections))
	for _, s := range d.InstructionSections {
		sections = append(sections, sectionView{
			Name:         s.Name,
			Instructions: s.Instructions,
			Ports:        exposedPortsForService(s.Name, d.Services),
		})
	}

	services := make([]serviceView, 0, len(d.Services))
	for _, s := range d.Services {
		live := liveService(s.Name, env.Services)
		services = append(services, serviceView{
			Name:            s.Name,
			State:           live.State,
			MemoryLimit:     s.MemoryLimit,
			LastTermination: toTerminationView(live.LastTermination),
			Ports:           toPortViews(s.ExposedPorts),
		})
	}

	ports := make([]appPortView, 0, len(d.Ports))
	for _, p := range d.Ports {
		ports = append(ports, appPortView{Name: p.Name, Port: p.Port, Type: string(p.Type), URL: deref(p.Url)})
	}

	issues := make([]issueView, 0, len(env.Issues))
	for _, i := range env.Issues {
		issues = append(issues, issueView{Severity: i.Severity, Title: i.Title, Detail: i.Detail})
	}

	repos := make([]repoView, 0, len(env.Repos))
	for _, r := range env.Repos {
		repos = append(repos, repoView{URL: r.URL, Dir: r.Dir, Shared: r.Shared, Ref: r.Ref})
	}

	name := ""
	if env.Name != nil {
		name = *env.Name
	}

	return describeView{
		EnvId:       d.EnvId,
		Name:        name,
		Mode:        env.Mode,
		Status:      env.Status,
		Setup:       string(env.SetupState()),
		StatusText:  env.StatusText(),
		MemoryLimit: d.MemoryLimit,
		Host:        nullable(d.Host),
		DNSName:     nullable(d.DNSName),
		Issues:      issues,
		Capabilities: capabilitiesView{
			Github:         d.Github,
			FleetAdmin:     d.FleetAdmin,
			CapacityExempt: env.Capabilities.CapacityExempt.Enabled,
			CodeTunnel:     stateURLView{State: env.Capabilities.CodeTunnel.State, URL: env.Capabilities.CodeTunnel.URL},
			Samba:          d.Samba,
			Sshd:           stateURLView{State: env.Capabilities.Sshd.State, URL: env.Capabilities.Sshd.URL},
		},
		Instructions: d.Instructions,
		ImageBuilder: d.ImageBuilder,
		Sections:     sections,
		Services:     services,
		Ports:        ports,
		Repos:        repos,

		ConfigChanged: d.ConfigChanged,
	}
}

// exposedPortsForService returns the exposed ports of the composed service whose name matches the
// section name (the join), or an empty non-nil slice when none matches (a tool with no service ports).
func exposedPortsForService(name string, services []contracts.WorkerService) []portView {
	for _, s := range services {
		if s.Name == name {
			return toPortViews(s.ExposedPorts)
		}
	}
	return []portView{}
}

// liveService returns what the self-read reports for the named composed service, or the zero value —
// a state of "", rendered `(none)`, and no termination — when the self-read names no such service.
// That gap is real rather than defensive: the controller re-derives its list from the env's on-disk
// config.yaml, so an edit removing a service leaves the pod still carrying it with nothing live to
// say about it.
func liveService(name string, services []controllerclient.ServiceStatus) controllerclient.ServiceStatus {
	for _, s := range services {
		if s.Name == name {
			return s
		}
	}
	return controllerclient.ServiceStatus{}
}

func toTerminationView(t *controllerclient.ServiceTermination) *terminationView {
	if t == nil {
		return nil
	}
	return &terminationView{Reason: t.Reason, ExitCode: t.ExitCode, FinishedAt: t.FinishedAt}
}

func toPortViews(ports []contracts.ExposedPort) []portView {
	out := make([]portView, 0, len(ports))
	for _, p := range ports {
		out = append(out, portView{Port: p.Port, Type: string(p.Type), URL: deref(p.Url)})
	}
	return out
}

// staleImageWarning is the one line the human rundown prints for an image the image-drift read
// names. The one image volume a pod is composed with at a digest is the deployment's local-home
// image, mounted at .local (docs/api/controller-api.md, the image-drift route).
func staleImageWarning(s controllerclient.ComposedImage) string {
	if s.Kind == controllerclient.ImageCarrierImageVolume {
		return fmt.Sprintf("The %s image volume, the deployment's local-home image mounted at .local, holds an older image than %s now resolves to. Run kc env restart to pick it up.", s.Name, s.Image)
	}
	return fmt.Sprintf("The %s container runs an older image than %s now resolves to. Run kc env restart to pick it up.", s.Name, s.Image)
}

// deref flattens an optional string to the empty one: a port's URL, absent for the L4 port types
// (addressed as a bare host:port), is "" in the views, and the human rundown reads the host so.
func deref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

// nullable is the inverse, for the two facts a program addresses the env by: an empty string would
// pass for an address.
func nullable(s string) *string {
	if s == "" {
		return nil
	}
	return &s
}

// renderHuman writes the readable rundown: a header block (name/status/mode/memory/host), the issues
// channel, the capabilities, the env-level instructions, then three sections — the tool/service
// blurbs (plus the image builder where the pod carries one), the composed services with their live
// state, and the application ports — and last the declared repos. An empty section renders `(none)`,
// never an error.
func renderHuman(out io.Writer, v describeView) {
	name := v.Name
	if name == "" {
		name = v.EnvId
	}
	fmt.Fprintf(out, "environment:  %s (%s)\n", name, v.EnvId)
	fmt.Fprintf(out, "status:       %s\n", v.StatusText)
	fmt.Fprintf(out, "mode:         %s\n", v.Mode)
	fmt.Fprintf(out, "memory limit: %s\n", orNone(v.MemoryLimit))
	fmt.Fprintf(out, "reached at:   %s\n", orNone(deref(v.Host)))

	// The issues channel rides directly under the header, ahead of the rundown it explains: on a
	// recovery env every section below but the primary repo is empty, and this is the only thing
	// that says why. A config.yaml edit not yet applied, and a container or image volume on an older
	// image than its tag names now, are warned about just above it.
	fmt.Fprintln(out)
	if v.ConfigChanged {
		fmt.Fprintln(out, confighash.Warning)
		fmt.Fprintln(out)
	}
	for _, s := range v.StaleImages {
		fmt.Fprintln(out, staleImageWarning(s))
	}
	if len(v.StaleImages) > 0 {
		fmt.Fprintln(out)
	}
	fmt.Fprintln(out, "issues:")
	if len(v.Issues) == 0 {
		fmt.Fprintln(out, "  (none)")
	}
	for _, i := range v.Issues {
		fmt.Fprintf(out, "  [%s] %s\n", i.Severity, i.Title)
		// The detail prints verbatim, unfolded: it is the controller's own refusal text, rendered
		// generically and altered by nothing here (D165).
		if i.Detail != "" {
			for _, line := range strings.Split(i.Detail, "\n") {
				fmt.Fprintf(out, "    %s\n", line)
			}
		}
	}

	fmt.Fprintln(out)
	fmt.Fprintln(out, "capabilities:")
	fmt.Fprintf(out, "  github:          %s\n", orNone(v.Capabilities.Github))
	fmt.Fprintf(out, "  fleet-admin:     %s\n", enabledDisabled(v.Capabilities.FleetAdmin))
	fmt.Fprintf(out, "  capacity-exempt: %s\n", enabledDisabled(v.Capabilities.CapacityExempt))
	fmt.Fprintf(out, "  code-tunnel:     %s\n", stateURLLine(v.Capabilities.CodeTunnel))
	fmt.Fprintf(out, "  samba:           %s\n", enabledDisabled(v.Capabilities.Samba))
	fmt.Fprintf(out, "  sshd:            %s\n", stateURLLine(v.Capabilities.Sshd))

	fmt.Fprintln(out)
	fmt.Fprintln(out, "instructions:")
	renderBlurb(out, "  ", v.Instructions)

	fmt.Fprintln(out)
	fmt.Fprintln(out, "tools & services:")
	if len(v.Sections) == 0 && !v.ImageBuilder {
		fmt.Fprintln(out, "  (none)")
	}
	for _, s := range v.Sections {
		fmt.Fprintf(out, "  %s\n", s.Name)
		renderBlurb(out, "    ", s.Instructions)
		if line := portLine(s.Ports); line != "" {
			fmt.Fprintf(out, "    ports: %s\n", line)
		}
	}
	// The builder trails the D147 blurbs rather than interleaving with them: the controller pins that
	// list's order, and this entry is not on it.
	if v.ImageBuilder {
		fmt.Fprintf(out, "  %s\n", imageBuilderName)
		renderBlurb(out, "    ", imageBuilderBlurb)
	}

	fmt.Fprintln(out)
	fmt.Fprintln(out, "services:")
	if len(v.Services) == 0 {
		fmt.Fprintln(out, "  (none)")
	}
	for _, s := range v.Services {
		fmt.Fprintf(out, "  %s (%s)\n", s.Name, orNone(s.State))
		fmt.Fprintf(out, "    memory limit: %s\n", orNone(s.MemoryLimit))
		if s.LastTermination != nil {
			fmt.Fprintf(out, "    last termination: %s\n", terminationLine(*s.LastTermination))
		}
		if line := portLine(s.Ports); line != "" {
			fmt.Fprintf(out, "    ports: %s\n", line)
		}
	}

	fmt.Fprintln(out)
	fmt.Fprintln(out, "ports:")
	if len(v.Ports) == 0 {
		fmt.Fprintln(out, "  (none)")
	}
	for _, p := range v.Ports {
		suffix := ""
		if p.URL != "" {
			suffix = "  " + p.URL
		}
		fmt.Fprintf(out, "  %s  %d/%s%s\n", p.Name, p.Port, p.Type, suffix)
	}

	fmt.Fprintln(out)
	fmt.Fprintln(out, "repos:")
	if len(v.Repos) == 0 {
		fmt.Fprintln(out, "  (none)")
	}
	for _, r := range v.Repos {
		fmt.Fprintf(out, "  %s  %s%s\n", r.Dir, r.URL, repoNote(r))
	}
}

// repoNote renders a declared repo's `(shared, ref <ref>)` annotation, each part only where it
// applies, or "" for an unshared repo whose manifest names no ref.
func repoNote(r repoView) string {
	var parts []string
	if r.Shared {
		parts = append(parts, "shared")
	}
	if r.Ref != nil {
		parts = append(parts, "ref "+*r.Ref)
	}
	if len(parts) == 0 {
		return ""
	}
	return "  (" + strings.Join(parts, ", ") + ")"
}

// imageBuilderName and imageBuilderBlurb are the `tools & services` entry kc writes for the image
// builder itself. It is in neither catalog and carries no `instructions` field anywhere, so this
// text is the command's own; it folds under the section indent like any blurb.
const (
	imageBuilderName  = "image-builder"
	imageBuilderBlurb = "Builds container images in this pod: kaniko --context <dir> --destination <ref>. " +
		"The context is tarred here and streamed to a builder container that mounts nothing else; " +
		"kaniko -h has the rest."
)

// renderBlurb prints a possibly-multi-line instruction body one indented row each,
// folding under its own indent (clitext.Fold) so every row it emits is bounded at 80 columns as
// rendered — a blurb the operator wrapped at 76 in the chart renders as authored at either indent.
// Option A still holds: a dev credential written into the blurb is printed unchanged, never cut
// across the fold. An empty body prints `(none)`.
func renderBlurb(out io.Writer, indent, text string) {
	if strings.TrimSpace(text) == "" {
		fmt.Fprintf(out, "%s(none)\n", indent)
		return
	}
	for _, row := range clitext.Fold(indent, text) {
		fmt.Fprintln(out, row)
	}
}

// portLine renders a port set as `<port>/<type>[ <url>], …`, or "" for none.
func portLine(ports []portView) string {
	if len(ports) == 0 {
		return ""
	}
	parts := make([]string, len(ports))
	for i, p := range ports {
		s := fmt.Sprintf("%d/%s", p.Port, p.Type)
		if p.URL != "" {
			s += " " + p.URL
		}
		parts[i] = s
	}
	return strings.Join(parts, ", ")
}

// terminationLine renders a termination as the parts the pod reported, in a fixed order: the reason
// token, the exit code, the instant it finished. A termination carrying none of them renders
// `(none)`.
func terminationLine(t terminationView) string {
	var parts []string
	if t.Reason != nil {
		parts = append(parts, *t.Reason)
	}
	if t.ExitCode != nil {
		parts = append(parts, fmt.Sprintf("exit code %d", *t.ExitCode))
	}
	if t.FinishedAt != nil {
		parts = append(parts, "finished "+*t.FinishedAt)
	}
	return orNone(strings.Join(parts, ", "))
}

func orNone(s string) string {
	if s == "" {
		return "(none)"
	}
	return s
}

func enabledDisabled(b bool) string {
	if b {
		return "enabled"
	}
	return "disabled"
}

// stateURLLine renders a state+url capability as its state plus its link when the snapshot carries
// one, or `(none)` when the state is empty — the controller sent no such capability block.
func stateURLLine(v stateURLView) string {
	if v.State == "" {
		return "(none)"
	}
	if v.URL != "" {
		return v.State + " — " + v.URL
	}
	return v.State
}
