// Package envcheckcli is the testable decision/output/exit-mapping logic for `kc env check <file>`:
// it sends a `.kubecoder/config.yaml` to the controller's manifest check, which runs the composition
// `kc env restart` runs before it stops anything, and reports the answer. It is a short-lived
// foreground CLI process, off the worker server's serve path, and a THIN client: the controller owns
// the check (D043). It prints to Out/Err (never slog) and returns a process exit code; it NEVER
// calls os.Exit.
//
// The file is checked as the configuration of the repository it belongs to: the git checkout it
// sits in, named by that checkout's `origin` remote. A file that has none is refused here, before
// the controller is dialed.
//
// Exit codes are `kc env restart`'s (lifecyclecli): 0 the file composes, 3 a refusal, 4 a 403, 5
// unreachable, 1 a fatal precondition, a file that cannot be read or placed in a repository, or any
// other status.
package envcheckcli

import (
	"fmt"
	"io"
	"net/url"
	"path/filepath"
	"strings"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/controllerclient"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/lifecyclecli"
)

// Deps are the injectable seams Check depends on. Production wires real seams (NewDeps); tests inject
// a faked client, buffer writers and scripted file and git reads.
type Deps struct {
	// EnvId is the pod's OWN env-id (the mounted env config): the {env-id} of the route, which the
	// controller refuses for any other env's token.
	EnvId string
	// Client is the outbound surface-① client. It is nil when LoadErr != "".
	Client controllerclient.ManifestCheckClient
	// Out is the acceptance sink (exit 0 only). Err is every non-zero exit's sink.
	Out io.Writer
	Err io.Writer
	// LoadErr carries a fatal precondition failure resolved at construction (NewDeps). Empty string
	// means "preconditions OK"; a non-empty one maps to exit 1.
	LoadErr string
	// ReadFile reads the file to check.
	ReadFile func(path string) ([]byte, error)
	// OriginURL is the URL of the `origin` remote of the git checkout holding dir. Its error is
	// git's own words: no checkout there, or a checkout with no such remote.
	OriginURL func(dir string) (string, error)
}

// Check runs the composition check on the file at path and returns the exit code.
func Check(d Deps, path string) int {
	if d.LoadErr != "" {
		fmt.Fprintln(d.Err, d.LoadErr)
		return 1
	}
	text, err := d.ReadFile(path)
	if err != nil {
		fmt.Fprintf(d.Err, "check failed: cannot read %s: %v\n", path, err)
		return 1
	}
	repo, err := repoOf(d, path)
	if err != nil {
		fmt.Fprintf(d.Err, "check refused: cannot place %s in a repository: %v\n", path, err)
		fmt.Fprintln(d.Err, "kc env check checks a file as the configuration of the repository it belongs to: "+
			"the git checkout it sits in, named owner/Name by that checkout's origin remote.")
		return 1
	}

	res := d.Client.CheckManifest(d.EnvId, repo, string(text))
	if res.Status == controllerclient.LifecycleOK {
		fmt.Fprintf(d.Out, "check passed: %s composes as the configuration of %s\n", path, repo)
		return 0
	}
	return lifecyclecli.Failure(d.Err, "check", res)
}

// repoOf names the repository the file at path belongs to, as owner/Name.
func repoOf(d Deps, path string) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	remote, err := d.OriginURL(filepath.Dir(abs))
	if err != nil {
		return "", err
	}
	repo, ok := repoFromRemote(remote)
	if !ok {
		return "", fmt.Errorf("its checkout's origin remote, %s, does not name an owner/Name repository", printableRemote(remote))
	}
	return repo, nil
}

// repoFromRemote reads owner/Name off a git remote URL: a URL with a scheme and a host
// (https://host/owner/Name.git) or the scp-like form ([user@]host:owner/Name.git), whose path is
// exactly those two segments, the `.git` suffix and a trailing slash aside. Anything else, a local
// path included, names no such repository.
func repoFromRemote(remote string) (string, bool) {
	path, ok := remotePath(remote)
	if !ok {
		return "", false
	}
	path = strings.TrimSuffix(strings.Trim(path, "/"), ".git")
	owner, name, ok := strings.Cut(path, "/")
	if !ok || owner == "" || name == "" || strings.Contains(name, "/") {
		return "", false
	}
	return owner + "/" + name, true
}

func remotePath(remote string) (string, bool) {
	if u, err := url.Parse(remote); err == nil && u.Scheme != "" && u.Host != "" {
		return u.Path, true
	}
	// A scheme with no host (file:///srv/git/Name.git) is a local path, not the scp-like form.
	host, path, ok := strings.Cut(remote, ":")
	if !ok || host == "" || strings.Contains(host, "/") || strings.HasPrefix(path, "//") {
		return "", false
	}
	return path, true
}

// printableRemote is the remote as a message may show it: a URL's userinfo, where a token can sit,
// is left out.
func printableRemote(remote string) string {
	if u, err := url.Parse(remote); err == nil && u.Scheme != "" && u.Host != "" {
		u.User = nil
		return u.String()
	}
	return remote
}
