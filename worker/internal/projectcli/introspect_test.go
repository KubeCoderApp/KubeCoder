package projectcli

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

// depsNoRunner builds a Deps over an in-memory manifest with no runner (introspection never runs
// statements), Pwd "/repo" so cwds and the info header resolve predictably.
func depsNoRunner(yaml string) (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{
		Source: func() ([]byte, bool) { return []byte(yaml), true },
		Pwd:    "/repo",
		Out:    &out,
		Err:    &errb,
	}, &out, &errb
}

// depsAbsent builds a Deps whose Source signals an absent file (ok=false).
func depsAbsent() (Deps, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	return Deps{
		Source: func() ([]byte, bool) { return nil, false },
		Pwd:    "/repo",
		Out:    &out,
		Err:    &errb,
	}, &out, &errb
}

const introspectYAML = `
projects:
  root:
    description: the repo itself
    setup: poetry install
  frontend:
    cwd: apps/web
    description: the web app
    build: pnpm build
    test: pnpm test
    lint: pnpm lint
  backend:
    description: the api
    build: go build
    test: go test
`

// lineFor returns the single output line that begins with prefix (after trimming), failing if none.
func lineFor(t *testing.T, out, prefix string) string {
	t.Helper()
	for _, ln := range strings.Split(out, "\n") {
		if strings.HasPrefix(ln, prefix) {
			return ln
		}
	}
	t.Fatalf("no line with prefix %q in:\n%s", prefix, out)
	return ""
}

