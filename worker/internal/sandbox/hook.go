package sandbox

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

// HookCommand is the `kc` command the write-scope hook runs as.
const HookCommand = "sandbox-hook"

// HookMatcher is the PreToolUse matcher a boxed turn registers the hook under: the file tools whose
// target is a path.
const HookMatcher = "Write|Edit|MultiEdit|NotebookEdit"

// The hook's exit codes, as Claude Code reads a PreToolUse hook's: 0 lets the call through, 2 denies
// it with stderr as the reason, and any other is a hook error the call runs past.
const (
	hookAllow = 0
	hookError = 1
	hookDeny  = 2
)

// maxSymlinks is the kernel's own bound on the symlinks one path resolution follows (ELOOP).
const maxSymlinks = 40

// hookPayload is what the hook reads of a PreToolUse payload.
type hookPayload struct {
	Cwd       string `json:"cwd"`
	ToolName  string `json:"tool_name"`
	ToolInput struct {
		FilePath     string `json:"file_path"`
		NotebookPath string `json:"notebook_path"`
	} `json:"tool_input"`
}

// RunHook is the write-scope hook: it decides the PreToolUse payload on stdin against scopeJSON, the
// ScopeEnvVar value, and returns the hook's exit code, a denial's reason written to stderr. With no
// scope it lets the call through without reading stdin.
func RunHook(stdin io.Reader, stderr io.Writer, scopeJSON string) int {
	if scopeJSON == "" {
		return hookAllow
	}
	reason, err := decide(stdin, scopeJSON)
	if err != nil {
		_, _ = fmt.Fprintf(stderr, "kc %s: %v\n", HookCommand, err)
		return hookError
	}
	if reason == "" {
		return hookAllow
	}
	_, _ = fmt.Fprintln(stderr, reason)
	return hookDeny
}

func decide(stdin io.Reader, scopeJSON string) (string, error) {
	var scope Scope
	if err := json.Unmarshal([]byte(scopeJSON), &scope); err != nil {
		return "", fmt.Errorf("read %s: %w", ScopeEnvVar, err)
	}
	payload, err := io.ReadAll(stdin)
	if err != nil {
		return "", fmt.Errorf("read the hook payload: %w", err)
	}
	return checkWrite(payload, scope)
}

// checkWrite decides one PreToolUse payload against scope: "" lets the call through, anything else is
// the reason it is denied. The target is a file tool's file_path, or NotebookEdit's notebook_path;
// any other tool is let through.
func checkWrite(payload []byte, scope Scope) (string, error) {
	var p hookPayload
	if err := json.Unmarshal(payload, &p); err != nil {
		return "", fmt.Errorf("read the hook payload: %w", err)
	}
	var target string
	switch p.ToolName {
	case "Write", "Edit", "MultiEdit":
		target = p.ToolInput.FilePath
	case "NotebookEdit":
		target = p.ToolInput.NotebookPath
	default:
		return "", nil
	}
	if target == "" {
		return "", fmt.Errorf("the %s call names no file", p.ToolName)
	}
	path := target
	if !filepath.IsAbs(path) {
		if !filepath.IsAbs(p.Cwd) {
			return "", fmt.Errorf("the %s call names the relative path %s and the payload no absolute cwd", p.ToolName, target)
		}
		path = filepath.Join(p.Cwd, path)
	}
	resolved, err := resolveTarget(path)
	if err != nil {
		return "", fmt.Errorf("resolve %s: %w", target, err)
	}
	if scope.AllowsWrite(resolved) {
		return "", nil
	}
	subject := resolved
	if filepath.Clean(path) != resolved {
		subject = fmt.Sprintf("%s (resolving to %s)", target, resolved)
	}
	return denial(subject, scope), nil
}

// denial is the reason the agent reads for a write outside scope.
func denial(subject string, scope Scope) string {
	var b strings.Builder
	fmt.Fprintf(&b, "Refused before it ran: %s is outside this sandboxed session's write scope.\n", subject)
	fmt.Fprintf(&b, "Writable roots: %s\n", strings.Join(scope.Writable, ", "))
	if len(scope.ReadOnly) > 0 {
		fmt.Fprintf(&b, "Read-only roots: %s\n", strings.Join(scope.ReadOnly, ", "))
	}
	b.WriteString("A path is writable when the deepest root enclosing it is a writable one.")
	return b.String()
}

// resolveTarget is where a write to the absolute path lands: every symlink among its existing
// components followed, the last included — a write through a dangling link creates its target — and
// the components that do not exist yet kept as given. A `..` steps out of what the components before
// it resolved to, as the kernel's walk does.
func resolveTarget(path string) (string, error) {
	resolved := "/"
	pending := components(path)
	links := 0
	for len(pending) > 0 {
		name := pending[0]
		pending = pending[1:]
		switch name {
		case ".":
			continue
		case "..":
			resolved = filepath.Dir(resolved)
			continue
		}
		next := filepath.Join(resolved, name)
		info, err := os.Lstat(next)
		if errors.Is(err, fs.ErrNotExist) {
			return filepath.Join(append([]string{next}, pending...)...), nil
		}
		if err != nil {
			return "", err
		}
		if info.Mode()&fs.ModeSymlink == 0 {
			resolved = next
			continue
		}
		if links++; links > maxSymlinks {
			return "", fmt.Errorf("more than %d symbolic links", maxSymlinks)
		}
		link, err := os.Readlink(next)
		if err != nil {
			return "", err
		}
		if filepath.IsAbs(link) {
			resolved = "/"
		}
		pending = append(components(link), pending...)
	}
	return resolved, nil
}

// components splits a path into its names, empty ones dropped.
func components(path string) []string {
	return strings.FieldsFunc(path, func(r rune) bool { return r == '/' })
}
