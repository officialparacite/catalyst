# catalyst

My whole Herdr setup for Linux in one place: CATALYST (the layout), rift (the
diff reviewer behind its Rift panel) and comet (the space monitor), each
pinned at the commit that was tested with the others, plus this PC's own
files. On a fresh Linux install, one clone and one script bring it back.

## A fresh computer

1. Sign in to GitHub (this repo is private):

       gh auth login

   or copy your SSH key to `~/.ssh` first.

2. Clone it with its three projects and run the installer:

       git clone --recursive git@github.com:officialparacite/catalyst.git ~/Projects/catalyst
       cd ~/Projects/catalyst
       ./install.sh --all

   `--all` adds Neovim, the Hyprland keys and the wallpaper; without it you
   get CATALYST, rift and comet only. `./install.sh --dry-run --all` says what
   it would do and changes nothing.

3. Do the one root step, comet's watcher: `comet-watcher/README.md`.

4. Restart Herdr and pick the layout:

       herdr-app do app.restart
       herdr-app do layout.switch '{"name":"ram"}'

## What the script does

- Installs what's missing with the system's package manager (pacman, apt, dnf
  or zypper): git, lazygit, ripgrep, fzf, bat, fd, zoxide, wl-clipboard,
  bpftrace, a C compiler. A program already on PATH is left alone, so a
  computer that has them all needs no sudo.
- Installs Rust with rustup when there's no cargo, and the Herdr app with
  Herdr's own installer when there's no `herdr-app`.
- Builds rift and puts it at `~/.local/bin/rift`.
- Copies CATALYST's layout, theme and mods and comet's mods and layout into
  `~/.config/herdr-app`, each mod folder arriving whole. What it replaces goes
  to `~/.config/herdr-app/.backup-catalyst-<time>/`.
- Links `~/.config/herdr-app/keys.json` to `linux/herdr-app/keys.json` here,
  so the keymap lives in this repo. (Omarchy's `omarchy-refresh-herdr-app`
  replaced the whole keymap during an update on Dec 19 2026; it leaves a
  linked one alone.)
- Builds comet's engine and installs it as the user service `comet.service`
  (no sudo).
- Runs Herdr's check on every mod and `comet-core doctor`, and lists what is
  left for you.

It's safe to run again: parts that are already as this repo has them are
skipped. Comet needs systemd and a kernel with BTF; without them the script
says so and still installs CATALYST and rift.

## What's in here

| Path | What it is |
|---|---|
| `herdr-ram/` | CATALYST: the layout, its theme and mods (branch `private` of officialparacite/herdr-ram) |
| `rift/` | the rift program (officialparacite/rift) |
| `comet/` | comet: its engine `core/`, its mods `mod/`, the Linux watcher's source `watch/linux/` (officialparacite/comet) |
| `comet-watcher/` | the watcher's reviewed root pastes, their checksums and how to run them |
| `linux/herdr-app/` | this PC's Herdr keymap (Linux key spellings) and window settings |
| `linux/nvim/` | this PC's Neovim config: LazyVim with LSP and Tree-sitter for Rust, C, Python, JS, TS and Lua, and the CATALYST colorscheme |
| `linux/hypr/` | this PC's Hyprland overrides, for Omarchy's Lua config |
| `linux/wallpaper/` | the background picture |
| `install.sh` | the installer |
| `snapshot.sh` | copies this computer's current files into `linux/` |

The three projects are git submodules: this repo records one exact commit of
each. They stay the only place their code lives.

## Keeping it current

- After changing keys, Neovim or Hyprland: `./snapshot.sh`, then commit. (The
  keymap is already the file in this repo.)
- To move a project to a newer commit:

       git -C herdr-ram fetch && git -C herdr-ram checkout origin/private
       git add herdr-ram && git commit -m "herdr-ram at <what changed>"
       ./install.sh

  The same for `rift` (`origin/main`) and `comet` (`origin/main`). CATALYST
  and comet are built as a pair: move them together.

## Undo

- Herdr's files: move what you want back from
  `~/.config/herdr-app/.backup-catalyst-<time>/`.
- comet's engine: `comet/watch/linux/install-engine.sh --remove`; its watcher:
  `comet-watcher/remove.txt`.
- rift: `rm ~/.local/bin/rift`.
