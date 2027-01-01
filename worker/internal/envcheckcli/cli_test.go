package envcheckcli

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/cliproblem"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
)

// fakeClient is a scripted controllerclient.ManifestCheckClient: it returns a canned answer and
// records what it was asked (and whether it was called at all — the local refusals assert it is NOT
// dialed).
type fakeClient struct {
	resp        controllerclient.LifecycleResponse
	calls       int
	gotEnvId    string
	gotRepo     string
	gotManifest string
}

func (f *fakeClient) CheckManifest(envId, repo, manifest string) controllerclient.LifecycleResponse {
	f.calls++
	f.gotEnvId, f.gotRepo, f.gotManifest = envId, repo, manifest
	return f.resp
}

const fileText = "cwd: KubeCoder\ntools:\n  - use: python\n"

// newDeps wires a fake client, buffer sinks, a file read that answers fileText for any path and a
// checkout whose origin is KubeCoder's.
func newDeps(resp controllerclient.LifecycleResponse) (Deps, *fakeClient, *bytes.Buffer, *bytes.Buffer) {
	var out, errb bytes.Buffer
	fc := &fakeClient{resp: resp}
	return Deps{
		EnvId:     "env-abc",
		Client:    fc,
		Out:       &out,
		Err:       &errb,
		ReadFile:  func(string) ([]byte, error) { return []byte(fileText), nil },
		OriginURL: func(string) (string, error) { return "https://github.com/KubeCoderApp/KubeCoder.git", nil },
	}, fc, &out, &errb
}

// The file's text goes to the controller unchanged, for this pod's own env, as the repository the
// checkout the file sits in names; a pass exits 0 and says which file passed as which repository.
func TestCheckSendsTheFilesTextAsTheRepositoryItsCheckoutNames(t *testing.T) {
	d, fc, out, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
	var readPath, originDir string
	d.ReadFile = func(path string) ([]byte, error) { readPath = path; return []byte(fileText), nil }
	d.OriginURL = func(dir string) (string, error) {
		originDir = dir
		return "https://github.com/KubeCoderApp/KubeCoder.git", nil
	}

	if code := Check(d, "/work/scratch/KubeCoder/.kubecoder/config.yaml"); code != 0 {
		t.Fatalf("exit = %d, want 0; Err:\n%s", code, errb.String())
	}
	if readPath != "/work/scratch/KubeCoder/.kubecoder/config.yaml" {
		t.Errorf("read %q, want the path as given", readPath)
	}
	if originDir != "/work/scratch/KubeCoder/.kubecoder" {
		t.Errorf("asked git about %q, want the directory holding the file", originDir)
	}
	if fc.calls != 1 || fc.gotEnvId != "env-abc" || fc.gotRepo != "KubeCoderApp/KubeCoder" || fc.gotManifest != fileText {
		t.Errorf("client called %d times with (%q, %q, %q)", fc.calls, fc.gotEnvId, fc.gotRepo, fc.gotManifest)
	}
	want := "check passed: /work/scratch/KubeCoder/.kubecoder/config.yaml composes as the configuration of KubeCoderApp/KubeCoder\n"
	if out.String() != want {
		t.Errorf("Out = %q, want %q", out.String(), want)
	}
	if errb.Len() != 0 {
		t.Errorf("Err must be empty on a pass; got:\n%s", errb.String())
	}
}

// A relative path is placed from the directory it resolves to.
func TestARelativePathIsPlacedFromItsAbsoluteDirectory(t *testing.T) {
	d, _, _, _ := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
	var originDir string
	d.OriginURL = func(dir string) (string, error) {
		originDir = dir
		return "https://github.com/KubeCoderApp/KubeCoder.git", nil
	}
	wd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}

	if code := Check(d, ".kubecoder/config.yaml"); code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if want := filepath.Join(wd, ".kubecoder"); originDir != want {
		t.Errorf("asked git about %q, want %q", originDir, want)
	}
}

// A refusal is restart's own: exit 3, led by the verb, with the controller's title and the whole
// composition error, and nothing on Out.
func TestARefusalPrintsTheControllersReasonAndExits3(t *testing.T) {
	for name, problem := range map[string]controllerclient.Problem{
		"422": {Document: true, Type: "validation-error", Title: "the environment's configuration was refused", Detail: "toolchain 'ghost' is not in the catalog"},
		"503": {Document: true, Type: "secret-catalog-unavailable", Title: "the secret catalog is unavailable", Detail: "kubecoder-secret-catalog could not be read"},
	} {
		t.Run(name, func(t *testing.T) {
			d, _, out, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleRefused, Problem: problem, HTTPStatus: 422})

			if code := Check(d, "config.yaml"); code != 3 {
				t.Fatalf("exit = %d, want 3", code)
			}
			want := "check refused: " + problem.Title + "\n" + problem.Detail + "\n"
			if errb.String() != want {
				t.Errorf("Err = %q, want %q", errb.String(), want)
			}
			if out.Len() != 0 {
				t.Errorf("Out must be empty on a refusal; got:\n%s", out.String())
			}
		})
	}
}

