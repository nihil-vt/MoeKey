#!/usr/bin/env bash
# Bootstrap the MoeKey manager and run a command (default: install).
set -euo pipefail

REPO="${MOEKEY_REPO:-nihil-vt/MoeKey}"
REF="${MOEKEY_REF:-main}"
MANAGER_URL="https://raw.githubusercontent.com/${REPO}/${REF}/moekey"
BIN_DIR="${MOEKEY_BIN_DIR:-$HOME/.local/bin}"
MANAGER="$BIN_DIR/moekey"

die() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

command -v curl >/dev/null 2>&1 || die "curl is required."

umask 077
mkdir -p "$BIN_DIR"

tmp=$(mktemp "${TMPDIR:-/tmp}/moekey.XXXXXX")
cleanup() {
  rm -f -- "$tmp"
}
trap cleanup EXIT

curl -fsSL -o "$tmp" "$MANAGER_URL" ||
  die "Could not download the MoeKey manager from $MANAGER_URL"

grep -q '^# MoeKey installer and bot manager\.$' "$tmp" ||
  die "Downloaded manager script looks invalid; nothing was installed."

if [ -e "$MANAGER" ] && ! cmp -s "$tmp" "$MANAGER"; then
  if ! grep -q '^# MoeKey installer and bot manager\.$' "$MANAGER" 2>/dev/null; then
    die "$MANAGER already exists and is not a MoeKey manager script. Refusing to overwrite it."
  fi
fi

install -m 0755 "$tmp" "$MANAGER"

if [ "$#" -eq 0 ]; then
  set -- install
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) exec "$MANAGER" "$@" ;;
esac
printf 'Installed MoeKey manager at %s.\n' "$MANAGER"
printf 'To run "moekey" directly in future shells, add %s to your PATH.\n' "$BIN_DIR"
exec "$MANAGER" "$@"
