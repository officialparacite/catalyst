# CATALYST Agent Guide — Testing, Reviews & Bug-Free Shipping

This guide captures the rules, verification gates, and hard-won pitfalls for working on **CATALYST** (`catalyst`, `comet`, and `herdr-ram`, Linux-only). Follow this workflow for every feature or bug fix.

---

## 1. Architecture Boundaries

- **Rust (`comet/core`) owns all heavy state and parsing:** PTY proxying (`shell.rs`), OSC 133 framing, ANSI parsing (`ansi.rs`), command visualizers (`visualizers.rs`), bounded command blocks (`blocks.rs`), `~/.bash_history` fuzzy search, and `Ctrl+T` fuzzy file search.
- **JS (`comet/mod/mods/comet-term/main.js`, `herdr-ram/mods/ram/main.js`) stays a stateless GPUI painter:** JS holds only the current `ViewFrame`, prompt draft, and bounded UI picker state—never raw terminal buffers or unbounded history.
- **Preserve CATALYST layout:** Never alter the sidebar, top bar, `ram-map`, `ram-rams`, or `ram-hint` positions unless explicitly requested.
- **Never edit `~/.bashrc`:** Shell integration runs exclusively via an atomic `0600` `--rcfile` shim in `$XDG_RUNTIME_DIR/comet-shell/init.bash`.

---

## 2. Hard Safety Rules

1. **No destructive shell tests:** When auditing user history commands (`~/.bash_history`), NEVER run `rm`, `mv`, or mutating writes on real project or home files. Use read-only commands or `/tmp` only.
2. **No silent `sudo`:** Never run `sudo` commands on the user's behalf; prepare the exact command for the user if a root step is needed.
3. **Protect the active agent tab and NEVER inject global `wtype` keys into other apps:** Default visual tests run **100% over isolated Herdr IPC** (`comet-term.ipc`, `ram.term`, `ram.keys`, `hc keys`/`send`) with zero window focus stealing and zero global `wtype`. If `--os-keys` is ever used, `verify-comet-term.py` MUST verify `hyprctl activewindow -j` is Herdr before every `wtype` call and abort immediately if focus leaves Herdr. Always open temporary test tabs, close them in `finally:`, clear temporary `comet-core` blocks, and restore focus to the active agent pane (`herdr-app do agent.focus --terminal <id>`).
4. **Never leave scratch artifacts in the repo:** Keep screenshots and temporary scripts in your scratch directory, never inside `/home/paracite/Projects/catalyst`.

---

## 3. Required Workflow for Features & Bug Fixes

1. **Reproduce first:** Replicate the bug (via PTY script, CLI command, or live `herdr-app shot`) and confirm the exact root cause before editing.
2. **Design bounded & clean:** Ensure every new map, array, buffer, socket, or timer has an explicit upper bound and cleanup path.
3. **Pass all 4 verification gates** (below) before reporting the task complete.
4. **Run the self-review checklist** (§5) on your diff.

---

## 4. The 4-Layer Verification Gate

### Gate 1 — Rust Build & Unit Tests (0 warnings)
```bash
cd /home/paracite/Projects/catalyst/comet/core
cargo test --lib ansi:: && cargo test --lib visualizers:: && cargo test --lib blocks:: && cargo test --lib shell::
cargo test --no-run
cargo build --release
```
Add a unit test in the relevant module (`ansi.rs`, `visualizers.rs`, `blocks.rs`, `shell.rs`) for every parser/state bug you fix.

### Gate 2 — JS Syntax, Install & Herdr Static Check
```bash
node --check /home/paracite/Projects/catalyst/comet/mod/mods/comet-term/main.js
node --check /home/paracite/Projects/catalyst/herdr-ram/mods/ram/main.js
cd /home/paracite/Projects/catalyst && ./install.sh --skip-packages
```
- Confirm `Herdr's check passes for every mod`.
- If Rust changed, confirm `comet.service` is active and answering on `~/.local/state/comet/sock`.
- Restart Herdr (`herdr-app do app.restart`), wait ~2.5s, and confirm `herdr-app status` reports `"errors": []`.

### Gate 3 — Full Automated Background PTY & CLI Regression Suite
Always run the **entire** regression suite (not just tests for the new change) so new features never break older ones:
```bash
python3 /home/paracite/Projects/catalyst/scripts/verify-comet-term.py --backend
```
- Runs an isolated `comet-core shell` under `pty.openpty()` with a **continuous background reader thread** draining the PTY master fd and answering DSR (`\x1b[6n` → `\x1b[10;1R`) and DECRQM (`\x1b[?2004$p` → `\x1b[?2004;2$y`), emulating Ghostty so the 4 KiB Linux PTY buffer never stalls.
- Asserts **every** core backend feature every time:
  - **Tab completion (`comet-core complete`):** `ls `, `ls --`, `cd com`, `cd `, `git `, `rg --` (>100 options), `cat RE` (unique inline completion), `echo $HO`.
  - **Fuzzy files & history (`comet-core files`, `comet-core history`):** matching paths and history queries.
  - **Output rendering:** All commands (`ls`, `lsa`, `lt`, `git status`, `g status`, `rg`, `find`, compound commands) render as native colored ANSI (`body.kind == "ansi"`).
  - **Zoxide & live `cwd`:** `cd <dir>`, `cd ..`, `cd /tmp`, `cd <zoxide-query>` all update `blocks().cwd` immediately.
  - **TUI & password handoff:** `zi` (inline `fzf` inside `$(...)`), `ff` (`fzf --preview`), `nvim`, and `read -s` (`no_echo`) all switch `mode` to `"tui"` and cleanly return to `"blocks"` on exit; normal `sleep` must NOT falsely flicker to `"tui"`.
  - **Lifecycle:** `clear` clears `total_blocks` to `0`; `exit` exits with code `0` and removes `in.<tid>.sock`.

