package server_test

import (
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/pvginkel/KubeCoder/worker/internal/contracts"
	"github.com/pvginkel/KubeCoder/worker/internal/internaltest"
	"github.com/pvginkel/KubeCoder/worker/internal/projects"
	"github.com/pvginkel/KubeCoder/worker/internal/runtime"
	"github.com/pvginkel/KubeCoder/worker/internal/server"
)

// readyProjects builds a ready surface-③ runtime whose Projects seam is the given FakeProjects.
func readyProjects(fp *internaltest.FakeProjects) *runtime.Runtime {
	rt := internaltest.MakeRuntimeWith(defaultOpts(), &internaltest.FakeSessions{})
	rt.Projects = fp
	return readyWith(rt)
}

// --- GET /projects -----------------------------------------------------------

func TestListProjects_200(t *testing.T) {
	fp := &internaltest.FakeProjects{ListResp: contracts.ProjectListResponse{Projects: []contracts.ProjectView{
		{Project: "root", Cwd: "RepoA", Repo: "RepoA", Description: strptr("the repo")},
		{Project: "backend", Cwd: "RepoA/backend", Repo: "RepoA"},
	}}}
	h := server.New(readyProjects(fp))
	rec := do(t, h, "GET", "/projects", authToken)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp contracts.ProjectListResponse
	decode(t, rec, &resp)
	if len(resp.Projects) != 2 {
		t.Fatalf("projects = %d, want 2", len(resp.Projects))
	}
	if resp.Projects[0].Project != "root" || resp.Projects[0].Repo != "RepoA" || resp.Projects[0].Cwd != "RepoA" {
		t.Errorf("row0 = %+v, want root/RepoA/RepoA", resp.Projects[0])
	}
	if resp.Projects[1].Description != nil {
		t.Errorf("row1 description = %v, want nil", *resp.Projects[1].Description)
	}
}

func TestListProjects_MalformedManifest_500(t *testing.T) {
	fp := &internaltest.FakeProjects{ListErr: errors.New("malformed .kubecoder/project.yaml in RepoA")}
	h := server.New(readyProjects(fp))
	rec := do(t, h, "GET", "/projects", authToken)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
		t.Errorf("content-type = %q, want problem+json", ct)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "internal" {
		t.Errorf("problem type = %q, want internal", prob.Type)
	}
}

// --- POST /projects/{verb} ---------------------------------------------------

func TestRunProject_200_Ok(t *testing.T) {
	fp := &internaltest.FakeProjects{RunResult: contracts.ProjectCommandResult{Ok: true, ExitCode: 0, Output: "root: echo    [  OK  ]\n"}}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/build", authToken, `{}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var res contracts.ProjectCommandResult
	decode(t, rec, &res)
	if !res.Ok || res.ExitCode != 0 {
		t.Errorf("res = %+v, want ok=true exitCode=0", res)
	}
	if len(fp.RunVerbs) != 1 || fp.RunVerbs[0] != "build" {
		t.Errorf("Run verbs = %v, want [build]", fp.RunVerbs)
	}
	if len(fp.RunProjects) != 1 || fp.RunProjects[0] != nil {
		t.Errorf("Run projects = %v, want [nil] (empty body → all components)", fp.RunProjects)
	}
}

// A command that RUNS but FAILS is a 200 ok=false result, NOT an HTTP error.
func TestRunProject_FailingCommand_200_OkFalse(t *testing.T) {
	fp := &internaltest.FakeProjects{RunResult: contracts.ProjectCommandResult{Ok: false, ExitCode: 2, Output: "root: make    [FAILED]\nboom\n"}}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/test", authToken, `{}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (a failing command is not an HTTP error)", rec.Code)
	}
	var res contracts.ProjectCommandResult
	decode(t, rec, &res)
	if res.Ok || res.ExitCode != 2 {
		t.Errorf("res = %+v, want ok=false exitCode=2", res)
	}
	if !strings.Contains(res.Output, "[FAILED]") {
		t.Errorf("output = %q, want the failure transcript", res.Output)
	}
}

