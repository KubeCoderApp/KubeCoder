#!/usr/bin/env bash
#
# package-extension.sh [version]
#
# Packages the sibling vscode-extension/ subproject into the image-staging asset at
# worker/build/extension.vsix (slice 034 / D121). This is the SINGLE source CI invokes; it must run
# before stage('Build kubecoder-vsix') — NOT before the worker image build, which carries no vsix:
# the extension ships as its own scratch image, whose vscode-extension/Dockerfile COPYs this file to
# that image's root. The worker locates it at runtime relative to its own executable, so a dev
# `go build` / `go test` needs no vsix (the resolver simply reports it absent and the tunnel omits
# --install-extension).
#
# The extension is TypeScript, so packaging COMPILES it: vsce fires the manifest's
# vscode:prepublish hook (npm run compile -> tsc -p .), and the npm ci below is what puts tsc in
# place. Nothing here has to name the compiler.
#
#   - No arg  → packages the committed package.json version (0.0.1), leaving package.json clean.
#   - <version> (e.g. CI's 0.0.${BUILD_NUMBER}) → packages at that version WITHOUT bumping or
#     git-tagging (the --no-update-package-json / --no-git-tag-version flags are only valid WHEN a
#     version arg is given, so they are passed only on that branch).
#
# Resolves all paths from the script's own location so it runs correctly from any cwd / from CI.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
worker_dir="$(cd "${script_dir}/.." && pwd)"
repo_dir="$(cd "${worker_dir}/.." && pwd)"
ext_dir="${repo_dir}/vscode-extension"
out_path="${worker_dir}/build/extension.vsix"

if [[ ! -d "${ext_dir}" ]]; then
  echo "package-extension.sh: vscode-extension not found at ${ext_dir}" >&2
  exit 1
fi

version="${1:-}"

echo "package-extension.sh: installing extension dependencies, compiler included (${ext_dir})" >&2
npm --prefix "${ext_dir}" ci

mkdir -p "$(dirname "${out_path}")"

vsce="${ext_dir}/node_modules/.bin/vsce"

echo "package-extension.sh: packaging -> ${out_path}" >&2
# vsce packages its working directory; run it from the extension dir with an absolute -o output.
if [[ -n "${version}" ]]; then
  # A version arg → set it for this package only, never touching package.json or git.
  (cd "${ext_dir}" && "${vsce}" package "${version}" \
    --no-update-package-json \
    --no-git-tag-version \
    -o "${out_path}")
else
  # No arg → package the committed version verbatim (the version-only flags are invalid here).
  (cd "${ext_dir}" && "${vsce}" package -o "${out_path}")
fi

echo "package-extension.sh: wrote ${out_path}" >&2