// WK-08: `list` prints one row per component in file order, each carrying name, effective cwd, and
// description.
func TestRunListRendersComponents(t *testing.T) {
	d, out, _ := depsNoRunner(introspectYAML)
	if code := RunList(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	got := out.String()

	// File order: root, then frontend, then backend.
	rootAt := strings.Index(got, "root")
	feAt := strings.Index(got, "frontend")
	beAt := strings.Index(got, "backend")
	if !(rootAt >= 0 && rootAt < feAt && feAt < beAt) {
		t.Errorf("components not in file order (root, frontend, backend); got:\n%s", got)
	}

	// Each row carries name, effective cwd (ResolveCwd), and description.
	rootLine := lineFor(t, got, "root")
	for _, want := range []string{"root", "/repo", "the repo itself"} {
		if !strings.Contains(rootLine, want) {
			t.Errorf("root row missing %q; got: %q", want, rootLine)
		}
	}
	feLine := lineFor(t, got, "frontend")
	for _, want := range []string{"frontend", "/repo/apps/web", "the web app"} {
		if !strings.Contains(feLine, want) {
			t.Errorf("frontend row missing %q (explicit cwd must resolve under repo root); got: %q", want, feLine)
		}
	}
	beLine := lineFor(t, got, "backend")
	for _, want := range []string{"backend", "/repo/backend", "the api"} {
		if !strings.Contains(beLine, want) {
			t.Errorf("backend row missing %q (default cwd = key as subfolder); got: %q", want, beLine)
		}
	}
}

// R2 (slice 098): the name and cwd columns are measured in RUNES. `café-backend` is the widest name
// at 12 columns (13 bytes) and its cwd the widest at 18 (19 bytes), so byte measurement pads both
// columns wider than anything renders and pushes every description two columns right of the offset
// asserted here.
func TestRunListAlignsMultiByteNamesAndCwds(t *testing.T) {
	d, out, _ := depsNoRunner("projects:\n  café-backend:\n    description: the multi-byte one\n  api:\n    description: the api\n")
	if code := RunList(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	// The name column pads to `café-backend` (12 runes) and the cwd column to `/repo/café-backend`
	// (18), so both descriptions start at rune offset 12 + 2 + 18 + 2 = 34.
	const descAt = 34
	for _, c := range []struct{ line, desc string }{
		{lineFor(t, out.String(), "café-backend"), "the multi-byte one"},
		{lineFor(t, out.String(), "api"), "the api"},
	} {
		row := []rune(c.line)
		if len(row) < descAt || string(row[descAt:]) != c.desc {
			t.Errorf("description must start at rune offset %d on every row; row %q carries %q there",
				descAt, c.line, string(row[min(descAt, len(row)):]))
		}
	}
}

// WK-14: an absent manifest makes `list` fail loudly and non-zero (exitError), NOT info's exit-0
// case; the message is clear and points at `kc project info`.
func TestRunListAbsentFile(t *testing.T) {
	d, out, errb := depsAbsent()
	if code := RunList(d, false); code != exitError {
		t.Fatalf("exit = %d, want %d (absent file, WK-14)", code, exitError)
	}
	if out.String() != "" {
		t.Errorf("absent-file list wrote to stdout; want the error on stderr only; got stdout:\n%s", out.String())
	}
	want := "kc project: this project is not set up — no .kubecoder/project.yaml found in /repo (run `kc project info`)\n"
	if msg := errb.String(); msg != want {
		t.Errorf("absent-file list error = %q, want %q (names the directory searched, points at `kc project info`)", msg, want)
	}
}

// A malformed manifest is a loud, non-zero error for `list`, distinct from the absent case.
func TestRunListMalformedFile(t *testing.T) {
	d, _, errb := depsNoRunner("projects:\n  root:\n    bogus: x\n")
	if code := RunList(d, false); code != exitError {
		t.Fatalf("exit = %d, want %d (malformed file)", code, exitError)
	}
	if !strings.Contains(errb.String(), "malformed .kubecoder/project.yaml") {
		t.Errorf("malformed-file list error must be clear; got:\n%s", errb.String())
	}
}

// A present-but-empty manifest is a valid, exit-0 outcome for `list` (no components to enumerate).
func TestRunListEmptyManifest(t *testing.T) {
	d, out, _ := depsNoRunner("# no components\n")
	if code := RunList(d, false); code != 0 {
		t.Fatalf("exit = %d, want 0 (empty manifest is valid)", code)
	}
	if !strings.Contains(out.String(), "no components") {
		t.Errorf("empty manifest must report no components; got:\n%s", out.String())
	}
}

// jsonEntry mirrors the render shape for decoding `--output=json`.
type jsonEntry struct {
	Name        string `json:"name"`
	Cwd         string `json:"cwd"`
	Description string `json:"description"`
}

// WK-08 + json: `--output=json` renders a bare array of {name, cwd, description} in file order, with
// cwd the EFFECTIVE ResolveCwd value (the same value the human columns show) — NOT the raw manifest
// cwd. frontend's explicit cwd (apps/web ≠ its key) and backend's default (key as subfolder) both
// resolve under the repo root.
func TestRunListJSONRendersComponents(t *testing.T) {
	d, out, _ := depsNoRunner(introspectYAML)
	if code := RunList(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}

	// Single-word lowercase keys, no camelCase transform.
	raw := out.String()
	for _, key := range []string{`"name":`, `"cwd":`, `"description":`} {
		if !strings.Contains(raw, key) {
			t.Errorf("JSON output missing lowercase key %s; got:\n%s", key, raw)
		}
	}

	var got []jsonEntry
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("output is not a JSON array: %v; got:\n%s", err, raw)
	}
	want := []jsonEntry{
		{"root", "/repo", "the repo itself"},
		{"frontend", "/repo/apps/web", "the web app"},
		{"backend", "/repo/backend", "the api"},
	}
	if len(got) != len(want) {
		t.Fatalf("got %d entries, want %d; got:\n%s", len(got), len(want), raw)
	}
	for i, w := range want {
		if got[i] != w {
			t.Errorf("entry %d = %+v, want %+v", i, got[i], w)
		}
	}
}

// An empty manifest under --output=json emits the bare JSON array `[]` (exit 0), NOT the human "no
// components" line.
func TestRunListJSONEmptyManifest(t *testing.T) {
	d, out, _ := depsNoRunner("# no components\n")
	if code := RunList(d, true); code != 0 {
		t.Fatalf("exit = %d, want 0 (empty manifest is valid)", code)
	}
	if got := strings.TrimSpace(out.String()); got != "[]" {
		t.Errorf("empty manifest --output=json = %q, want %q", got, "[]")
	}
	if strings.Contains(out.String(), "no components") {
		t.Errorf("empty manifest --output=json leaked the human line; got:\n%s", out.String())
	}
}

// WK-14 parity: an absent manifest under --output=json still fails loudly and non-zero — it does NOT
// emit `[]` exit 0. The loud error goes to stderr; stdout stays empty (no `[]`).
func TestRunListJSONAbsentFile(t *testing.T) {
	d, out, errb := depsAbsent()
	if code := RunList(d, true); code != exitError {
		t.Fatalf("exit = %d, want %d (absent file, WK-14 parity)", code, exitError)
	}
	if out.String() != "" {
		t.Errorf("absent-file --output=json must NOT write stdout (no `[]`); got stdout:\n%s", out.String())
	}
	if !strings.Contains(errb.String(), "not set up") || !strings.Contains(errb.String(), "found in /repo") {
		t.Errorf("absent-file --output=json must keep the loud error naming the directory searched; got stderr:\n%s", errb.String())
	}
}

// A malformed manifest under --output=json is the shared loud, non-zero error (parity across formats).
func TestRunListJSONMalformedFile(t *testing.T) {
	d, out, errb := depsNoRunner("projects:\n  root:\n    bogus: x\n")
	if code := RunList(d, true); code != exitError {
		t.Fatalf("exit = %d, want %d (malformed file)", code, exitError)
	}
	if out.String() != "" {
		t.Errorf("malformed --output=json wrote to stdout; want the error on stderr only; got stdout:\n%s", out.String())
	}
	if !strings.Contains(errb.String(), "malformed .kubecoder/project.yaml") {
		t.Errorf("malformed --output=json error must be clear; got:\n%s", errb.String())
	}
}

// WK-09: `info` prints the verb-keyed inverse map: a header, then one line per verb naming exactly
// the components that implement it (file order), with no usage/flag prose.
func TestRunInfoVerbKeyedMap(t *testing.T) {
	d, out, _ := depsNoRunner(introspectYAML)
	if code := RunInfo(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	got := out.String()

	if !strings.Contains(got, "project build and test automation:") {
		t.Errorf("info missing the automation header; got:\n%s", got)
	}

	setupLine := lineFor(t, got, "- setup:")
	if !strings.Contains(setupLine, "root") {
		t.Errorf("setup line must list root; got: %q", setupLine)
	}
	// root implements ONLY setup — it must not leak onto any other verb line.
	for _, prefix := range []string{"- build:", "- test:", "- lint:"} {
		if strings.Contains(lineFor(t, got, prefix), "root") {
			t.Errorf("root (setup-only) leaked onto %q line: %q", prefix, lineFor(t, got, prefix))
		}
	}

	buildLine := lineFor(t, got, "- build:")
	if !strings.Contains(buildLine, "frontend") || !strings.Contains(buildLine, "backend") {
		t.Errorf("build line must list frontend AND backend; got: %q", buildLine)
	}
	// build components appear in file order (frontend before backend).
	if strings.Index(buildLine, "frontend") > strings.Index(buildLine, "backend") {
		t.Errorf("build line not in file order (frontend before backend); got: %q", buildLine)
	}

	testLine := lineFor(t, got, "- test:")
	if !strings.Contains(testLine, "frontend") || !strings.Contains(testLine, "backend") {
		t.Errorf("test line must list frontend AND backend; got: %q", testLine)
	}

	// lint is implemented ONLY by frontend — backend must not appear on the lint line.
	lintLine := lineFor(t, got, "- lint:")
	if !strings.Contains(lintLine, "frontend") {
		t.Errorf("lint line must list frontend; got: %q", lintLine)
	}
	if strings.Contains(lintLine, "backend") {
		t.Errorf("backend (no lint) must not appear on the lint line; got: %q", lintLine)
	}

	// Deliberately spare: no usage prose, no flag docs.
	for _, banned := range []string{"Usage:", "--help", "--project", "--verbose", "-v"} {
		if strings.Contains(got, banned) {
			t.Errorf("info must be spare (no usage/flag prose), but contains %q; got:\n%s", banned, got)
		}
	}
}

// A verb no component implements is omitted from the info map (terser than an empty line): a
// setup-only manifest shows the setup line and none of build/test/lint.
func TestRunInfoOmitsUnimplementedVerb(t *testing.T) {
	d, out, _ := depsNoRunner("projects:\n  root:\n    setup: a\n")
	if code := RunInfo(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	got := out.String()
	if !strings.Contains(got, "- setup:") {
		t.Errorf("setup-only manifest must still show the setup line; got:\n%s", got)
	}
	for _, prefix := range []string{"- build:", "- test:", "- lint:"} {
		if strings.Contains(got, prefix) {
			t.Errorf("unimplemented verb %q must be omitted; got:\n%s", prefix, got)
		}
	}
}

// WK-10: an absent manifest makes `info` report plainly on stdout and exit 0 — the sole exit-0
// on-absent verb.
func TestRunInfoAbsentFileExitsZero(t *testing.T) {
	d, out, errb := depsAbsent()
	if code := RunInfo(d); code != 0 {
		t.Fatalf("exit = %d, want 0 (info treats absence as normal, WK-10)", code)
	}
	if errb.String() != "" {
		t.Errorf("absent-file info wrote to stderr; the report belongs on stdout; got stderr:\n%s", errb.String())
	}
	msg := out.String()
	want := "This project is not set up: no .kubecoder/project.yaml found in /repo, so no build/test automation is configured.\n"
	if msg != want {
		t.Errorf("absent-file info = %q, want %q (a plain report naming the directory searched)", msg, want)
	}
	// It must NOT read as a broken command — no cryptic error, no "malformed".
	if strings.Contains(msg, "malformed") || strings.Contains(msg, "error") {
		t.Errorf("absent-file info must not look like a crash; got:\n%s", msg)
	}
}

// A malformed manifest is a loud, non-zero error for `info` (distinct from the absent exit-0 case).
func TestRunInfoMalformedFile(t *testing.T) {
	d, _, errb := depsNoRunner("projects:\n  root:\n    bogus: x\n")
	if code := RunInfo(d); code != exitError {
		t.Fatalf("exit = %d, want %d (malformed file)", code, exitError)
	}
	if !strings.Contains(errb.String(), "malformed .kubecoder/project.yaml") {
		t.Errorf("malformed-file info error must be clear; got:\n%s", errb.String())
	}
}

// A present manifest that declares no runnable verb still exits 0, with a plain note (not a bare
// header).
func TestRunInfoPresentButNoAutomation(t *testing.T) {
	d, out, _ := depsNoRunner("projects:\n  root:\n    description: just metadata\n")
	if code := RunInfo(d); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	got := out.String()
	if !strings.Contains(got, "project build and test automation:") {
		t.Errorf("header must still print; got:\n%s", got)
	}
	if !strings.Contains(got, "no build/test automation declared") {
		t.Errorf("present-but-empty info must note there is no automation; got:\n%s", got)
	}
}

// The info header names the repo from the process cwd basename (matching the slice sketch's
// "KubeCoder …"), with a generic fallback for a rootless pwd.
func TestInfoHeaderNamesRepo(t *testing.T) {
	if got := infoHeader("/work/KubeCoder"); got != "KubeCoder project build and test automation:" {
		t.Errorf("infoHeader(/work/KubeCoder) = %q", got)
	}
	for _, pwd := range []string{"", ".", "/"} {
		if got := infoHeader(pwd); !strings.Contains(got, "build and test automation:") || strings.HasPrefix(got, " ") {
			t.Errorf("infoHeader(%q) = %q, want a clean generic header", pwd, got)
		}
	}
}
