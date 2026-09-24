// Package projects is the env-wide project-command surface (slice 076): it fans out the single-repo
// `kc project` runner (internal/projectcli) across the env's repo dirs so the surface-③
// GET /projects and POST /projects/{verb} endpoints can list every repo's components and run a
// curated verb (setup/build/test/lint) in each. `kc project` is cwd-bound — it reads exactly one
// `.kubecoder/project.yaml` at the process cwd with no tree-walk — so this package sets cwd = each
// repo root per invocation, over the manifest's declared repo dirs alone (WorkerEnvConfig.repoDirs,
// in configured order). Launch-cwd discovery (internal/cwds) is the wider of the two since D104: it
// also scans the work root, so a repo cloned into a running pod is a launch folder but NOT a
// fan-out target.
//
// Every external effect (the manifest byte source, the subprocess runner, the working directory)
// stays an injectable projectcli.Deps seam, so the fan-out is unit-tested with fakes — no real
// filesystem, no real subprocesses. The server layer reaches this through the runtime.Projects seam
// and never touches projectcli directly.
package projects

import (
	"bytes"
	"errors"
	"fmt"
	"io"

	"github.com/pvginkel/KubeCoder/worker/internal/config"
	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/projectcli"
	"github.com/pvginkel/KubeCoder/worker/internal/workpath"
)

// ErrUnknownVerb is the sentinel a Run with a `{verb}` outside the four execution verbs returns; the
// server maps it (and ErrUnknownComponent) to a 404. ErrUnknownComponent is the sentinel a Run whose
// `project` selector names no component in ANY of the env's repos returns. A MALFORMED manifest
// surfaces as a plain wrapped error matching neither sentinel — the server maps that to a 500.
var (
	ErrUnknownVerb      = errors.New("unknown project command verb (want setup|build|test|lint)")
	ErrUnknownComponent = errors.New("unknown project component")
)

// depsFunc builds the projectcli.Deps for one repo root, capturing the runner's transcript into out
// and hard-error text into errW. Production wires projectcli.NewDepsForRepo (real file source + real
// subprocess runner); tests inject a fake source + fake runner so no real filesystem/subprocess is
// touched.
type depsFunc func(repoRoot string, out, errW io.Writer) projectcli.Deps

// Service fans the single-repo projectcli runner out over the env's repo dirs. It is the concrete
// runtime.Projects the surface-③ handlers reach through.
type Service struct {
	workRoot string
	repoDirs []string
	depsFor  depsFunc
}

// New builds a Service from the resolved config: the work root + the ordered repo dirs, over the
// production per-repo Deps constructor.
func New(cfg *config.Config) *Service {
	return newWith(cfg.WorkRoot, cfg.Env.RepoDirs, projectcli.NewDepsForRepo)
}

// newWith is the seam-injecting constructor the package tests use directly.
func newWith(workRoot string, repoDirs []string, depsFor depsFunc) *Service {
	return &Service{workRoot: workRoot, repoDirs: repoDirs, depsFor: depsFor}
}

// List returns the env-wide project list: one ProjectView per component per repo, in repo-dir order
// then `projects:` file order, each row carrying its originating repo dir (disambiguating same-named
// components across repos). A repo with no `.kubecoder/project.yaml` contributes no rows (not an
// error); a MALFORMED manifest fails the whole list with a wrapped error (→ 500) rather than being
// silently dropped.
func (s *Service) List() (contracts.ProjectListResponse, error) {
	views := make([]contracts.ProjectView, 0)
	for _, rel := range s.repoDirs {
		root := config.ResolveLaunchCwd(s.workRoot, rel)
		m, found, err := projectcli.Load(s.depsFor(root, io.Discard, io.Discard))
		if err != nil {
			return contracts.ProjectListResponse{}, fmt.Errorf("malformed .kubecoder/project.yaml in %s: %w", rel, err)
		}
		if !found {
			continue
		}
		for _, c := range m.Components {
			view := contracts.ProjectView{
				Project: c.Name,
				Cwd:     workpath.Display(projectcli.ResolveCwd(root, c)),
				Repo:    rel,
			}
			if c.Description != "" {
				desc := c.Description
				view.Description = &desc
			}
			views = append(views, view)
		}
	}
	return contracts.ProjectListResponse{Projects: views}, nil
}

// Run runs `kc project <verb>` across the env's repos (cwd = each repo root), selecting the optional
// component, and returns the terse combined output + exit code. An unknown verb returns
// ErrUnknownVerb; a `project` selector present in no repo returns ErrUnknownComponent; a malformed
// manifest returns a wrapped error. A command that RUNS but fails (a non-zero statement) is a normal
// result with ok=false and a non-zero exitCode, NOT an error. Repos are run in config order; a repo
// whose run exits non-zero stops the fan-out and carries its exit code, unless
// projectcli.ContinuesAfterFailure(verb) — `lint` and `test` run every repo and carry a non-zero
// exit if any of them failed. A repo that ran nothing (no manifest, the selected component absent,
// or no statement for the verb) neither sets the code nor stops the fan-out; when no repo ran
// anything and projectcli.ReportsNothingRan(verb), the result is exit ExitNothingRan with
// nothingRan=true.
func (s *Service) Run(verb string, project *string) (contracts.ProjectCommandResult, error) {
	if !projectcli.IsExecVerb(verb) {
		return contracts.ProjectCommandResult{}, fmt.Errorf("%w: %q", ErrUnknownVerb, verb)
	}

	var buf bytes.Buffer
	exitCode := 0
	nothingRan := projectcli.ReportsNothingRan(verb)
	// A component selector must exist in at least one repo; an absent selector (all components) is
	// trivially satisfied.
	componentSeen := project == nil
	for _, rel := range s.repoDirs {
		root := config.ResolveLaunchCwd(s.workRoot, rel)
		d := s.depsFor(root, &buf, &buf)
		m, found, err := projectcli.Load(d)
		if err != nil {
			return contracts.ProjectCommandResult{}, fmt.Errorf("malformed .kubecoder/project.yaml in %s: %w", rel, err)
		}
		if !found {
			continue
		}
		var selected []string
		if project != nil {
			if !m.HasComponent(*project) {
				continue // this repo lacks the selected component — skip, don't error
			}
			componentSeen = true
			selected = []string{*project}
		}
		code := projectcli.RunManifest(d, m, verb, selected)
		if code == projectcli.ExitNothingRan {
			continue
		}
		nothingRan = false
		if code != 0 {
			exitCode = code
			if !projectcli.ContinuesAfterFailure(verb) {
				break // mirroring the single-repo runner's per-verb stop
			}
		}
	}

	if !componentSeen {
		return contracts.ProjectCommandResult{}, fmt.Errorf("%w: %q", ErrUnknownComponent, *project)
	}
	if nothingRan {
		exitCode = projectcli.ExitNothingRan
	}
	return contracts.ProjectCommandResult{
		Ok:         exitCode == 0,
		ExitCode:   exitCode,
		Output:     buf.String(),
		NothingRan: nothingRan,
	}, nil
}