// The other outcomes map to the codes every controller-dialling kc command shares.
func TestTheOtherOutcomesExitAsEveryControllerVerbDoes(t *testing.T) {
	for name, tc := range map[string]struct {
		resp     controllerclient.LifecycleResponse
		wantCode int
		wantErr  string
	}{
		"403": {
			controllerclient.LifecycleResponse{Status: controllerclient.LifecycleForbidden, HTTPStatus: 403},
			4, "check forbidden",
		},
		"a 503 with no problem document": {
			controllerclient.LifecycleResponse{Status: controllerclient.LifecycleUnavailable, HTTPStatus: 503},
			5, "controller unreachable: " + cliproblem.Unavailable,
		},
		"no answer": {
			controllerclient.LifecycleResponse{Status: controllerclient.LifecycleTransport, Err: errors.New("dial tcp: connection refused")},
			5, "controller unreachable: dial tcp: connection refused",
		},
		"404": {
			controllerclient.LifecycleResponse{
				Status: controllerclient.LifecycleOther, HTTPStatus: 404,
				Problem: controllerclient.Problem{Document: true, Title: "environment not found"},
			},
			1, "check failed: environment not found",
		},
	} {
		t.Run(name, func(t *testing.T) {
			d, _, out, errb := newDeps(tc.resp)

			if code := Check(d, "config.yaml"); code != tc.wantCode {
				t.Fatalf("exit = %d, want %d", code, tc.wantCode)
			}
			if !strings.Contains(errb.String(), tc.wantErr) {
				t.Errorf("Err must contain %q; got:\n%s", tc.wantErr, errb.String())
			}
			if out.Len() != 0 {
				t.Errorf("Out must be empty; got:\n%s", out.String())
			}
		})
	}
}

// A missing precondition exits 1 with its message; nothing is read and the controller is not dialed.
func TestAPreconditionFailureExits1BeforeAnythingElse(t *testing.T) {
	var errb bytes.Buffer
	d := Deps{
		Err:      &errb,
		Out:      &bytes.Buffer{},
		LoadErr:  "kc env check is not configured for this pod: KUBECODER_ENV_TOKEN unset (broken or outdated pod)",
		ReadFile: func(string) ([]byte, error) { t.Error("the file was read"); return nil, nil },
	}

	if code := Check(d, "config.yaml"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "KUBECODER_ENV_TOKEN unset") {
		t.Errorf("Err must carry the precondition; got:\n%s", errb.String())
	}
}

// A file that cannot be read exits 1 naming it, and the controller is not dialed.
func TestAFileThatCannotBeReadExits1WithoutDialing(t *testing.T) {
	d, fc, _, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
	d.ReadFile = os.ReadFile
	missing := filepath.Join(t.TempDir(), "config.yaml")

	if code := Check(d, missing); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if !strings.Contains(errb.String(), "check failed: cannot read "+missing) {
		t.Errorf("Err must name the unreadable file; got:\n%s", errb.String())
	}
	if fc.calls != 0 {
		t.Errorf("the controller was dialed %d times, want 0", fc.calls)
	}
}