// A run where nothing ran is a 200 carrying exitCode 3 and nothingRan=true on the wire, NOT an HTTP
// error.
func TestRunProject_NothingRan_200(t *testing.T) {
	fp := &internaltest.FakeProjects{RunResult: contracts.ProjectCommandResult{Ok: false, ExitCode: 3, Output: "root: no test statements — skipped\n", NothingRan: true}}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/test", authToken, `{}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (nothing ran is not an HTTP error)", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `"nothingRan":true`) {
		t.Errorf("body = %s, want the wire field nothingRan=true", rec.Body.String())
	}
	var res contracts.ProjectCommandResult
	decode(t, rec, &res)
	if res.Ok || res.ExitCode != 3 || !res.NothingRan {
		t.Errorf("res = %+v, want ok=false exitCode=3 nothingRan=true", res)
	}
}

func TestRunProject_ForwardsSelector(t *testing.T) {
	fp := &internaltest.FakeProjects{RunResult: contracts.ProjectCommandResult{Ok: true}}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/lint", authToken, `{"project":"backend"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if len(fp.RunProjects) != 1 || fp.RunProjects[0] == nil || *fp.RunProjects[0] != "backend" {
		t.Errorf("Run projects = %v, want [backend]", fp.RunProjects)
	}
}

func TestRunProject_UnknownVerb_404(t *testing.T) {
	fp := &internaltest.FakeProjects{RunErr: projects.ErrUnknownVerb}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/deploy", authToken, `{}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "not-found" {
		t.Errorf("problem type = %q, want not-found", prob.Type)
	}
}

func TestRunProject_UnknownComponent_404(t *testing.T) {
	fp := &internaltest.FakeProjects{RunErr: projects.ErrUnknownComponent}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/build", authToken, `{"project":"nope"}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "not-found" {
		t.Errorf("problem type = %q, want not-found", prob.Type)
	}
}

func TestRunProject_MalformedManifest_500(t *testing.T) {
	fp := &internaltest.FakeProjects{RunErr: errors.New("malformed .kubecoder/project.yaml in RepoA")}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/build", authToken, `{}`)
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("status = %d, want 500", rec.Code)
	}
	var prob contracts.Problem
	decode(t, rec, &prob)
	if prob.Type != "internal" {
		t.Errorf("problem type = %q, want internal", prob.Type)
	}
}

// A malformed/absent body is decoded forgivingly (nil selector), never a 4xx.
func TestRunProject_MalformedBody_NilSelector_No4xx(t *testing.T) {
	fp := &internaltest.FakeProjects{RunResult: contracts.ProjectCommandResult{Ok: true}}
	h := server.New(readyProjects(fp))
	rec := doBodyToken(t, h, "POST", "/projects/build", authToken, `not json at all`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (forgiving decode)", rec.Code)
	}
	if len(fp.RunProjects) != 1 || fp.RunProjects[0] != nil {
		t.Errorf("Run projects = %v, want [nil]", fp.RunProjects)
	}
}

func TestProjectRoutes_RequireToken(t *testing.T) {
	h := server.New(readyProjects(&internaltest.FakeProjects{}))
	for _, tc := range []struct{ method, path string }{
		{"GET", "/projects"},
		{"POST", "/projects/build"},
	} {
		rec := do(t, h, tc.method, tc.path, "") // no token
		if rec.Code != http.StatusUnauthorized {
			t.Errorf("%s %s status = %d, want 401", tc.method, tc.path, rec.Code)
			continue
		}
		if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/problem+json") {
			t.Errorf("%s %s content-type = %q, want problem+json", tc.method, tc.path, ct)
		}
		var prob contracts.Problem
		decode(t, rec, &prob)
		if prob.Type != "unauthenticated" {
			t.Errorf("%s %s problem type = %q, want unauthenticated", tc.method, tc.path, prob.Type)
		}
	}
}
