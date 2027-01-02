#!/usr/bin/env bash
# install.sh: puts CATALYST (the Herdr layout), rift and comet on this Linux
# computer, from the three projects pinned in this repo (herdr-ram/, rift/,
# comet/) and the owner's own Linux files in linux/.
#
#   ./install.sh                 CATALYST, rift, comet (its mods and its engine)
#   ./install.sh --all           the same, plus Neovim, Hyprland and the wallpaper
#   ./install.sh --with-nvim     plus linux/nvim (a LazyVim config) as ~/.config/nvim
#   ./install.sh --with-hypr     plus linux/hypr into ~/.config/hypr (Omarchy's Hyprland)
#   ./install.sh --with-wallpaper  plus linux/wallpaper as the background
#   ./install.sh --skip-packages   install no system packages (no sudo at all)
#   ./install.sh --skip-engine     no comet-core build and no comet.service
#   ./install.sh --dry-run       say what it would do, change nothing
#
# Safe to run again: a part that's already as this repo has it is left alone.
# Whatever it replaces goes first to ~/.config/herdr-app/.backup-catalyst-<time>/
# (other folders: <name>.bak-<time> beside them). It never pushes, and the one
# root step it can't do, comet's watcher, is printed at the end for you to run.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
STAMP=$(date +%Y%m%d%H%M%S)-$$
H=${HERDR_APP_HOME:-${XDG_CONFIG_HOME:-$HOME/.config}/herdr-app}
CONF=${XDG_CONFIG_HOME:-$HOME/.config}
BIN=$HOME/.local/bin
BACKUP=$H/.backup-catalyst-$STAMP
DRY=0 PACKAGES=1 ENGINE=1 NVIM=0 HYPR=0 WALL=0
for a in "$@"; do
  case $a in
    --dry-run) DRY=1 ;;
    --skip-packages) PACKAGES=0 ;;
    --skip-engine) ENGINE=0 ;;
    --with-nvim) NVIM=1 ;;
    --with-hypr) HYPR=1 ;;
    --with-wallpaper) WALL=1 ;;
    --all) NVIM=1 HYPR=1 WALL=1 ;;
    -h | --help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "install.sh: unknown option $a (see --help)" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" = 0 ]; then
  echo "install.sh: run it as yourself, not as root (it asks for sudo only to install packages)" >&2
  exit 1
fi

notes=() changed=0 failed=0
TMPFILES=()
say() { printf 'catalyst: %s\n' "$*"; }
note() { notes+=("$*"); }
# run CMD...: do it, or under --dry-run only say it.
run() { if [ "$DRY" = 1 ]; then say "would run: $*"; else "$@"; fi; }
have() { command -v "$1" > /dev/null 2>&1; }

cleanup_stage() {
  local tf
  for tf in "${TMPFILES[@]}"; do
    rm -f "$tf" 2> /dev/null || true
  done
  rm -rf "$H/.stage-catalyst-$STAMP" 2> /dev/null || true
}
trap cleanup_stage EXIT

export PATH="$BIN:$HOME/.cargo/bin:$PATH"

# ---------------------------------------------------------------- the three projects

need_sources() {
  local missing=0
  [ -f "$here/herdr-ram/layouts/ram.json" ] || missing=1
  [ -f "$here/rift/Cargo.toml" ] || missing=1
  [ -f "$here/comet/core/Cargo.toml" ] || missing=1
  [ -f "$here/matrix/core/Cargo.toml" ] || missing=1
  [ "$missing" = 0 ] && return 0
  say "fetching herdr-ram, rift, comet and matrix (git submodules)"
  run git -C "$here" submodule update --init --recursive
  if [ "$DRY" = 0 ] && { [ ! -f "$here/herdr-ram/layouts/ram.json" ] || [ ! -f "$here/rift/Cargo.toml" ] || [ ! -f "$here/comet/core/Cargo.toml" ] || [ ! -f "$here/matrix/core/Cargo.toml" ]; }; then
    echo "install.sh: herdr-ram/, rift/, comet/ or matrix/ is still empty: clone with --recursive, or run git submodule update --init" >&2
    exit 1
  fi
}