// A file git places in no checkout is refused in so many words, with git's own reason and what the
// verb needs, and the controller is not dialed.
func TestAFileInNoRepositoryIsRefusedWithoutDialing(t *testing.T) {
	d, fc, out, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
	d.OriginURL = func(string) (string, error) {
		return "", errors.New("fatal: not a git repository (or any of the parent directories): .git")
	}

	if code := Check(d, "/tmp/candidate.yaml"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	for _, want := range []string{
		"check refused: cannot place /tmp/candidate.yaml in a repository: fatal: not a git repository",
		"the git checkout it sits in, named owner/Name by that checkout's origin remote",
	} {
		if !strings.Contains(errb.String(), want) {
			t.Errorf("Err must contain %q; got:\n%s", want, errb.String())
		}
	}
	if fc.calls != 0 || out.Len() != 0 {
		t.Errorf("the controller was dialed %d times and Out holds %q; want neither", fc.calls, out.String())
	}
}

// A checkout whose origin names no owner/Name repository is refused the same way, and a credential in
// the remote's URL is not printed.
func TestAnOriginThatNamesNoRepositoryIsRefusedWithoutItsCredential(t *testing.T) {
	d, fc, _, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
	d.OriginURL = func(string) (string, error) {
		return "https://x-access-token:s3cr3t@git.example/group/sub/Name.git", nil
	}

	if code := Check(d, "/work/Name/.kubecoder/config.yaml"); code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	want := "cannot place /work/Name/.kubecoder/config.yaml in a repository: its checkout's origin remote, " +
		"https://git.example/group/sub/Name.git, does not name an owner/Name repository"
	if !strings.Contains(errb.String(), want) {
		t.Errorf("Err must contain %q; got:\n%s", want, errb.String())
	}
	if strings.Contains(errb.String(), "s3cr3t") {
		t.Errorf("Err prints the remote's credential:\n%s", errb.String())
	}
	if fc.calls != 0 {
		t.Errorf("the controller was dialed %d times, want 0", fc.calls)
	}
}

func TestRepoFromRemote(t *testing.T) {
	for remote, want := range map[string]string{
		"https://github.com/KubeCoderApp/KubeCoder.git":           "KubeCoderApp/KubeCoder",
		"https://github.com/KubeCoderApp/KubeCoder":               "KubeCoderApp/KubeCoder",
		"https://github.com/KubeCoderApp/KubeCoder/":              "KubeCoderApp/KubeCoder",
		"https://x-access-token:tok@github.com/pvginkel/Repo.git": "pvginkel/Repo",
		"ssh://git@github.com/KubeCoderApp/KubeCoder.git":         "KubeCoderApp/KubeCoder",
		"git@github.com:KubeCoderApp/KubeCoder.git":               "KubeCoderApp/KubeCoder",
		"github.com:KubeCoderApp/KubeCoder":                       "KubeCoderApp/KubeCoder",
		"https://github.com/KubeCoder.git":                        "",
		"https://git.example/group/sub/Name.git":                  "",
		"https://github.com/":                                     "",
		"git@github.com:KubeCoder.git":                            "",
		"/srv/git/KubeCoderApp/KubeCoder.git":                     "",
		"../KubeCoder":                                            "",
		"file:///KubeCoderApp/KubeCoder.git":                      "",
		"":                                                        "",
	} {
		got, ok := repoFromRemote(remote)
		if got != want || ok != (want != "") {
			t.Errorf("repoFromRemote(%q) = (%q, %v), want %q", remote, got, ok, want)
		}
	}
}

// git runs one git command in dir, isolated from the machine's own configuration.
func git(t *testing.T, dir string, args ...string) {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
	cmd.Env = append(os.Environ(), "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_SYSTEM=/dev/null")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	}
}

// The production seams against real files and a real checkout: a file in a clone of another
// repository is sent as that repository, from a subdirectory of the checkout; one in a checkout
// with no origin, and one in no checkout at all, are refused before the controller is dialed.
func TestTheRealSeamsPlaceAFileByItsCheckoutsOrigin(t *testing.T) {
	root := t.TempDir()
	t.Setenv("GIT_CEILING_DIRECTORIES", root)

	clone := filepath.Join(root, "KubeCoderTestRepo")
	if err := os.MkdirAll(filepath.Join(clone, ".kubecoder"), 0o755); err != nil {
		t.Fatal(err)
	}
	git(t, clone, "init", "-q")
	git(t, clone, "remote", "add", "origin", "https://github.com/pvginkel/KubeCoderTestRepo.git")
	inClone := filepath.Join(clone, ".kubecoder", "config.yaml")

	noOrigin := filepath.Join(root, "Scratch")
	if err := os.MkdirAll(noOrigin, 0o755); err != nil {
		t.Fatal(err)
	}
	git(t, noOrigin, "init", "-q")
	inNoOrigin := filepath.Join(noOrigin, "config.yaml")

	inNoCheckout := filepath.Join(root, "config.yaml")
	for _, path := range []string{inClone, inNoOrigin, inNoCheckout} {
		if err := os.WriteFile(path, []byte(fileText), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("a clone", func(t *testing.T) {
		d, fc, _, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
		d.ReadFile, d.OriginURL = os.ReadFile, gitOriginURL

		if code := Check(d, inClone); code != 0 {
			t.Fatalf("exit = %d, want 0; Err:\n%s", code, errb.String())
		}
		if fc.gotRepo != "pvginkel/KubeCoderTestRepo" || fc.gotManifest != fileText {
			t.Errorf("sent (%q, %q), want the clone's repository and the file's text", fc.gotRepo, fc.gotManifest)
		}
	})
	for name, tc := range map[string]struct{ path, gitSays string }{
		"a checkout with no origin": {inNoOrigin, "origin"},
		"no checkout":               {inNoCheckout, "not a git repository"},
	} {
		t.Run(name, func(t *testing.T) {
			d, fc, _, errb := newDeps(controllerclient.LifecycleResponse{Status: controllerclient.LifecycleOK})
			d.ReadFile, d.OriginURL = os.ReadFile, gitOriginURL

			if code := Check(d, tc.path); code != 1 {
				t.Fatalf("exit = %d, want 1", code)
			}
			if !strings.Contains(errb.String(), "check refused: cannot place "+tc.path+" in a repository: ") ||
				!strings.Contains(errb.String(), tc.gitSays) {
				t.Errorf("Err must refuse %s with git's reason (%q); got:\n%s", tc.path, tc.gitSays, errb.String())
			}
			if fc.calls != 0 {
				t.Errorf("the controller was dialed %d times, want 0", fc.calls)
			}
		})
	}
}
