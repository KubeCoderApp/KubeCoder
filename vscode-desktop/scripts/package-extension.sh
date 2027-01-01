#!/usr/bin/env bash
#
# package-extension.sh [version]
#
# Packages the desktop VS Code extension (slice 181) into the image-staging directory
# vscode-desktop/build/, together with the version manifest its self-update reads. This is the
# SINGLE source CI invokes, and the same command `kc project build --project vscode-desktop` runs.
#
# It must run BEFORE stage('Build kubecoder-manual'): the manual image COPYs this whole directory,
# and at its start the container writes the package it serves from it, with its instance's address in
# the two settings that hold the example one here (manual/docker-entrypoint.d/). The controller pod's
# ingress routes /desktop/ there. A manual image built with no prior packaging run hard-fails at that
# COPY.
#
# The extension is TypeScript, so packaging COMPILES it: vsce fires the manifest's
# vscode:prepublish hook (npm run compile -> tsc -p .), and the npm ci below is what puts tsc in
# place. Nothing here has to name the compiler.
#
#   - No arg  → packages the committed package.json version (0.0.1).
#   - <version> (e.g. CI's 0.0.${BUILD_NUMBER}) → packages at that version. package.json is never
#     bumped and no git tag is written (--no-update-package-json / --no-git-tag-version), so a
#     build stamps a distinct, upgrade-triggering version while leaving the tree clean.
#
# Resolves all paths from the script's own location so it runs correctly from any cwd / from CI.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ext_dir="$(cd "${script_dir}/.." && pwd)"
build_dir="${ext_dir}/build"

# The published layout — the SINGLE source of these three names. manual/Dockerfile COPYs build_dir,
# the manual container serves it from the site root as `${publish_dir}`, controller/ingress/nginx.conf
# routes /${publish_dir}/ there, and test/publish.test.ts holds those files to the names below.
publish_dir="desktop"
vsix_name="kubecoder-desktop.vsix"
manifest_name="latest.json"

version="${1:-}"

echo "package-extension.sh: installing extension dependencies, compiler included (${ext_dir})" >&2
npm --prefix "${ext_dir}" ci

# The committed version is the fallback, resolved here rather than left to vsce, because the
# manifest below has to state the version that was actually packaged.
if [[ -z "${version}" ]]; then
  version="$(node -p "require('${ext_dir}/package.json').version")"
fi

# A CI workspace persists between builds; the whole directory is COPYed into the image, so it is
# rebuilt from empty rather than written over.
rm -rf "${build_dir}"
mkdir -p "${build_dir}"

vsce="${ext_dir}/node_modules/.bin/vsce"

echo "package-extension.sh: packaging ${version} -> ${build_dir}/${vsix_name}" >&2
# vsce packages its working directory; run it from the extension dir with an absolute -o output.
(cd "${ext_dir}" && "${vsce}" package "${version}" \
  --no-update-package-json \
  --no-git-tag-version \
  -o "${build_dir}/${vsix_name}")

# The version manifest the extension's self-update polls. `url` is resolved against the manifest's
# OWN url, so the served directory carries no copy of its public prefix and stays relocatable by
# changing the ingress location alone.
cat > "${build_dir}/${manifest_name}" <<JSON
{
  "version": "${version}",
  "url": "${vsix_name}"
}
JSON

echo "package-extension.sh: wrote ${build_dir}/${manifest_name} (published at /${publish_dir}/)" >&2
