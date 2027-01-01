package headless

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"

	"github.com/KubeCoderApp/KubeCoder/worker/internal/contracts"
	"github.com/KubeCoderApp/KubeCoder/worker/internal/sandbox"
)

// ErrSandboxUnavailable refuses a sandboxed create on a pod composed without the AppArmor profile
// the box's mounts need (env.json's sandboxAppArmorProfile is null). ErrInvalidScope refuses one
// whose scope cannot be resolved; it is wrapped with the cause and the path.
var (
	ErrSandboxUnavailable = errors.New("sandboxing is not enabled for this environment: its pod was composed without controllerConfig.sandboxAppArmorProfile; restart the environment once that key is set")
	ErrInvalidScope       = errors.New("invalid sandbox scope")
)

// IsSandboxUnavailable reports whether err is the no-profile refusal (409 capability-unavailable).
func IsSandboxUnavailable(err error) bool { return errors.Is(err, ErrSandboxUnavailable) }

// IsInvalidScope reports whether err is a scope refusal (400 validation-error).
func IsInvalidScope(err error) bool { return errors.Is(err, ErrInvalidScope) }

// tmpRoot is the writable root every box holds beside $HOME.
const tmpRoot = "/tmp"

// sandboxed reports whether a create asks for the box: any of the three sandbox knobs does.
func sandboxed(req contracts.HeadlessCreateRequest) bool {
	return req.Sandbox || len(req.SandboxWritableDirs) > 0 || req.SandboxReadOnlyCwd
}

// resolveScope is the write scope a create asks for, every root resolved through its symlinks — nil
// when the create asks for no box. The writable roots are $HOME, /tmp, the cwd unless
// sandboxReadOnlyCwd makes it the read-only root, and every sandboxWritableDirs entry, each of which
// must be an absolute path to an existing directory. A read-only cwd that is itself a writable root
// is refused.
func (e *Engine) resolveScope(req contracts.HeadlessCreateRequest, cwd string) (*sandbox.Scope, error) {
	if !sandboxed(req) {
		return nil, nil
	}
	if e.cfg.Env.SandboxAppArmorProfile == nil {
		return nil, ErrSandboxUnavailable
	}
	home, err := filepath.EvalSymlinks(e.cfg.Home)
	if err != nil {
		return nil, fmt.Errorf("resolve $HOME: %w", err)
	}
	tmp, err := filepath.EvalSymlinks(tmpRoot)
	if err != nil {
		return nil, fmt.Errorf("resolve %s: %w", tmpRoot, err)
	}
	cwdRoot, err := resolveDir(cwd)
	if err != nil {
		return nil, fmt.Errorf("%w: the cwd %q %w", ErrInvalidScope, cwd, err)
	}

	// Each writable root beside the cwd, with what put it there, so a conflict names its source.
	type namedRoot struct{ path, name string }
	others := []namedRoot{{home, "$HOME"}, {tmp, tmpRoot}}
	for _, dir := range req.SandboxWritableDirs {
		root, err := resolveDir(dir)
		if err != nil {
			return nil, fmt.Errorf("%w: sandboxWritableDirs entry %q %w", ErrInvalidScope, dir, err)
		}
		others = append(others, namedRoot{root, fmt.Sprintf("the sandboxWritableDirs entry %q", dir)})
	}

	var scope sandbox.Scope
	add := func(root string) {
		if !slices.Contains(scope.Writable, root) {
			scope.Writable = append(scope.Writable, root)
		}
	}
	if req.SandboxReadOnlyCwd {
		for _, r := range others {
			if r.path == cwdRoot {
				return nil, fmt.Errorf("%w: the read-only cwd %s is also a writable root, %s", ErrInvalidScope, cwdRoot, r.name)
			}
		}
		scope.ReadOnly = []string{cwdRoot}
	} else {
		add(cwdRoot)
	}
	for _, r := range others {
		add(r.path)
	}
	if err := scope.Validate(); err != nil {
		return nil, fmt.Errorf("%w: %w", ErrInvalidScope, err)
	}
	return &scope, nil
}

// resolveDir resolves an absolute path to the directory it names, its symlinks followed. The error
// completes a sentence naming the path.
func resolveDir(path string) (string, error) {
	if !filepath.IsAbs(path) {
		return "", errors.New("is not an absolute path")
	}
	resolved, err := filepath.EvalSymlinks(path)
	if errors.Is(err, fs.ErrNotExist) {
		return "", errors.New("does not exist")
	}
	if err != nil {
		return "", fmt.Errorf("cannot be resolved: %w", err)
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return "", fmt.Errorf("cannot be resolved: %w", err)
	}
	if !info.IsDir() {
		return "", errors.New("is not a directory")
	}
	return resolved, nil
}

// boxSettings is a boxed session's `--settings` value — claude takes the flag once — carrying the
// write-scope hook on the file tools beside the cross-session refusal, unless the session enabled
// cross-session messaging. The hook rides this value and never the managed settings, so it exists in
// boxed turns alone. Its command is the `kc` beside this binary's own executable, which a PATH the
// create passes through cannot re-point.
func boxSettings(enableCrossSessionMessaging bool) (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", fmt.Errorf("locate the sandbox hook: %w", err)
	}
	settings := map[string]any{}
	if !enableCrossSessionMessaging {
		if err := json.Unmarshal([]byte(crossSessionRefusalSettings), &settings); err != nil {
			return "", err
		}
	}
	settings["hooks"] = map[string]any{"PreToolUse": []any{map[string]any{
		"matcher": sandbox.HookMatcher,
		"hooks": []any{map[string]any{
			"type":    "command",
			"command": filepath.Join(filepath.Dir(exe), "kc") + " " + sandbox.HookCommand,
		}},
	}}}
	b, err := json.Marshal(settings)
	if err != nil {
		return "", err
	}
	return string(b), nil
}

// scopeEnvEntry is the NAME=VALUE entry that tells a boxed turn its scope.
func scopeEnvEntry(scope sandbox.Scope) (string, error) {
	b, err := json.Marshal(scope)
	if err != nil {
		return "", err
	}
	return sandbox.ScopeEnvVar + "=" + string(b), nil
}