# ---------------------------------------------------------------- system packages

# What CATALYST, rift and comet run. A program already on PATH is left as it
# is; only the missing ones are asked of the system's package manager, so a
# computer that has them all needs no sudo.
packages() {
  [ "$PACKAGES" = 1 ] || { say "packages: skipped (--skip-packages)"; return 0; }
  local want=() pm=""
  have git || want+=(git)
  have curl || want+=(curl)
  have cc || want+=(cc)
  have lazygit || want+=(lazygit)
  have rg || want+=(rg)
  have fzf || want+=(fzf)
  have bat || have batcat || want+=(bat)
  have fd || have fdfind || want+=(fd)
  have zoxide || want+=(zoxide)
  have shfmt || want+=(shfmt)
  { have wl-copy && have wl-paste; } || want+=(wl-clipboard)
  [ "$ENGINE" = 0 ] || have bpftrace || want+=(bpftrace)
  if [ ${#want[@]} -eq 0 ]; then say "packages: every program is here already"; link_debian_names; return 0; fi
  if have pacman; then pm=pacman; elif have apt-get; then pm=apt; elif have dnf; then pm=dnf; elif have zypper; then pm=zypper; fi
  if [ -z "$pm" ]; then
    note "no pacman, apt, dnf or zypper here: install these yourself, then run install.sh again: ${want[*]}"
    return 0
  fi
  local names=() w
  for w in "${want[@]}"; do
    case $pm:$w in
      pacman:cc) names+=(base-devel) ;;
      pacman:rg | dnf:rg | apt:rg | zypper:rg) names+=(ripgrep) ;;
      apt:cc) names+=(build-essential) ;;
      apt:fd | dnf:fd) names+=(fd-find) ;;
      dnf:cc | zypper:cc) names+=(gcc) ;;
      *) names+=("$w") ;;
    esac
  done
  say "packages: missing ${want[*]}; asking $pm for ${names[*]} (sudo asks for your password)"
  case $pm in
    pacman) run sudo pacman -S --needed --noconfirm "${names[@]}" || note "pacman couldn't install some of: ${names[*]}" ;;
    apt) run sudo apt-get install -y "${names[@]}" || note "apt couldn't install some of: ${names[*]} (lazygit is only in newer Debian and Ubuntu releases: see github.com/jesseduffield/lazygit)" ;;
    dnf) run sudo dnf install -y "${names[@]}" || note "dnf couldn't install some of: ${names[*]} (lazygit: dnf copr enable dejan/lazygit, then dnf install lazygit)" ;;
    zypper) run sudo zypper --non-interactive install "${names[@]}" || note "zypper couldn't install some of: ${names[*]}" ;;
  esac
  link_debian_names
}
# Debian and Ubuntu call bat batcat and fd fdfind: CATALYST runs bat and fd.
link_debian_names() {
  local pair real name
  for pair in batcat:bat fdfind:fd; do
    real=${pair%%:*} name=${pair##*:}
    if ! have "$name" && have "$real"; then run mkdir -p "$BIN"; run ln -sfn "$(command -v "$real")" "$BIN/$name"; fi
  done
}

# Rust, for rift and comet-core: rustup's own installer, as you, when there's no cargo.
rust() {
  have cargo && return 0
  say "rust: no cargo here; installing it with rustup (into ~/.cargo, no sudo)"
  if [ "$DRY" = 1 ]; then say "would run: rustup's installer (sh.rustup.rs) -y --profile minimal"; return 0; fi
  local f; f=$(mktemp); TMPFILES+=("$f")
  curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs -o "$f"
  sh "$f" -y --profile minimal
  rm -f "$f"
  export PATH="$HOME/.cargo/bin:$PATH"
}

# The Herdr desktop app, from its own installer (downloaded whole before it runs).
herdr_app() {
  if have herdr-app; then return 0; fi
  say "herdr: no herdr-app here; running Herdr's own installer (releases.herdr.dev)"
  if [ "$DRY" = 1 ]; then say "would run: https://releases.herdr.dev/app/install.sh"; return 0; fi
  local f; f=$(mktemp); TMPFILES+=("$f")
  curl -fsSL --retry 3 https://releases.herdr.dev/app/install.sh -o "$f"
  sh "$f" || note "Herdr's installer failed: install the Herdr app from herdr.dev, then run install.sh again"
  rm -f "$f"
}

# ---------------------------------------------------------------- copying

# The files Herdr writes into every mod folder; never copied, never compared.
GENERATED=(gpui-kit.d.ts herdr.d.ts jsconfig.json)
same_dir() { diff -rq --no-dereference -x gpui-kit.d.ts -x herdr.d.ts -x jsconfig.json "$1" "$2" > /dev/null 2>&1; }
# put_dir SRC DST: DST becomes a copy of SRC, arriving whole (Herdr docks a
# mod folder it sees without its mod.json); the one there goes to the backup.
put_dir() {
  local src=$1 dst=$2 rel g
  [ -d "$src" ] || { note "missing in this repo: ${src#"$here"/}"; return 0; }
  if [ -d "$dst" ] && [ ! -L "$dst" ] && same_dir "$src" "$dst"; then return 0; fi
  changed=$((changed + 1))
  if [ "$DRY" = 1 ]; then say "would put ${src#"$here"/} at $dst"; return 0; fi
  local stage=$H/.stage-catalyst-$STAMP
  mkdir -p "$stage" "$(dirname "$dst")"
  rm -rf "${stage:?}/$(basename "$dst")"
  cp -R "$src" "$stage/$(basename "$dst")"
  for g in "${GENERATED[@]}"; do rm -f "$stage/$(basename "$dst")/$g"; done
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    rel=${dst#"$H"/}
    mkdir -p "$BACKUP/$(dirname "$rel")"
    mv "$dst" "$BACKUP/$rel"
  fi
  mv "$stage/$(basename "$dst")" "$dst"
  rmdir "$stage" 2> /dev/null || true
  say "put $dst"
}
# put_file SRC DST: the same for one file (staged beside DST BEFORE backup, then renamed atomically).
put_file() {
  local src=$1 dst=$2 rel tmp
  [ -f "$src" ] || { note "missing in this repo: ${src#"$here"/}"; return 0; }
  if [ -f "$dst" ] && [ ! -L "$dst" ] && cmp -s "$src" "$dst"; then return 0; fi
  changed=$((changed + 1))
  if [ "$DRY" = 1 ]; then say "would put ${src#"$here"/} at $dst"; return 0; fi
  mkdir -p "$(dirname "$dst")"
  tmp="$dst.new-$STAMP"
  TMPFILES+=("$tmp")
  cp "$src" "$tmp"
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    rel=${dst#"$H"/}
    mkdir -p "$BACKUP/$(dirname "$rel")"
    cp -a "$dst" "$BACKUP/$rel"
  fi
  mv -f "$tmp" "$dst"
  say "put $dst"
}

# ---------------------------------------------------------------- rift

rift() {
  local out=$here/rift/target/release/rift log
  if ! have cargo; then note "no cargo: rift wasn't built (Rift's panel says so until it is)"; return 0; fi
  say "rift: building (cargo build --release)"
  if [ "$DRY" = 1 ]; then say "would build rift and copy it to $BIN/rift"; return 0; fi
  log=$(mktemp); TMPFILES+=("$log")
  if ! (cd "$here/rift" && cargo build --release --locked >"$log" 2>&1); then
    tail -n 10 "$log" >&2
    rm -f "$log"
    note "rift didn't build: run (cd rift && cargo build --release) to see why"
    failed=$((failed + 1))
    return 0
  fi
  tail -n 2 "$log"
  rm -f "$log"
  [ -x "$out" ] || { note "rift binary missing after build: $out"; failed=$((failed + 1)); return 0; }
  mkdir -p "$BIN"
  if [ -f "$BIN/rift" ] && [ ! -L "$BIN/rift" ] && cmp -s "$out" "$BIN/rift"; then return 0; fi
  changed=$((changed + 1))
  local tmp="$BIN/rift.new-$STAMP"
  TMPFILES+=("$tmp")
  install -m 755 "$out" "$tmp"
  mv -f "$tmp" "$BIN/rift"
  say "put $BIN/rift ($("$BIN/rift" --version 2> /dev/null | head -n 1))"
}

# ---------------------------------------------------------------- CATALYST (the layout and its mods)

catalyst() {
  local r=$here/herdr-ram m
  [ -d "$H" ] || { [ "$DRY" = 1 ] || mkdir -p "$H"; }
  for m in ram ram-menu ram-toast ram-notice ram-pane prefix text-bigger text-smaller; do put_dir "$r/mods/$m" "$H/mods/$m"; done
  put_file "$r/layouts/ram.json" "$H/layouts/ram.json"
  put_file "$r/layouts/ram.svg" "$H/layouts/ram.svg"
  put_file "$r/themes/ram.json" "$H/themes/ram.json"
  # ram-search, the search window's command, on the login shell's PATH.
  if [ "$(readlink "$BIN/ram-search" 2> /dev/null)" != "$H/mods/ram/ram-search" ]; then
    run mkdir -p "$BIN"
    run ln -sfn "$H/mods/ram/ram-search" "$BIN/ram-search"
  fi
  keymap
  # The window's zoom and font sizes are this computer's own: only a first install gets them.
  [ -e "$H/settings.json" ] || put_file "$here/linux/herdr-app/settings.json" "$H/settings.json"
}

# The keymap: ~/.config/herdr-app/keys.json is a link to this repo's copy, so
# the keys are edited and kept here, and Omarchy's omarchy-refresh-herdr-app
# (which replaced the whole keymap in an update, Dec 19 2026) leaves a linked
# keymap alone.
keymap() {
  local mine=$here/linux/herdr-app/keys.json k=$H/keys.json
  [ -f "$mine" ] || { note "missing in this repo: linux/herdr-app/keys.json"; return 0; }
  if [ -L "$k" ] && [ "$(readlink -f "$k")" = "$(readlink -f "$mine")" ]; then return 0; fi
  changed=$((changed + 1))
  if [ "$DRY" = 1 ]; then say "would link $k to linux/herdr-app/keys.json"; return 0; fi
  if [ -e "$k" ] || [ -L "$k" ]; then mkdir -p "$BACKUP"; mv "$k" "$BACKUP/keys.json"; fi
  ln -s "$mine" "$k"
  say "linked $k to this repo's keymap"
}

# ---------------------------------------------------------------- comet

comet_mods() {
  local c=$here/comet/mod
  put_dir "$c/mods/comet" "$H/mods/comet"
  put_dir "$c/mods/comet-open" "$H/mods/comet-open"
  put_dir "$c/mods/comet-term" "$H/mods/comet-term"
  put_file "$c/layouts/comet.json" "$H/layouts/comet.json"
  put_file "$c/layouts/comet.svg" "$H/layouts/comet.svg"
  put_file "$c/layouts/comet-term.json" "$H/layouts/comet-term.json"
}

# ---------------------------------------------------------------- matrix

matrix_mods() {
  local mx=$here/matrix/mod
  put_dir "$mx/mods/matrix" "$H/mods/matrix"
  put_dir "$mx/mods/matrix-editor-chrome" "$H/mods/matrix-editor-chrome"
}

matrix_engine() {
  local out=$here/matrix/core/target/release/matrix-core log
  if ! have cargo; then note "no cargo: matrix-core wasn't built"; return 0; fi
  say "matrix: building its engine (cargo build --release)"
  if [ "$DRY" = 1 ]; then say "would build matrix-core and copy it to $BIN/matrix-core"; return 0; fi
  log=$(mktemp); TMPFILES+=("$log")
  if ! (cd "$here/matrix/core" && cargo build --release >"$log" 2>&1); then
    tail -n 10 "$log" >&2
    rm -f "$log"
    note "matrix-core didn't build: run (cd matrix/core && cargo build --release) to see why"
    failed=$((failed + 1))
    return 0
  fi
  tail -n 2 "$log"
  rm -f "$log"
  [ -x "$out" ] || { note "matrix-core binary missing after build: $out"; failed=$((failed + 1)); return 0; }
  mkdir -p "$BIN"
  if [ ! -f "$BIN/matrix-core" ] || [ -L "$BIN/matrix-core" ] || ! cmp -s "$out" "$BIN/matrix-core"; then
    changed=$((changed + 1))
    local tmp="$BIN/matrix-core.new-$STAMP"
    TMPFILES+=("$tmp")
    install -m 755 "$out" "$tmp"
    mv -f "$tmp" "$BIN/matrix-core"
    say "put $BIN/matrix-core"
  fi
  if [ "$(readlink "$BIN/matrix" 2> /dev/null)" != "$BIN/matrix-core" ]; then
    changed=$((changed + 1))
    ln -sfn "$BIN/matrix-core" "$BIN/matrix"
  fi
}

# comet-core, built here and run as you by systemd (comet's own
# watch/linux/install-engine.sh: ~/.local/libexec/comet, ~/.local/bin/comet-core
# and the user service comet.service; no sudo).
comet_engine() {
  [ "$ENGINE" = 1 ] || { say "comet's engine: skipped (--skip-engine)"; return 0; }
  have cargo || { note "no cargo: comet's engine wasn't built (the monitor says comet-core isn't installed)"; return 0; }
  have systemctl && systemctl --user show-environment > /dev/null 2>&1 || {
    note "systemd's user manager doesn't answer here: comet's engine wasn't installed (comet needs systemd; CATALYST and rift don't)"
    return 0
  }
  local build=$here/comet/core/target/release/comet-core installed=$HOME/.local/libexec/comet/comet-core
  local unit_tpl=$here/comet/watch/linux/comet.service.in unit_dst=$HOME/.config/systemd/user/comet.service log
  say "comet: building its engine (cargo build --release)"
  if [ "$DRY" = 1 ]; then say "would build comet-core and run comet/watch/linux/install-engine.sh"; return 0; fi
  log=$(mktemp); TMPFILES+=("$log")
  if ! (cd "$here/comet/core" && cargo build --release >"$log" 2>&1); then
    tail -n 10 "$log" >&2
    rm -f "$log"
    note "comet-core didn't build: run (cd comet/core && cargo build --release) to see why"
    failed=$((failed + 1))
    return 0
  fi
  tail -n 2 "$log"
  rm -f "$log"
  [ -x "$build" ] || { note "comet-core binary missing after build: $build"; failed=$((failed + 1)); return 0; }
  local unit_same=1
  if [ -f "$unit_tpl" ]; then
    if [ ! -f "$unit_dst" ] || ! cmp -s "$unit_tpl" "$unit_dst"; then
      unit_same=0
    fi
  fi
  if [ -f "$installed" ] && [ -x "$BIN/comet-core" ] && cmp -s "$build" "$installed" && [ "$unit_same" = 1 ] && systemctl --user is-active --quiet comet.service; then return 0; fi
  changed=$((changed + 1))
  if ! bash "$here/comet/watch/linux/install-engine.sh" 2>&1 | tail -n 3; then
    note "comet's engine install failed: run comet/watch/linux/install-engine.sh to see why"
    failed=$((failed + 1))
  fi
}

# The watcher's root side is one reviewed paste you run yourself
# (comet-watcher/README.md). Here: whether it's installed, and if not, how.
comet_watcher() {
  [ "$ENGINE" = 1 ] || return 0
  local paste=$here/comet-watcher/install.txt want got
  if [ -d /usr/local/libexec/comet ] && [ -d /run/comet ]; then say "comet's watcher: installed (comet-core doctor checks its files)"; return 0; fi
  want=$(cut -d' ' -f1 "$here/comet-watcher/install.sha256" 2> /dev/null || true)
  got=$(sha256sum "$paste" 2> /dev/null | cut -d' ' -f1 || true)
  if [ -z "$want" ] || [ "$want" != "$got" ]; then
    note "comet's watcher isn't installed, and comet-watcher/install.txt doesn't match its recorded sha256: don't run it; make it again from comet/watch/linux/make-paste.sh"
    return 0
  fi
  note "comet's watcher (the one root step) isn't installed yet. Over ssh or at a text console (Ctrl+Alt+F3), not in a desktop terminal, run the four lines in comet-watcher/README.md; the paste's sha256 must read $want"
}

# ---------------------------------------------------------------- the extras

# linux/nvim: the PC's whole Neovim config (LazyVim, with Omarchy's theme
# hookup and the CATALYST and Traveler colorschemes). A config that's there
# already is kept beside it as nvim.bak-<time>.
nvim_config() {
  [ "$NVIM" = 1 ] || return 0
  local src=$here/linux/nvim dst=$CONF/nvim
  [ -d "$src" ] || { note "missing in this repo: linux/nvim"; return 0; }
  if [ -d "$dst" ] && diff -rq --no-dereference -x lazy-lock.json -x theme.lua -x '.backup-*' -x '*.bak*' -x '*.log' -x '._*' "$src" "$dst" > /dev/null 2>&1; then return 0; fi
  changed=$((changed + 1))
  if [ "$DRY" = 1 ]; then say "would put linux/nvim at $dst (the one there kept as nvim.bak-$STAMP)"; return 0; fi
  if [ -e "$dst" ]; then mv "$dst" "$dst.bak-$STAMP"; fi
  mkdir -p "$CONF"
  cp -R "$src" "$dst"
  # lua/plugins/theme.lua is Omarchy's link to its current theme: without
  # Omarchy it points nowhere and LazyVim would fail to load it.
  if [ -L "$dst/lua/plugins/theme.lua" ] && [ ! -e "$dst/lua/plugins/theme.lua" ]; then
    rm -f "$dst/lua/plugins/theme.lua"
    note "no Omarchy theme here: nvim's lua/plugins/theme.lua (Omarchy's theme link) was left out"
  fi
  say "put $dst (open nvim once: LazyVim fetches its plugins, the language servers and the parsers)"
  have nvim || note "Neovim itself isn't installed: install neovim with your package manager"
}

# linux/hypr: the PC's Hyprland overrides, written for Omarchy's Lua config
# (they call Omarchy's o.bind). Only where that config is.
hypr_config() {
  [ "$HYPR" = 1 ] || return 0
  local src=$here/linux/hypr dst=$CONF/hypr f to
  if [ ! -d "$dst" ] || ! grep -qs 'default.hypr' "$dst/hyprland.lua"; then
    note "linux/hypr is for Omarchy's Hyprland (a ~/.config/hypr/hyprland.lua that loads Omarchy's defaults): not there, so it wasn't copied"
    return 0
  fi
  for f in "$src"/*; do
    [ -f "$f" ] || continue
    to=$dst/$(basename "$f")
    if [ -f "$to" ] && cmp -s "$f" "$to"; then continue; fi
    changed=$((changed + 1))
    if [ "$DRY" = 1 ]; then say "would put linux/hypr/$(basename "$f") at $to"; continue; fi
    if [ -e "$to" ]; then cp -p "$to" "$to.bak-$STAMP"; fi
    cp "$f" "$to.new-$STAMP" && mv "$to.new-$STAMP" "$to"
    say "put $to (Hyprland reloads its config by itself)"
  done
}

wallpaper() {
  [ "$WALL" = 1 ] || return 0
  local f pic=$HOME/Pictures/Wallpapers
  for f in "$here"/linux/wallpaper/*; do
    [ -f "$f" ] || continue
    if ! cmp -s "$f" "$pic/$(basename "$f")"; then run mkdir -p "$pic"; run cp "$f" "$pic/$(basename "$f")"; fi
    if [ "$(readlink -f "$HOME/.local/state/omarchy/current/background" 2> /dev/null)" = "$pic/$(basename "$f")" ]; then
      :
    elif have omarchy-theme-bg-set && [ -n "${WAYLAND_DISPLAY:-}" ]; then
      run omarchy-theme-bg-set "$pic/$(basename "$f")"
    else
      note "the wallpaper is at $pic/$(basename "$f"): set it as the background in your desktop's settings"
    fi
    break
  done
}

# ---------------------------------------------------------------- the end: checks

checks() {
  [ "$DRY" = 0 ] || return 0
  local m bad=0 out
  if have herdr-app && [ -d "$H/mods/ram" ]; then
    for m in ram ram-menu ram-toast ram-notice ram-pane prefix text-bigger text-smaller comet comet-open comet-term matrix matrix-editor-chrome; do
      [ -d "$H/mods/$m" ] || continue
      out=$(cd "$H" && (herdr-app check "mods/$m" 2>&1 || true) | (grep -v -i -E 'checker submission|stranded script' || true) | tail -n 1)
      case $out in *"check passed"*) ;; *) bad=$((bad + 1)); note "herdr-app check mods/$m: $out" ;; esac
    done
    if [ "$bad" = 0 ]; then
      say "Herdr's check passes for every mod"
    else
      failed=$((failed + bad))
    fi
  fi
  if [ "$ENGINE" = 1 ] && [ -x "$BIN/comet-core" ]; then
    out=$("$BIN/comet-core" doctor 2> /dev/null | tr ',' '\n' | grep -c '"ok":false' || true)
    if [ "$out" = 0 ]; then say "comet-core doctor: every check passes"; else say "comet-core doctor: $out checks don't pass yet (run comet-core doctor; the watcher's are among them until its root step is done)"; fi
  fi
  if [ -x "$BIN/matrix-core" ]; then
    if "$BIN/matrix-core" doctor > /dev/null 2>&1; then say "matrix-core doctor: ok"; else note "matrix-core doctor failed (ensure shfmt v3 is installed)"; failed=$((failed + 1)); fi
  fi
}

need_sources
packages
rust
herdr_app
rift
catalyst
comet_mods
matrix_mods
matrix_engine
comet_engine
comet_watcher
nvim_config
hypr_config
wallpaper
checks

if [ "$DRY" = 1 ]; then say "dry run: nothing changed ($changed parts would)"
elif [ "$changed" = 0 ]; then say "everything was already as this repo has it"
else
  say "$changed parts put in place$([ -d "$BACKUP" ] && printf '; what they replaced is in %s' "$BACKUP")"
  say "restart Herdr to load them (its menu, or: herdr-app do app.restart), then pick the layout: herdr-app do layout.switch '{\"name\":\"ram\"}'"
fi
if [ ${#notes[@]} -gt 0 ]; then
  say "left for you:"
  for n in "${notes[@]}"; do printf '  - %s\n' "$n"; done
fi
if [ "$failed" -gt 0 ]; then
  exit 1
fi
