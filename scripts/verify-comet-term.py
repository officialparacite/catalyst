#!/usr/bin/env python3
"""Full regression test suite for CATALYST's unified modern terminal (comet-term + comet-core).

Run after EVERY feature or bug fix so new changes never break previously working behavior:
  python3 scripts/verify-comet-term.py --all --shots-dir <scratch_dir>
  python3 scripts/verify-comet-term.py --backend
  python3 scripts/verify-comet-term.py --visual --shots-dir <scratch_dir>

Safety guarantees:
  - Backend tests run in an isolated PTY (`HC_TERMINAL_ID=verify-reg-*`) using read-only commands.
  - Visual tests always open temporary Herdr tabs, close them in `finally:`, clear their
    temporary comet-core blocks, and restore focus to the originally active agent/tab.
  - Screenshots are written ONLY to `--shots-dir` (default `/tmp/comet-term-shots`), never the repo.
"""
import argparse
import fcntl
import glob
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time

BIN = os.path.expanduser("~/.local/bin/comet-core")
REPO_ROOT = "/home/paracite/Projects/catalyst"


def run_backend():
    tid = f"verify-reg-{os.getpid()}"

    def blocks(after=0, wait=0):
        r = subprocess.run(
            [BIN, "blocks", "--terminal", tid, "--after", str(after), "--wait", str(wait)],
            capture_output=True, text=True, timeout=5,
        )
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}

    def complete(text):
        b0 = blocks()
        sseq0 = b0.get("suggest_seq", 0)
        subprocess.run([BIN, "complete", "--terminal", tid, "--text", text], check=True, capture_output=True, timeout=3)
        t0 = time.time()
        while time.time() - t0 < 2.0:
            b = blocks()
            if b.get("suggest_seq", 0) > sseq0:
                return b.get("suggestions", []), b.get("completed_line"), round((time.time() - t0) * 1000)
            time.sleep(0.05)
        return None, None, round((time.time() - t0) * 1000)

    def run_cmd(cmd, wait_s=3.5):
        b0 = blocks()
        n0 = b0.get("total_blocks", 0)
        seq0 = b0.get("seq", 0)
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", cmd], check=True, capture_output=True, timeout=3)
        t0 = time.time()
        last = b0
        while time.time() - t0 < wait_s:
            last = blocks()
            blks = last.get("blocks", [])
            if cmd.strip() == "clear":
                if last.get("seq", 0) > seq0 and last.get("total_blocks", 1) == 0:
                    return None, last
            elif last.get("total_blocks", 0) > n0 and blks and not blks[-1].get("running"):
                return blks[-1], last
            time.sleep(0.05)
        blks = last.get("blocks", [])
        return (blks[-1] if blks else None), last

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
    env = os.environ.copy()
    env.pop("COMET_SHELL", None)
    env["HC_TERMINAL_ID"] = tid
    env["TERM"] = "xterm-256color"

    proc = subprocess.Popen(
        [BIN, "shell"],
        stdin=slave, stdout=slave, stderr=slave,
        cwd=REPO_ROOT, env=env, preexec_fn=os.setsid,
    )
    os.close(slave)

    stop = threading.Event()

    def pty_reader():
        while not stop.is_set():
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = os.read(master, 16384)
                    if not data:
                        break
                    for _ in range(data.count(b"\x1b[6n")):
                        os.write(master, b"\x1b[10;1R")
                    if b"\x1b[?2004$p" in data:
                        os.write(master, b"\x1b[?2004;2$y")
                except OSError:
                    break

    threading.Thread(target=pty_reader, daemon=True).start()

    fails = []

    def check(cond, msg):
        print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
        if not cond:
            fails.append(msg)

    try:
        sock = f"/run/user/{os.getuid()}/comet-shell/in.{tid}.sock"
        for _ in range(40):
            if os.path.exists(sock):
                break
            time.sleep(0.05)
        time.sleep(0.5)
        check(os.path.exists(sock), f"control socket ready ({sock})")

        print("\n=== BACKEND 1: TAB COMPLETION ===")
        for prefix, min_cnt, expect_comp in [
            ("ls ", 5, None),
            ("ls --", 20, None),
            ("cd com", 2, "cd comet"),
            ("cd ", 3, None),
            ("git ", 30, None),
            ("rg --", 50, None),
            ("cat RE", 0, "cat README.md "),
            ("echo $HO", 2, None),
        ]:
            items, comp, ms = complete(prefix)
            ok = items is not None and len(items) >= min_cnt and (expect_comp is None or comp == expect_comp)
            check(ok, f"complete({prefix!r}) -> {ms}ms count={len(items) if items is not None else None} completed={comp!r}")

        print("\n=== BACKEND 2: CTRL+T FILES & CTRL+R HISTORY ===")
        rf = subprocess.run([BIN, "files", "--cwd", REPO_ROOT, "--query", "shell.rs", "--limit", "10"],
                            capture_output=True, text=True, timeout=5)
        fjson = json.loads(rf.stdout)
        check(fjson.get("kind") == "files" and any("shell.rs" in x for x in fjson.get("items", [])),
              f"files('shell.rs') -> {fjson.get('items', [])[:2]}")

        rh = subprocess.run([BIN, "history", "--terminal", tid, "--query", "git", "--limit", "10"],
                            capture_output=True, text=True, timeout=5)
        hjson = json.loads(rh.stdout)
        check(hjson.get("kind") == "history" and isinstance(hjson.get("items"), list),
              f"history('git') -> {len(hjson.get('items', []))} matches")

        print("\n=== BACKEND 3: SAFE COMMANDS (ALL NATIVE COLORED ANSI) ===")
        for cmd, min_lines in [
            ("ls", 5),
            ("lsa", 8),
            ("lt", 10),
            ("git status", 4),
            ("g status", 4),
            ("rg StreamEvent comet/core/src/shell.rs", 5),
            ("find comet/core/src -maxdepth 2 -type f", 5),
            ("cat comet/core/Cargo.toml | head -n 4", 4),
            ("python3 -c 'print(40+2)'", 1),
            ("echo hello world", 1),
            ("realpath README.md", 1),
            ("ip -br a", 1),
            ("ping -c 1 127.0.0.1", 4),
            ("sleep 0.2 && echo done", 1),
            ("for i in 1 2 3; do\n  echo \"ml_$i\"\ndone", 3),
            ("python3 -c '\nx = 20\ny = 22\nprint(x + y)\n'", 1),
        ]:
            b, _ = run_cmd(cmd, wait_s=4.0)
            ok = b and b.get("exit_code") == 0 and b["body"]["kind"] == "ansi" and len(b["body"].get("lines", [])) >= min_lines
            check(ok, f"{cmd} -> rc={b.get('exit_code') if b else None} kind={b['body']['kind'] if b else None} lines={len(b['body'].get('lines', [])) if b else 0}")

        print("\n=== BACKEND 4: ZOXIDE, LIVE CWD & SPACES IN TAB COMPLETION ===")
        for cmd, want_cwd in [
            ("cd comet", f"{REPO_ROOT}/comet"),
            ("cd ..", REPO_ROOT),
            ("cd /tmp", "/tmp"),
        ]:
            run_cmd(cmd)
            time.sleep(0.15)
            got = blocks().get("cwd")
            proc_cwd = os.readlink(f"/proc/{proc.pid}/cwd")
            check(got == want_cwd and proc_cwd == want_cwd, f"{cmd} -> cwd={got}, proc_cwd={proc_cwd}")

        import tempfile, shutil
        space_root = tempfile.mkdtemp(prefix="comet_spaces_")
        try:
            space_dir = os.path.join(space_root, "Srivatsa + Tamilselvi Wedding HD")
            os.makedirs(space_dir)
            expected_files = [
                "01 Srivatsa + Tamilselvi Ceremony.mp4",
                "02 Srivatsa + Tamilselvi Reception.mp4",
                "03 Wedding (HD) Highlights.mov",
                "04 Sub  Double Space.mkv",
                "05 Bonus Drone Footage.mp4",
            ]
            for fn in expected_files:
                open(os.path.join(space_dir, fn), "w").close()
            run_cmd(f"cd '{space_dir}'")
            time.sleep(0.15)
            got_sp = blocks().get("cwd")
            proc_sp = os.readlink(f"/proc/{proc.pid}/cwd")
            check(got_sp == space_dir and proc_sp == space_dir, f"cd space_dir -> cwd & proc_cwd synced ({proc_sp == space_dir})")
            sp_items, sp_comp, sp_ms = complete("ls ")
            check(sp_items == expected_files, f"complete('ls ') in space dir -> {len(sp_items)} intact items (got={sp_items})")
            run_cmd("cd catalyst")
            time.sleep(0.15)
            got4 = blocks().get("cwd")
            proc4 = os.readlink(f"/proc/{proc.pid}/cwd")
            check(got4 == REPO_ROOT and proc4 == REPO_ROOT, f"cd catalyst -> cwd={got4}, proc_cwd={proc4}")
        finally:
            shutil.rmtree(space_root, ignore_errors=True)

        print("\n=== BACKEND 5: TUI / PASSWORD HANDOFF & NO FALSE FLICKER ===")
        # zi (inline fzf inside command substitution)
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "zi"], capture_output=True)
        time.sleep(0.5)
        zi_tui = blocks().get("mode") == "tui"
        os.write(master, b"\x1b")
        time.sleep(0.45)
        zi_back = blocks().get("mode") == "blocks"
        check(zi_tui and zi_back, f"zi -> tui={zi_tui}, returned={zi_back}")

        # ff (fzf --preview)
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "ff"], capture_output=True)
        time.sleep(0.5)
        ff_tui = blocks().get("mode") == "tui"
        os.write(master, b"\x1b")
        time.sleep(0.45)
        ff_back = blocks().get("mode") == "blocks"
        check(ff_tui and ff_back, f"ff -> tui={ff_tui}, returned={ff_back}")

        # nvim
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "nvim -u NONE"], capture_output=True)
        nv_tui = False
        t0 = time.time()
        while time.time() - t0 < 1.5:
            if blocks().get("mode") == "tui":
                nv_tui = True
                break
            time.sleep(0.05)
        time.sleep(0.25)
        os.write(master, b"\x1b:q!\r")
        nv_back = False
        t0 = time.time()
        while time.time() - t0 < 1.5:
            if blocks().get("mode") == "blocks":
                nv_back = True
                break
            time.sleep(0.05)
        check(nv_tui and nv_back, f"nvim -> tui={nv_tui}, returned={nv_back}")

        # read -s (no_echo password handoff)
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "read -s -p 'Secret: ' _tmp_pw"], capture_output=True)
        time.sleep(0.35)
        fr_pw = blocks()
        pw_tui = bool(fr_pw.get("no_echo") and fr_pw.get("mode") == "tui")
        os.write(master, b"\r")
        time.sleep(0.35)
        pw_back = blocks().get("mode") == "blocks"
        check(pw_tui and pw_back, f"read -s -> no_echo_tui={pw_tui}, returned={pw_back}")

        # normal sleep must NOT flicker to tui, and MUST appear in `running-cmds` while running
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "sleep 0.45 && echo ok"], capture_output=True)
        flickered = False
        saw_running = False
        t0 = time.time()
        while time.time() - t0 < 0.65:
            if blocks().get("mode") == "tui":
                flickered = True
            if not saw_running:
                rc_r = subprocess.run([BIN, "running-cmds"], capture_output=True, text=True, timeout=2)
                if rc_r.returncode == 0 and rc_r.stdout.strip():
                    rc_cmds = json.loads(rc_r.stdout).get("cmds", {})
                    if tid in rc_cmds and "sleep" in rc_cmds[tid].get("cmd", ""):
                        saw_running = True
            time.sleep(0.05)
        rc_after = json.loads(subprocess.run([BIN, "running-cmds"], capture_output=True, text=True, timeout=2).stdout).get("cmds", {})
        check(not flickered, f"sleep 0.45 -> no false TUI flicker (flickered={flickered})")
        check(saw_running and tid not in rc_after, f"running-cmds -> saw_running={saw_running}, cleared_after={tid not in rc_after}")

        print("\n=== BACKEND 6: HUGE OUTPUT DISK SPOOLING & LIFECYCLE ===")
        b_big, _ = run_cmd("python3 -c 'print(\"HEAD_SPOOL_0001\"); [print(f\"row_{i:05d}_\" + \"x\"*40) for i in range(13000)]; print(\"TAIL_SPOOL_9999\")'", 10.0)
        sp_path = b_big.get("spool_path")
        check(
            bool(sp_path and os.path.exists(sp_path) and b_big.get("truncated")),
            f"huge output spooled to disk (spool_path={sp_path}, bytes={b_big.get('total_bytes')})",
        )
        exp_r = subprocess.run([BIN, "block-output", "--terminal", tid, "--id", str(b_big["id"])], capture_output=True, text=True, timeout=4)
        exp_ok = False
        if exp_r.returncode == 0 and exp_r.stdout.strip():
            ep = json.loads(exp_r.stdout).get("path")
            if ep and os.path.exists(ep):
                txt = open(ep, "r", errors="replace").read()
                exp_ok = ("HEAD_SPOOL_0001" in txt and "TAIL_SPOOL_9999" in txt)
                try:
                    os.remove(ep)
                except OSError:
                    pass
        check(exp_ok, "block-output exports full spooled log (HEAD + TAIL)")

        # Pipe stage chaining (`block-pipe` -> `block-pipe-step` H/L -> branch -> `block-pipe-clear` x/c)
        # Verify on the huge 676 KiB spooled block so Stage 1 proves full spooled log piping!
        p1_r = subprocess.run([BIN, "block-pipe", "--terminal", tid, "--id", str(b_big["id"]), "--cmd", "grep -E 'HEAD_SPOOL|TAIL_SPOOL'"], capture_output=True, text=True, timeout=8)
        p1 = json.loads(p1_r.stdout) if p1_r.returncode == 0 and p1_r.stdout.strip() else {}
        p2_r = subprocess.run([BIN, "block-pipe", "--terminal", tid, "--id", str(b_big["id"]), "--cmd", "wc -l"], capture_output=True, text=True, timeout=8)
        p2 = json.loads(p2_r.stdout) if p2_r.returncode == 0 and p2_r.stdout.strip() else {}
        fr_p2 = blocks()
        b_p2 = next((x for x in fr_p2.get("blocks", []) if x["id"] == b_big["id"]), {})
        p2_txt = "".join(s["text"] for l in b_p2.get("body", {}).get("lines", []) for s in l.get("spans", [])).strip()
        check(
            p1.get("stage") == 1 and p2.get("stage") == 2 and p2.get("total") == 2 and p2_txt == "2",
            f"block-pipe chained 2 stages over full spooled log (stage={b_p2.get('pipe_stage')}/{b_p2.get('pipe_total')}, out={p2_txt!r})",
        )
        # Step back (H -> 1/2), verify stage 1 lines restored, then step back to 0/2, then forward to 1/2, then drop (`x`) & reset (`c`)
        subprocess.run([BIN, "block-pipe-step", "--terminal", tid, "--id", str(b_big["id"]), "--delta", "-1"], check=True, capture_output=True, timeout=4)
        fr_p1 = blocks()
        b_p1 = next((x for x in fr_p1.get("blocks", []) if x["id"] == b_big["id"]), {})
        p1_lines = ["".join(s["text"] for s in l.get("spans", [])) for l in b_p1.get("body", {}).get("lines", [])]
        check(
            b_p1.get("pipe_stage") == 1 and b_p1.get("pipe_total") == 2 and p1_lines == ["HEAD_SPOOL_0001", "TAIL_SPOOL_9999"],
            f"block-pipe-step H restored stage 1/2 (got={b_p1.get('pipe_stage')}/{b_p1.get('pipe_total')}, lines={p1_lines})",
        )
        # Branch from stage 1/2 with a new stage 2 (`head -n 1`) -> replaces `wc -l`
        subprocess.run([BIN, "block-pipe", "--terminal", tid, "--id", str(b_big["id"]), "--cmd", "head -n 1"], check=True, capture_output=True, timeout=8)
        b_br = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        br_txt = "".join(s["text"] for l in b_br.get("body", {}).get("lines", []) for s in l.get("spans", [])).strip()
        check(
            b_br.get("pipe_cmds") == ["grep -E 'HEAD_SPOOL|TAIL_SPOOL'", "head -n 1"] and br_txt == "HEAD_SPOOL_0001",
            f"block-pipe branched cleanly from stage 1/2 (cmds={b_br.get('pipe_cmds')}, out={br_txt!r})",
        )
        subprocess.run([BIN, "block-pipe-clear", "--terminal", tid, "--id", str(b_big["id"])], check=True, capture_output=True, timeout=4)
        b_drop = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        check(b_drop.get("pipe_stage") == 1 and b_drop.get("pipe_total") == 1, f"block-pipe-clear dropped 1 stage (got={b_drop.get('pipe_stage')}/{b_drop.get('pipe_total')})")
        subprocess.run([BIN, "block-pipe-clear", "--terminal", tid, "--id", str(b_big["id"]), "--all"], check=True, capture_output=True, timeout=4)
        b_rst = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        check(b_rst.get("pipe_stage", 0) == 0 and b_rst.get("pipe_total", 0) == 0, f"block-pipe-clear --all reset chain (got={b_rst.get('pipe_stage', 0)}/{b_rst.get('pipe_total', 0)})")

        run_cmd("clear")
        time.sleep(0.15)
        check(blocks().get("total_blocks") == 0, f"clear -> total_blocks={blocks().get('total_blocks')}")
        check(not (sp_path and os.path.exists(sp_path)), "clear cleaned up spooled disk file")
        subprocess.run([BIN, "exec", "--terminal", tid, "--text", "exit"], capture_output=True)
        rc = proc.wait(timeout=3)
        check(rc == 0 and not os.path.exists(sock), f"exit -> rc={rc}, sock_cleaned={not os.path.exists(sock)}")

        print(f"\nBACKEND SUMMARY: {len(fails)} failure(s)")
        return len(fails) == 0
    finally:
        stop.set()
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                pass
        os.close(master)
        subprocess.run([BIN, "clear-blocks", "--terminal", tid], capture_output=True)


