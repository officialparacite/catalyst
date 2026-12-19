#!/usr/bin/env bash
# snapshot.sh: copies this computer's own files into linux/, so the repo holds
# the setup as it is today. Run it after changing your keys, Neovim or
# Hyprland config, look at `git status`, then commit.
#
#   ./snapshot.sh            copy them in
#   ./snapshot.sh --dry-run  only say what differs
#
# What it takes: Herdr's keys.json (unless it's already the link into this
# repo) and settings.json, ~/.config/nvim (without backups and logs),
# ~/.config/hypr (its own files, not its .git or backups), and the current
# background picture. It reads only; nothing on the computer changes.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
H=${HERDR_APP_HOME:-${XDG_CONFIG_HOME:-$HOME/.config}/herdr-app}
CONF=${XDG_CONFIG_HOME:-$HOME/.config}
DRY=0; [ "${1:-}" = --dry-run ] && DRY=1
say() { printf 'snapshot: %s\n' "$*"; }
take() { # take SRC DST
  [ -f "$1" ] || return 0
  if [ -f "$2" ] && cmp -s "$1" "$2"; then return 0; fi
  if [ "$DRY" = 1 ]; then say "differs: ${2#"$here"/}"; return 0; fi
  mkdir -p "$(dirname "$2")"; cp "$1" "$2"; say "took ${2#"$here"/}"
}

if [ -L "$H/keys.json" ] && [ "$(readlink -f "$H/keys.json")" = "$(readlink -f "$here/linux/herdr-app/keys.json")" ]; then
  say "keys.json is the link into this repo: nothing to copy"
else
  take "$H/keys.json" "$here/linux/herdr-app/keys.json"
fi
take "$H/settings.json" "$here/linux/herdr-app/settings.json"

if [ -d "$CONF/nvim" ]; then
  if [ "$DRY" = 1 ]; then
    diff -rq -x '.backup-*' -x '*.bak*' -x '*.log' -x '._*' "$CONF/nvim" "$here/linux/nvim" 2> /dev/null | sed 's/^/snapshot: /' || true
  else
    mkdir -p "$here/linux/nvim"
    rsync -a --delete --exclude '.backup-*' --exclude '*.bak*' --exclude '*.log' --exclude '._*' --exclude '.git' "$CONF/nvim/" "$here/linux/nvim/"
    say "took linux/nvim"
  fi
fi
if [ -d "$CONF/hypr" ]; then
  if [ "$DRY" = 1 ]; then
    diff -rq -x '.git' -x '*.bak*' "$CONF/hypr" "$here/linux/hypr" 2> /dev/null | sed 's/^/snapshot: /' || true
  else
    mkdir -p "$here/linux/hypr"
    rsync -a --delete --exclude '.git' --exclude '*.bak*' "$CONF/hypr/" "$here/linux/hypr/"
    say "took linux/hypr"
  fi
fi
bg=$(readlink -f "$HOME/.local/state/omarchy/current/background" 2> /dev/null || true)
case $bg in
  "$HOME"/Pictures/*) take "$bg" "$here/linux/wallpaper/$(basename "$bg")" ;;
esac
say "done: see git status"
