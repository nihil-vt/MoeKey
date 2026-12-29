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

shell_single_quote() {
  local escaped
  escaped=$(printf '%s' "$1" | sed "s/'/'\\\\''/g")
  printf "'%s'" "$escaped"
}

path_target() {
  local shell_name
  shell_name=$(basename "${SHELL:-bash}")
  case "$shell_name" in
    zsh) printf '%s/.zshrc' "${ZDOTDIR:-$HOME}" ;;
    fish) printf '%s/fish/conf.d/moekey-path.fish' "${XDG_CONFIG_HOME:-$HOME/.config}" ;;
    bash)
      if [ ! -f "$HOME/.bashrc" ] && [ -f "$HOME/.bash_profile" ]; then
        printf '%s/.bash_profile' "$HOME"
      else
        printf '%s/.bashrc' "$HOME"
      fi
      ;;
    *) printf '%s/.profile' "$HOME" ;;
  esac
}

path_snippet_for() {
  local rc="$1"
  local quoted
  quoted=$(shell_single_quote "$BIN_DIR")
  case "$rc" in
    *.fish)
      printf 'fish_add_path %s' "$quoted"
      ;;
    *)
      printf 'export PATH=%s:"$PATH"' "$quoted"
      ;;
  esac
}

add_to_path_file() {
  local rc="$1"
  local snippet
  snippet=$(path_snippet_for "$rc")
  mkdir -p "$(dirname "$rc")"
  if [ -f "$rc" ] && grep -Fq '# >>> MoeKey PATH >>>' "$rc"; then
    return 1
  fi
  {
    if [ -s "$rc" ]; then
      printf '\n'
    fi
    printf '# >>> MoeKey PATH >>>\n'
    printf '%s\n' "$snippet"
    printf '# <<< MoeKey PATH <<<\n'
  } >>"$rc"
  return 0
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
rc_file=$(path_target)
add_path=0
case "${MOEKEY_ADD_TO_PATH:-ask}" in
  1|true|yes)
    add_path=1
    ;;
  0|false|no)
    add_path=0
    ;;
  *)
    if { exec 3<>/dev/tty; } 2>/dev/null; then
      if [ -f "$rc_file" ] && grep -Fq '# >>> MoeKey PATH >>>' "$rc_file"; then
        printf '%s is already configured in %s.\n' "$BIN_DIR" "$rc_file"
      else
        printf 'Add %s to PATH in %s? [Y/n]: ' "$BIN_DIR" "$rc_file" >&3
        IFS= read -r answer <&3 || answer=""
        case "$answer" in
          ""|y|Y|yes|YES) add_path=1 ;;
        esac
      fi
    fi
    ;;
esac

if [ "$add_path" = "1" ]; then
  if add_to_path_file "$rc_file"; then
    printf 'Added %s to PATH in %s.\n' "$BIN_DIR" "$rc_file"
    printf 'Restart your shell, or run:\n'
    printf '  export PATH=%s:"$PATH"\n' "$(shell_single_quote "$BIN_DIR")"
  else
    printf '%s is already configured in %s.\n' "$BIN_DIR" "$rc_file"
  fi
elif [ ! -f "$rc_file" ] || ! grep -Fq '# >>> MoeKey PATH >>>' "$rc_file"; then
  printf 'To run "moekey" directly in future shells, add %s to your PATH\n' "$BIN_DIR"
  if [ ! -t 0 ] && [ "${MOEKEY_ADD_TO_PATH:-ask}" = "ask" ]; then
    printf '(or rerun with MOEKEY_ADD_TO_PATH=1).\n'
  fi
fi

exec "$MANAGER" "$@"