def run_visual(shots_dir):
    os.makedirs(shots_dir, exist_ok=True)
    env = os.environ.copy()
    hypr_dirs = glob.glob(f"/run/user/{os.getuid()}/hypr/*")
    if hypr_dirs:
        env["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(hypr_dirs[0])

    def run(cmd, check=False):
        return subprocess.run(cmd, capture_output=True, text=True, check=check, env=env)

    def shot(name):
        p = os.path.join(shots_dir, name)
        run(["herdr-app", "shot", p], check=True)
        print(f"  SHOT: {p}")
        return p

    def get_active_herdr_term():
        st = json.loads(run(["herdr-app", "status"]).stdout)
        ls = json.loads(run(["herdr-app", "ls"]).stdout)
        tab_id = st.get("tab")
        for sp in ls.get("spaces", []):
            for t in sp.get("tabs", []):
                if t.get("id") == tab_id:
                    for p in t.get("terminals", []):
                        if p.get("terminal"):
                            return tab_id, p["terminal"]
        return tab_id, None

    # Save active agent/tab so we always restore focus cleanly
    init_st = json.loads(run(["herdr-app", "status"]).stdout)
    orig_agent = init_st.get("agent")
    orig_tab = init_st.get("tab")

    # Focus Herdr in Hyprland so wtype goes strictly to Herdr
    cl_raw = run(["hyprctl", "clients", "-j"]).stdout.strip()
    clients = json.loads(cl_raw) if cl_raw.startswith("[") else []
    for c in clients:
        if "herdr" in str(c.get("class", "")).lower():
            run(["hyprctl", "dispatch", "focuswindow", f"address:{c['address']}"])
            time.sleep(0.3)
            break

    fails = []

    def check(cond, msg):
        print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
        if not cond:
            fails.append(msg)

    tabs_to_close = []
    tids_to_clear = []
    try:
        print("\n=== VISUAL 1: EMPTY STATE (NO 'TERMINAL READY', NO 'N cmds') ===")
        run(["herdr-app", "do", "tab.new", "--folder", REPO_ROOT, "--name", "reg-1"], check=True)
        time.sleep(1.4)
        t1, tid1 = get_active_herdr_term()
        tabs_to_close.append(t1)
        tids_to_clear.append(tid1)
        shot("01_empty_clean.png")

        print("\n=== VISUAL 2: COLORED ANSI BLOCKS + ICONS + SCROLLBARS ===")
        for cmd in ["ls", "g status", "find comet -maxdepth 3 -type d"]:
            run([BIN, "exec", "--terminal", tid1, "--text", cmd])
            time.sleep(0.45)
        time.sleep(0.35)
        shot("02_ansi_blocks_icons.png")

        print("\n=== VISUAL 3: TAB & SHIFT+TAB COMPLETION + DRAFT ACROSS TABS ===")
        run(["wtype", "ls --"])
        time.sleep(0.2)
        # Switch to a second tab and back to verify draft persistence
        run(["herdr-app", "do", "tab.new", "--folder", REPO_ROOT, "--name", "reg-2"], check=True)
        time.sleep(0.9)
        t2, tid2 = get_active_herdr_term()
        tabs_to_close.append(t2)
        tids_to_clear.append(tid2)
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.45)
        run(["wtype", "-k", "Tab"])
        time.sleep(0.55)
        run(["wtype", "-k", "Tab"])
        time.sleep(0.2)
        run(["wtype", "-k", "Tab"])
        time.sleep(0.2)
        run(["wtype", "-M", "shift", "-k", "Tab", "-m", "shift"])
        time.sleep(0.25)
        shot("03_tab_shifttab_draft.png")
        run(["wtype", "-k", "Escape"])
        time.sleep(0.15)
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.2)

        print("\n=== VISUAL 4: CTRL+T FUZZY FILES ===")
        run(["wtype", "-M", "ctrl", "-k", "t", "-m", "ctrl"])
        time.sleep(0.4)
        run(["wtype", "shell.rs"])
        time.sleep(0.4)
        shot("04_ctrl_t_files.png")
        run(["wtype", "-k", "Return"])
        time.sleep(0.25)
        shot("04b_ctrl_t_inserted.png")
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.2)

        print("\n=== VISUAL 5: CTRL+R FUZZY HISTORY ===")
        run(["wtype", "-M", "ctrl", "-k", "r", "-m", "ctrl"])
        time.sleep(0.35)
        run(["wtype", "git"])
        time.sleep(0.45)
        shot("05_ctrl_r_filtered.png")
        run(["wtype", "-k", "Return"])
        time.sleep(0.25)
        shot("05b_ctrl_r_loaded.png")
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.2)

        print("\n=== VISUAL 6: ZSH VI-MODE + NATIVE GPUI CLIPBOARD YANK ===")
        sentinel = "echo vi_clip_ok_987"
        run(["wtype", sentinel])
        time.sleep(0.2)
        # Enter normal mode with Esc, yank whole line with yy (tests cx.write_to_clipboard!)
        run(["wtype", "-k", "Escape"])
        time.sleep(0.2)
        run(["wtype", "yy"])
        time.sleep(0.25)
        shot("06_vi_normal_yank.png")
        clip = run(["wl-paste", "-n"]).stdout
        check(clip == sentinel, f"vi `yy` wrote to clipboard via cx.write_to_clipboard (got={clip!r})")
        # Return to insert mode & clear
        run(["wtype", "i"])
        time.sleep(0.15)
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.2)

        # Live test standard terminal chords: Ctrl+H (BS), Ctrl+A, Ctrl+F, Ctrl+D, Ctrl+E, Ctrl+W, Ctrl+Y, Ctrl+[
        run(["wtype", "echo xchords_bad"])
        time.sleep(0.15)
        for _ in range(4):
            run(["wtype", "-M", "ctrl", "-k", "h", "-m", "ctrl"])
        run(["wtype", "-M", "ctrl", "-k", "a", "-m", "ctrl"])
        for _ in range(5):
            run(["wtype", "-M", "ctrl", "-k", "f", "-m", "ctrl"])
        run(["wtype", "-M", "ctrl", "-k", "d", "-m", "ctrl"])
        run(["wtype", "-M", "ctrl", "-k", "e", "-m", "ctrl"])
        run(["wtype", "-M", "ctrl", "-k", "w", "-m", "ctrl"])
        run(["wtype", "-M", "ctrl", "-k", "y", "-m", "ctrl"])
        time.sleep(0.15)
        run(["wtype", "-M", "ctrl", "-k", "bracketleft", "-m", "ctrl"])
        time.sleep(0.15)
        run(["wtype", "yy"])
        time.sleep(0.2)
        chord_clip = run(["wl-paste", "-n"]).stdout
        check(chord_clip == "echo chords", f"live terminal chords (^H/^A/^F/^D/^E/^W/^Y/^[) -> {chord_clip!r}")
        run(["wtype", "i"])
        time.sleep(0.1)
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.2)

        print("\n=== VISUAL 7: ^b t CLASSIC TOGGLE & RESTORE ===")
        run(["wtype", "-M", "ctrl", "-k", "b", "-m", "ctrl"])
        time.sleep(0.2)
        run(["wtype", "t"])
        time.sleep(0.5)
        shot("07_classic_toggle.png")
        run(["wtype", "-M", "ctrl", "-k", "b", "-m", "ctrl"])
        time.sleep(0.2)
        run(["wtype", "t"])
        time.sleep(0.5)
        shot("07b_modern_restored.png")

        print("\n=== VISUAL 8: LIVE ZOXIDE `zi` & FZF `ff` TUI HANDOFF ===")
        run([BIN, "exec", "--terminal", tid1, "--text", "zi"])
        time.sleep(0.95)
        shot("08_zi_tui.png")
        run(["wtype", "-k", "Escape"])
        time.sleep(0.75)

        run([BIN, "exec", "--terminal", tid1, "--text", "ff"])
        time.sleep(0.95)
        shot("09_ff_tui.png")
        run(["wtype", "-k", "Escape"])
        time.sleep(0.75)
        shot("09b_after_ff.png")

        print("\n=== VISUAL 9: MULTIPLE MODERN TABS + SPLIT-SCREEN & UNSPLIT ===")
        # Switch to reg-2, run distinct commands, verify isolated modern terminal per tab
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.6)
        run([BIN, "exec", "--terminal", tid2, "--text", "echo 'TAB_2_ISOLATED' && pwd"])
        time.sleep(0.5)
        shot("10_tab2_isolated_modern.png")

        # Switch back to reg-1 and verify reg-1 still shows its own blocks
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.5)
        shot("10b_tab1_isolated_modern.png")

        # Split reg-2 right directly from modern view (`^b v`!)
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.5)
        run(["wtype", "-M", "ctrl", "-k", "b", "-m", "ctrl"])
        time.sleep(0.2)
        run(["wtype", "v"])
        time.sleep(1.1)

        # Verify reg-2 now has 2 panes side-by-side (not full-screen!)
        ls_after_split = json.loads(run(["herdr-app", "ls"]).stdout)
        t2_terms = []
        for sp in ls_after_split.get("spaces", []):
            for t in sp.get("tabs", []):
                if t.get("id") == t2:
                    t2_terms = t.get("terminals", [])
        check(len(t2_terms) == 2, f"split reg-2 has 2 panes (got={len(t2_terms)})")
        for tt in t2_terms:
            if tt.get("terminal") and tt["terminal"] not in tids_to_clear:
                tids_to_clear.append(tt["terminal"])
        shot("11_tab2_split_screen.png")

        # While reg-2 is split, switching to reg-1 MUST still show reg-1 in modern view!
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.5)
        shot("11b_tab1_modern_while_tab2_split.png")

        # Switching back to reg-2 MUST still show reg-2 split!
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.5)
        shot("11c_tab2_still_split.png")

        # Close the second split pane -> reg-2 MUST auto-return to modern view!
        if len(t2_terms) == 2 and t2_terms[1].get("pane"):
            run(["herdr-app", "do", "pane.close", "--pane", t2_terms[1]["pane"]], check=True)
            time.sleep(0.8)
            shot("11d_tab2_unsplit_modern.png")

        print("\n=== VISUAL 10: NEW SPACE AUTO-NAMING & SPACES IN TAB COMPLETION ===")
        import tempfile, shutil
        sp_tmp_root = tempfile.mkdtemp(prefix="comet_vis_sp_")
        sp_dir = os.path.join(sp_tmp_root, "Srivatsa + Tamilselvi Wedding HD")
        os.makedirs(sp_dir)
        for fn in [
            "01 Srivatsa + Tamilselvi Ceremony.mp4",
            "02 Srivatsa + Tamilselvi Reception.mp4",
            "03 Wedding (HD) Highlights.mov",
            "04 Sub  Double Space.mkv",
            "05 Bonus Drone Footage.mp4",
        ]:
            open(os.path.join(sp_dir, fn), "w").close()
        sp_new_tid = None
        try:
            r_sp = run(["herdr-app", "do", "space.new"], check=True)
            sp_info = json.loads(r_sp.stdout)
            sp_new_id = sp_info.get("space")
            sp_new_tid = sp_info.get("terminal")
            if sp_new_tid:
                tids_to_clear.append(sp_new_tid)
            time.sleep(1.3)
            run([BIN, "exec", "--terminal", sp_new_tid, "--text", f"cd '{sp_dir}'"], check=True)
            sp_renamed = False
            got_sp_name = None
            for _ in range(10):
                time.sleep(0.25)
                ls_sp = json.loads(run(["herdr-app", "ls"]).stdout)
                sp_obj = next((s for s in ls_sp.get("spaces", []) if s.get("id") == sp_new_id), None)
                got_sp_name = (sp_obj or {}).get("name")
                if got_sp_name == "Srivatsa + Tamilselvi Wedding HD":
                    sp_renamed = True
                    break
            check(sp_renamed, f"new space auto-named from first tab cd (got={got_sp_name!r})")
            # Trigger Tab completion & cycle onto the first space-containing filename
            run(["wtype", "ls "])
            time.sleep(0.2)
            run(["wtype", "-k", "Tab"])
            time.sleep(0.6)
            run(["wtype", "-k", "Tab"])
            time.sleep(0.3)
            shot("12_tab_spaces_and_space_name.png")
            run(["wtype", "-k", "Escape"])
            time.sleep(0.15)
            run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
            time.sleep(0.15)
        finally:
            if sp_new_tid:
                run([BIN, "exec", "--terminal", sp_new_tid, "--text", "exit"])
                time.sleep(0.55)
            shutil.rmtree(sp_tmp_root, ignore_errors=True)

        print("\n=== VISUAL 11: HEAP SHOWS RUNNING COMMAND (NOT IDLE COMET-CORE) ===")
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.4)
        # Verify Phase 1 UI: ghost-text autosuggestion (`Ctrl+E`/`Ctrl+F`) + multi-line prompt (`Shift+Enter`)
        run(["wtype", "find com"])
        time.sleep(0.3)
        shot("13_ghost_text.png")
        run(["wtype", "-M", "ctrl", "-k", "f", "-m", "ctrl"])
        time.sleep(0.15)
        run(["wtype", "-M", "ctrl", "-k", "e", "-m", "ctrl"])
        time.sleep(0.15)
        run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
        time.sleep(0.15)
        run(["wtype", "for i in 1 2 3; do"])
        run(["wtype", "-M", "shift", "-k", "Return", "-m", "shift"])
        run(["wtype", "  echo \"line_$i\""])
        run(["wtype", "-M", "shift", "-k", "Return", "-m", "shift"])
        run(["wtype", "done"])
        time.sleep(0.25)
        shot("13_multiline_prompt.png")
        run(["wtype", "-k", "Return"])
        time.sleep(0.6)
        shot("13_multiline_ran.png")

        # Verify Edit Prompt in $EDITOR (`Esc` -> `v` opens auto-closing editor tab and loads edits back)
        run(["wtype", "echo from_prompt"])
        time.sleep(0.2)
        run(["wtype", "-k", "Escape"])
        time.sleep(0.15)
        run(["wtype", "v"])
        edit_tab_seen = False
        for _ in range(15):
            time.sleep(0.2)
            ls_ed = json.loads(run(["herdr-app", "ls"]).stdout)
            if any(
                t.get("name") == "edit prompt"
                for s in ls_ed.get("spaces", [])
                for t in s.get("tabs", [])
            ):
                edit_tab_seen = True
                break
        check(edit_tab_seen, "Esc+v opened auto-closing 'edit prompt' tab in $EDITOR")
        if edit_tab_seen:
            time.sleep(0.6)
            run(["wtype", "o"])
            time.sleep(0.15)
            run(["wtype", "echo from_editor"])
            time.sleep(0.15)
            run(["wtype", "-k", "Escape"])
            time.sleep(0.15)
            run(["wtype", ":wq"])
            run(["wtype", "-k", "Return"])
            edit_tab_closed = False
            for _ in range(15):
                time.sleep(0.2)
                ls_ed = json.loads(run(["herdr-app", "ls"]).stdout)
                if not any(
                    t.get("name") == "edit prompt"
                    for s in ls_ed.get("spaces", [])
                    for t in s.get("tabs", [])
                ):
                    edit_tab_closed = True
                    break
            check(edit_tab_closed, "'edit prompt' tab auto-closed after :wq")
            time.sleep(0.6)
            ls_after_ed = json.loads(run(["herdr-app", "ls"]).stdout)
            active_tab_after_ed = next(
                (t.get("id") for s in ls_after_ed.get("spaces", []) if s.get("active") for t in s.get("tabs", []) if t.get("active")),
                None,
            )
            check(active_tab_after_ed == t1, f"returned to origin tab reg-1 after $EDITOR close (got={active_tab_after_ed}, want={t1})")
            shot("14_edit_in_editor_returned.png")
            run(["wtype", "-M", "ctrl", "-k", "c", "-m", "ctrl"])
            time.sleep(0.15)

        # Verify Phase 2: Pure-vim Block Mode (Esc+K, gg/G, v+y yank, / live regex filter, K/J, r reuse)
        run(["wtype", "-k", "Escape"])
        time.sleep(0.15)
        run(["wtype", "K"])
        time.sleep(0.25)
        # Step up to the big `find` block (K x3: multiline -> ff -> zi -> find)
        for _ in range(3):
            run(["wtype", "K"])
            time.sleep(0.18)
        shot("16_block_mode_focused.png")
        # Jump to first line (gg), select 2 lines with v + j, yank with y -> verify clipboard!
        run(["wtype", "gg"])
        time.sleep(0.2)
        run(["wtype", "v"])
        time.sleep(0.15)
        run(["wtype", "j"])
        time.sleep(0.2)
        shot("16b_block_mode_visual.png")
        run(["wtype", "y"])
        time.sleep(0.25)
        bm_clip = run(["wl-paste", "--no-newline"]).stdout
        check(len(bm_clip.splitlines()) == 2, f"Block Mode v+j+y yanked 2 lines to clipboard (got={bm_clip!r})")
        # Per-block live regex filter (`/watch|render`) -> non-matching lines disappear & stay in Block Mode!
        run(["wtype", "/"])
        time.sleep(0.15)
        run(["wtype", "watch|render"])
        time.sleep(0.25)
        run(["wtype", "-k", "Return"])
        time.sleep(0.25)
        shot("16c_block_mode_regex_filter.png")
        # In filtered Block Mode: Space marks first line (after gg) + y yanks ONLY that filtered line!
        run(["wtype", "gg"])
        time.sleep(0.15)
        run(["wtype", "-k", "space"])
        time.sleep(0.15)
        run(["wtype", "y"])
        time.sleep(0.25)
        flt_clip = run(["wl-paste", "--no-newline"]).stdout
        check("render" in flt_clip and "\n" not in flt_clip, f"filtered Block Mode Space+y stayed in Block Mode & yanked matching line (got={flt_clip!r})")
        # Clear filter (`c`), then test `|` pipe stage chaining + H/L time-travel + r reuse!
        run(["wtype", "c"])
        time.sleep(0.2)
        run(["wtype", "|"])
        time.sleep(0.15)
        run(["wtype", "grep watch"])
        time.sleep(0.15)
        run(["wtype", "-k", "Return"])
        time.sleep(0.55)
        run(["wtype", "|"])
        time.sleep(0.15)
        run(["wtype", "wc -l"])
        time.sleep(0.15)
        run(["wtype", "-k", "Return"])
        time.sleep(0.55)
        shot("17_pipe_chain_stage2.png")
        # Step back with H to stage 1/2 (`grep watch`), verify visual before/after!
        run(["wtype", "H"])
        time.sleep(0.35)
        shot("17b_pipe_chain_stage1_H.png")
        # Step forward with L back to 2/2, then reset chain (`c`) and exit Block Mode (`q`)
        run(["wtype", "L"])
        time.sleep(0.3)
        run(["wtype", "c"])
        time.sleep(0.35)
        run(["wtype", "q"])
        time.sleep(0.2)

        # Verify ^b ? keymaps modal opens with COMET-TERM section
        run(["wtype", "-M", "ctrl", "-k", "b", "-m", "ctrl"])
        time.sleep(0.25)
        run(["wtype", "?"])
        time.sleep(0.45)
        shot("15_keymaps_comet_term.png")
        run(["wtype", "-k", "Escape"])
        time.sleep(0.25)

        run([BIN, "exec", "--terminal", tid1, "--text", "echo 'building...' && sleep 2.5"], check=True)
        time.sleep(1.3)
        shot("13_heap_running_cmd.png")
        time.sleep(2.1)
        shot("13b_heap_idle_clean.png")

        st = json.loads(run(["herdr-app", "status"]).stdout)
        check(st.get("errors") == [], f"herdr-app status errors={st.get('errors')}")
        print(f"\nVISUAL SUMMARY: {len(fails)} failure(s)")
        return len(fails) == 0
    finally:
        for t in tabs_to_close:
            if t:
                run(["herdr-app", "do", "tab.close", "--id", t])
                time.sleep(0.25)
        for tid in tids_to_clear:
            if tid:
                run([BIN, "clear-blocks", "--terminal", tid])
        if orig_agent:
            run(["herdr-app", "do", "agent.focus", "--terminal", orig_agent])
        elif orig_tab:
            run(["herdr-app", "do", "tab.select", "--id", orig_tab])
        print(f"Restored focus to agent={orig_agent or orig_tab}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", action="store_true", help="Run Gate 3 backend PTY regression suite")
    ap.add_argument("--visual", action="store_true", help="Run Gate 4 live Herdr visual regression suite")
    ap.add_argument("--all", action="store_true", help="Run both backend and visual suites")
    ap.add_argument("--shots-dir", default="/tmp/comet-term-shots", help="Directory for visual screenshots")
    args = ap.parse_args()
    if not (args.backend or args.visual or args.all):
        args.all = True

    ok = True
    if args.all or args.backend:
        ok = run_backend() and ok
    if args.all or args.visual:
        ok = run_visual(args.shots_dir) and ok
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