### Gate 4 — Full Live Visual Regression in Herdr (Mandatory for UI/Key Changes)
Never test only the newly touched widget—always run the **entire** visual regression suite so every existing UI/keyboard flow is re-verified:
```bash
python3 /home/paracite/Projects/catalyst/scripts/verify-comet-term.py --visual --shots-dir <scratch_dir>
```
1. Focuses Herdr in Hyprland, opens temporary tabs, and always closes them + restores focus to the active agent pane in `finally:`.
2. **Inspect EVERY screenshot visually** (open all PNGs in `<scratch_dir>` and verify the actual rendered pixels—not just exit codes):
   - Empty state: clean dot-grid, no `"TERMINAL READY"`, no `"N cmds"`.
   - ANSI output blocks (`ls`, `g status`, `find`): crisp colors, top-bar Clear broom icon, clipboard icon, plain exit code, outer & inner scrollbars.
   - Real `Tab` / `Shift+Tab` cycling (equal-width grid, truncation) & draft persistence across tab switches.
   - Real `Ctrl+T` fuzzy files & `Ctrl+R` fuzzy history: live filtering, `Enter` inserts/loads into prompt without executing.
   - Real zsh vi-mode (`Esc` → `NORMAL` badge + cyan block cursor) + native GPUI clipboard yank (`yy` verified via `wl-paste`).
   - `^b t` toggle into classic Ghostty and back to modern view.
   - Live `zi` and `ff` TUI handoff to Ghostty and clean return on `Esc`.
   - `herdr-app status` reports `"errors": []`.
3. Whenever you add a new feature, **add a corresponding check to [scripts/verify-comet-term.py](file:///home/paracite/Projects/catalyst/scripts/verify-comet-term.py)** so it stays covered in all future regressions.

---

## 5. Self-Review Checklist & Known Traps

### GPUI & QuickJS Traps (JS)
- [ ] **Async `cx` expiry:** Never call `cx.notify()` inside a `.then()` attached to a synchronous `on_key_down` / `on_click` `cx`. Always use `cx.spawn(async c => { ...; c.notify(); })` so `c` stays valid across `await`.
- [ ] **`Tab` / `Shift+Tab` focus stealing:** GPUI's root view consumes `tab` and `shift-tab` for focus traversal before `on_key_down` fires. Always bind them via `cx.bind_keys` + `.key_context(...)` + `.on_action(...)`, guarded once per VM on `globalThis`.
- [ ] **View lifecycle:** Initialize timers/spawns in `init(_p, cx)` (not `constructor`). In `close()`, set `this.alive = false`, wake/clear `this.wake`, call `handle.release()`, and null/empty `frame`, `drafts`, `blockScroll`, and picker arrays.
- [ ] **No unbounded JS collections or hot-reload leaks:**
  - Module-scope caches (`PATH_CACHE`) must be LRU-capped AND cleared on `globalThis` when a newer module build loads (QuickJS keeps old module scopes alive across hot reloads).
  - Per-terminal maps (`this.drafts`, `shared("comet.term.classic")`) must prune closed terminal IDs against live `panes()` and skip storing empty defaults.
  - Per-block maps (`this.blockScroll`) must prune IDs no longer in `next.blocks` and delete `0` entries.
- [ ] **GPUI `.track_focus` + `.on_click` trap:** Never attach `.on_click(...)` to the same element that has `.track_focus(this.handle)` — GPUI fires `.on_click` on keyboard `Enter`/`Space` activation of a focused clickable element. Put background click handlers on an inner non-focusable container (e.g., `#ct-stage`).
- [ ] **Paths & scroll direction:** Use `window.paint_path(path, color)` (not `div().paint_path`); in GPUI on Linux, wheel `dy > 0` scrolls up (toward older blocks).

### PTY, Bash & TUI Traps (Rust)
- [ ] **Inline TUIs in command substitutions (`zi`, `fzf --height`):** `tcgetpgrp(master)` stays equal to bash's PID inside `$(...)`, and inline TUIs emit `\x1b[6n` (DSR) on startup. Check `tcgetattr` whenever `running == true` (with 150 ms raw-mode debounce, immediate `no_echo`), and immediately break output suppression + enter `raw_input` on `StreamEvent::TtyQuery`.
- [ ] **Bash hooks (`init.bash`):** Handle both array and string `PROMPT_COMMAND`, re-append `OSC 133;B` in `__comet_ready` (Starship resets `PS1`), emit OSC 7 + `OSC 133;A;<cwd_b64>` in `__comet_precmd`, and set `completion-query-items 0` + `page-completions off`.
- [ ] **`strip_ansi` tab expansion:** `ansi::strip_ansi` expands `\t` into 4 spaces; any parser inspecting stripped output (such as long-format `git status`) must handle both `\t` and 4-space indentation.
- [ ] **Opening `$EDITOR` tabs:** Use `tab.new` with `argv: ["exec", "sh", "-c", ...]` (and gate modern view with `isCometShell`) so closing the editor automatically closes its tab.
- [ ] **Stale control sockets:** Sweep unreachable `in.*.sock` files on `comet-core shell` startup so SIGKILLed tabs don't leave dead sockets behind.

---

## 6. Committing & Pushing (Submodule Order)

This repo contains submodules (`comet` on `main`, `herdr-ram` on `private`, superproject `catalyst` on `main`). Always commit and push **submodules first**, then update pointers and push the superproject:

1. Verify `git status` and `git diff --stat` in all three repos (no untracked scratch files).
2. Commit & push `comet` (`main`).
3. Commit & push `herdr-ram` (`private`, using SSH `pushurl`).
4. Stage submodule pointers + root changes in `catalyst`, commit, and push `main`.
