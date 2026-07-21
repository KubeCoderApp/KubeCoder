#!/usr/bin/env bash
#
# seed-dev-openbao.sh — seed the kubecoder@dev OpenBao leaves before the dev
# instance first deploys. Writes eso/prd/kubecoder/dev/* under the KV v2 mount
# `kv`, mirroring the prd leaves the dev ESO overlay reads. The dev and prd
# ExternalSecrets keep identical targetNames (namespace isolates them), so only
# the KV paths differ — this script fills the dev paths.
#
# PREREQUISITE: an already-authenticated `bao` session. Log in yourself first
# (BAO_ADDR + BAO_TOKEN in the environment); this script performs NO login and
# sources no login helper.
#
# Leaves written (mount kv, prefix eso/prd/kubecoder/dev/):
#   api-token       key `token`  — generated fresh
#   mcp-auth-token  key `token`  — generated fresh
#   callback-secret key `secret` — generated fresh
#   bot-token       key `token`  — operator-supplied (the distinct dev Telegram bot)
#   github-token    key `token`  — operator-supplied (a new dev GitHub classic PAT)
#   catalog         multi-key    — copied verbatim from eso/prd/kubecoder/prd/catalog
#
# The key/property name per leaf matches the prd leaf so ESO's `property:`
# lookups resolve (callback-secret uses `secret`, the rest use `token`).
# `samba-users` is NOT seeded: dev reuses the shared shared/samba/users leaf.
#
# Operator inputs (never generated, never committed) — supply each as an env
# var, or leave it unset in an interactive terminal to be prompted silently:
#   KC_DEV_BOT_TOKEN     the dev Telegram bot token
#   KC_DEV_GITHUB_TOKEN  a new dev GitHub classic PAT (ghp_…)
#
# Usage:
#   bao login …                        # you do this; not the script
#   scripts/seed-dev-openbao.sh        # seed for real
#   scripts/seed-dev-openbao.sh -n     # dry run: print the commands, contact nothing
#
# Idempotence & rotation: re-running OVERWRITES the dev leaves (KV v2 keeps the
# prior versions). The three generated tokens are FRESH on every run, so a
# re-run ROTATES them — any dev pod holding the old api/mcp/callback value must
# be restarted (kubectl rollout restart -n kubecoder-dev) to pick up the new one.
#
set -euo pipefail

MOUNT=kv
PRD_PREFIX=eso/prd/kubecoder/prd
DEV_PREFIX=eso/prd/kubecoder/dev
DRY_RUN=0

# leaf  key  source (gen | <env-var-name>). Single source of truth for both the
# real writes and the dry-run plan, so the two cannot drift.
single_leaves() {
  cat <<'EOF'
api-token       token  gen
mcp-auth-token  token  gen
callback-secret secret gen
bot-token       token  KC_DEV_BOT_TOKEN
github-token    token  KC_DEV_GITHUB_TOKEN
EOF
}

# Resolve an operator-supplied value from its env var, or prompt silently if the
# var is unset and we have a terminal. Sets INPUT_VALUE; returns 1 if empty.
require_input() {
  local name="$1" label="$2"
  INPUT_VALUE="${!name:-}"
  if [ -z "$INPUT_VALUE" ] && [ -t 0 ]; then
    read -rsp "Enter $label ($name): " INPUT_VALUE
    echo >&2
  fi
  [ -n "$INPUT_VALUE" ] || {
    echo "error: $label required — set \$$name, or run in a terminal to be prompted" >&2
    return 1
  }
}

print_plan() {
  echo "# dry run — commands that would run (secret values redacted; nothing is contacted):"
  echo "bao kv get -format=json -mount=$MOUNT $PRD_PREFIX/catalog | jq .data.data > \$WORK/catalog.json"
  echo "bao kv put -mount=$MOUNT $DEV_PREFIX/catalog @\$WORK/catalog.json"
  local leaf key src disp
  while read -r leaf key src; do
    [ -n "$leaf" ] || continue
    case "$src" in gen) disp="<generated>" ;; *) disp="<$src>" ;; esac
    printf "printf %%s '%s' | bao kv put -mount=%s %s %s=-\n" "$disp" "$MOUNT" "$DEV_PREFIX/$leaf" "$key"
  done < <(single_leaves)
}

while [ $# -gt 0 ]; do
  case "$1" in
    -n|--dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,/^set -euo/{/^set -euo/d;s/^#\{0,1\} \{0,1\}//;p}' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; echo "usage: $0 [-n|--dry-run]" >&2; exit 2 ;;
  esac
  shift
done

for tool in bao jq openssl; do
  command -v "$tool" >/dev/null || { echo "error: $tool not found on PATH" >&2; exit 1; }
done

if [ "$DRY_RUN" -eq 1 ]; then
  print_plan
  exit 0
fi

# --- resolve every value BEFORE any write, so a missing input or an unreadable
#     prd catalog aborts without leaving a partial dev path -------------------

require_input KC_DEV_BOT_TOKEN    "dev Telegram bot token"; BOT_TOKEN="$INPUT_VALUE"
require_input KC_DEV_GITHUB_TOKEN "new dev GitHub PAT";     GITHUB_TOKEN="$INPUT_VALUE"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
chmod 700 "$WORK"

# Read the prd catalog first — a failed read (unauthenticated / missing leaf)
# must abort before any dev leaf is written.
bao kv get -format=json -mount="$MOUNT" "$PRD_PREFIX/catalog" \
  | jq -e '.data.data' > "$WORK/catalog.json"

# --- write all six dev leaves ----------------------------------------------

bao kv put -mount="$MOUNT" "$DEV_PREFIX/catalog" @"$WORK/catalog.json" >/dev/null
echo "copied  kv/$PRD_PREFIX/catalog -> kv/$DEV_PREFIX/catalog"

while read -r leaf key src; do
  [ -n "$leaf" ] || continue
  case "$src" in
    gen)                 val=$(openssl rand -hex 32) ;;
    KC_DEV_BOT_TOKEN)    val="$BOT_TOKEN" ;;
    KC_DEV_GITHUB_TOKEN) val="$GITHUB_TOKEN" ;;
  esac
  printf '%s' "$val" | bao kv put -mount="$MOUNT" "$DEV_PREFIX/$leaf" "$key=-" >/dev/null
  echo "seeded  kv/$DEV_PREFIX/$leaf ($key)"
  unset val
done < <(single_leaves)

shred -u "$WORK/catalog.json"

echo "done — seeded 6 leaves under kv/$DEV_PREFIX/"
