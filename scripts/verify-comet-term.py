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
import base64
import fcntl
import glob
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

BIN = os.path.expanduser("~/.local/bin/comet-core")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def save_clipboard(env=None):
    try:
        r = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=2, env=env)
        if r.returncode == 0:
            return r.stdout
    except Exception:
        pass
    return None


def restore_clipboard(saved, env=None):
    if saved is None:
        return
    try:
        subprocess.run(["wl-copy"], input=saved, capture_output=True, timeout=2, env=env)
    except Exception:
        pass


def run_backend():
    tid = f"verify-reg-{os.getpid()}"
    saved_clip = save_clipboard()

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
    alt_exit_count = [0]

    def pty_reader():
        while not stop.is_set():
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = os.read(master, 16384)
                    if not data:
                        break
                    if b"\x1b[?1049l" in data or b"\x1b[?1047l" in data or b"\x1b[?47l" in data:
                        alt_exit_count[0] += 1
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
        sock = os.path.join(RUNTIME_DIR, "comet-shell", f"in.{tid}.sock")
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

        # C15: multi-line prefix must ONLY complete the last line and NEVER execute earlier lines
        blk_before_ml = blocks().get("total_blocks", 0)
        ml_items, ml_comp, ml_ms = complete("echo DO_NOT_EXEC_ML\ncat RE")
        time.sleep(0.2)
        blk_after_ml = blocks().get("total_blocks", 0)
        check(
            ml_comp == "cat README.md " and blk_after_ml == blk_before_ml,
            f"C15 multi-line complete did not execute line 1 ({ml_ms}ms, completed={ml_comp!r}, blocks={blk_before_ml}->{blk_after_ml})",
        )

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

        # Verify `--json` as an option VALUE is never stripped globally
        rf_j = subprocess.run([BIN, "files", "--cwd", REPO_ROOT, "--query", "--json", "--limit", "5"],
                              capture_output=True, text=True, timeout=5)
        fj_json = json.loads(rf_j.stdout) if rf_j.returncode == 0 and rf_j.stdout.strip() else {}
        rh_j = subprocess.run([BIN, "history", "--terminal", tid, "--query", "--json", "--limit", "5"],
                              capture_output=True, text=True, timeout=5)
        hj_json = json.loads(rh_j.stdout) if rh_j.returncode == 0 and rh_j.stdout.strip() else {}
        check(
            fj_json.get("kind") == "files" and hj_json.get("kind") == "history",
            f"options with literal --json value parsed cleanly (files={fj_json.get('kind')}, history={hj_json.get('kind')})",
        )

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

        # C16: fast alt-screen exit (<150ms) MUST forward `\x1b[?1049l` to stdout and return to blocks mode
        alt_before = alt_exit_count[0]
        subprocess.run([BIN, "prompt-mode", "--terminal", tid, "quiet"], capture_output=True)
        b_alt, fr_alt = run_cmd("printf '\\033[?1049hquick\\033[?1049l'; echo after_fast_alt", wait_s=3.5)
        alt_lines = "".join(s["text"] for l in (b_alt or {}).get("body", {}).get("lines", []) for s in l.get("spans", []))
        check(
            alt_exit_count[0] > alt_before and fr_alt.get("mode") == "blocks" and "after_fast_alt" in alt_lines,
            f"C16 fast alt-screen exit forwarded \\x1b[?1049l] (exits={alt_before}->{alt_exit_count[0]}, mode={fr_alt.get('mode')}, out={alt_lines!r})",
        )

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
        # C13/H20: atomic `--replace-stage 2` replaces stage 2 from stage 1 input, and stage-scoped snapshots don't collide
        rep_r = subprocess.run([BIN, "block-pipe", "--terminal", tid, "--id", str(b_big["id"]), "--cmd", "tail -n 1", "--replace-stage", "2"], capture_output=True, text=True, timeout=8)
        rep_ans = json.loads(rep_r.stdout) if rep_r.returncode == 0 and rep_r.stdout.strip() else {}
        b_rep = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        rep_txt = "".join(s["text"] for l in b_rep.get("body", {}).get("lines", []) for s in l.get("spans", [])).strip()
        check(
            rep_ans.get("stage") == 2 and rep_ans.get("total") == 2 and rep_txt == "TAIL_SPOOL_9999",
            f"C13 block-pipe --replace-stage 2 atomically replaced stage 2 (ans={rep_ans}, out={rep_txt!r})",
        )
        snap0 = json.loads(subprocess.run([BIN, "block-snapshot", "--terminal", tid, "--id", str(b_big["id"]), "--stage", "0"], check=True, capture_output=True, text=True, timeout=5).stdout)
        snap2 = json.loads(subprocess.run([BIN, "block-snapshot", "--terminal", tid, "--id", str(b_big["id"]), "--stage", "2"], check=True, capture_output=True, text=True, timeout=5).stdout)
        check(
            snap0.get("path", "").endswith("-s0.txt")
            and snap2.get("path", "").endswith("-s2.txt")
            and snap0.get("path") != snap2.get("path")
            and open(snap2["path"], "r").read().strip() == "TAIL_SPOOL_9999",
            f"H20 stage-scoped block-snapshot wrote distinct -s0/-s2 files (s0={snap0.get('path')}, s2={snap2.get('path')})",
        )
        subprocess.run([BIN, "block-pipe-clear", "--terminal", tid, "--id", str(b_big["id"])], check=True, capture_output=True, timeout=4)
        b_drop = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        check(b_drop.get("pipe_stage") == 1 and b_drop.get("pipe_total") == 1, f"block-pipe-clear dropped 1 stage (got={b_drop.get('pipe_stage')}/{b_drop.get('pipe_total')})")
        subprocess.run([BIN, "block-pipe-clear", "--terminal", tid, "--id", str(b_big["id"]), "--all"], check=True, capture_output=True, timeout=4)
        b_rst = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        check(b_rst.get("pipe_stage", 0) == 0 and b_rst.get("pipe_total", 0) == 0, f"block-pipe-clear --all reset chain (got={b_rst.get('pipe_stage', 0)}/{b_rst.get('pipe_total', 0)})")

        # Verify backgrounded child holding stdout/stderr open does NOT hang block-pipe past timeout
        t_bg0 = time.time()
        bg_r = subprocess.run(
            [BIN, "block-pipe", "--terminal", tid, "--id", str(b_big["id"]), "--cmd", "sleep 30 & echo bg_pipe_ok"],
            capture_output=True, text=True, timeout=5,
        )
        bg_dt = time.time() - t_bg0
        bg_ans = json.loads(bg_r.stdout) if bg_r.returncode == 0 and bg_r.stdout.strip() else {}
        b_bg = next((x for x in blocks().get("blocks", []) if x["id"] == b_big["id"]), {})
        bg_txt = "".join(s["text"] for l in b_bg.get("body", {}).get("lines", []) for s in l.get("spans", [])).strip()
        check(
            bg_ans.get("kind") == "pipe_stage" and bg_dt < 2.5 and "bg_pipe_ok" in bg_txt,
            f"block-pipe background child did not hang ({bg_dt:.2f}s, out={bg_txt!r})",
        )
        subprocess.run([BIN, "block-pipe-clear", "--terminal", tid, "--id", str(b_big["id"]), "--all"], check=True, capture_output=True, timeout=4)

        # Verify SpoolLineIndex sliding-window reads across the 676 KiB spooled block (head + tail)
        sp_head_r = subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(b_big["id"]), "--offset", "0", "--limit", "20"], capture_output=True, text=True, timeout=5)
        sp_head = json.loads(sp_head_r.stdout) if sp_head_r.returncode == 0 and sp_head_r.stdout.strip() else {}
        sp_h0 = "".join(s["text"] for s in (sp_head.get("lines") or [{}])[0].get("spans", [])) if sp_head.get("lines") else ""
        sp_tot = int(sp_head.get("total") or 0)
        sp_tail_r = subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(b_big["id"]), "--offset", str(max(0, sp_tot - 5)), "--limit", "10"], capture_output=True, text=True, timeout=5)
        sp_tail = json.loads(sp_tail_r.stdout) if sp_tail_r.returncode == 0 and sp_tail_r.stdout.strip() else {}
        sp_tlast = "".join(s["text"] for s in (sp_tail.get("lines") or [{}])[-1].get("spans", [])) if sp_tail.get("lines") else ""
        check(
            sp_head.get("kind") == "block_lines" and sp_head.get("offset") == 0 and sp_tot >= 9999 and "HEAD_SPOOL_0001" in sp_h0 and "TAIL_SPOOL_9999" in sp_tlast,
            f"spooled block-lines sliding window indexed head & tail (total={sp_tot}, head={sp_h0!r}, tail={sp_tlast!r})",
        )

        # Verify >1000-line untruncated-in-RAM block: total_lines, full block-filter, block-lines, block-copy, block-edit-push, block-diff
        b_seq, _ = run_cmd("seq 1 1050", 4.0)
        seq_id = b_seq["id"]
        check(
            b_seq.get("total_lines") == 1050 and b_seq["body"].get("truncated") is True and len(b_seq["body"].get("lines", [])) == 1000,
            f"seq 1 1050 reports total_lines=1050 with 1000 rendered (got total={b_seq.get('total_lines')}, rendered={len(b_seq['body'].get('lines', []))})",
        )
        flt_r = subprocess.run([BIN, "block-filter", "--terminal", tid, "--id", str(seq_id), "--pattern", "^1$"], capture_output=True, text=True, timeout=5)
        flt_ans = json.loads(flt_r.stdout) if flt_r.returncode == 0 and flt_r.stdout.strip() else {}
        flt_l0 = "".join(s["text"] for s in (flt_ans.get("lines") or [{}])[0].get("spans", [])) if flt_ans.get("lines") else ""
        check(
            flt_ans.get("kind") == "block_filter" and flt_ans.get("matched") == 1 and flt_ans.get("total") == 1050 and flt_l0 == "1",
            f"block-filter found hidden line ^1$ across all 1050 lines (matched={flt_ans.get('matched')}/{flt_ans.get('total')}, line={flt_l0!r})",
        )
        fln_r = subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(seq_id), "--limit", "10000"], capture_output=True, text=True, timeout=5)
        fln_ans = json.loads(fln_r.stdout) if fln_r.returncode == 0 and fln_r.stdout.strip() else {}
        fln_lines = fln_ans.get("lines") or []
        fln_first = "".join(s["text"] for s in fln_lines[0].get("spans", [])) if fln_lines else ""
        fln_last = "".join(s["text"] for s in fln_lines[-1].get("spans", [])) if fln_lines else ""
        check(
            fln_ans.get("kind") == "block_lines" and len(fln_lines) == 1050 and fln_first == "1" and fln_last == "1050",
            f"block-lines loaded all 1050 lines (len={len(fln_lines)}, first={fln_first!r}, last={fln_last!r})",
        )
        win_r = subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(seq_id), "--offset", "0", "--limit", "400"], capture_output=True, text=True, timeout=5)
        win_ans = json.loads(win_r.stdout) if win_r.returncode == 0 and win_r.stdout.strip() else {}
        win_lines = win_ans.get("lines") or []
        win_first = "".join(s["text"] for s in win_lines[0].get("spans", [])) if win_lines else ""
        win_last = "".join(s["text"] for s in win_lines[-1].get("spans", [])) if win_lines else ""
        check(
            win_ans.get("kind") == "block_lines" and win_ans.get("offset") == 0 and win_ans.get("total") == 1050 and len(win_lines) == 400 and win_first == "1" and win_last == "400",
            f"block-lines --offset 0 --limit 400 sliced exact window (len={len(win_lines)}, first={win_first!r}, last={win_last!r}, total={win_ans.get('total')})",
        )
        rng_r = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(seq_id), "--range", "0:2"], capture_output=True, text=True, timeout=5)
        rng_ans = json.loads(rng_r.stdout) if rng_r.returncode == 0 and rng_r.stdout.strip() else {}
        rng_clip = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=3).stdout
        check(
            rng_ans.get("kind") == "block_copy" and rng_ans.get("lines") == 3 and rng_clip == "1\n2\n3",
            f"block-copy --range 0:2 copied exact range (got={rng_clip!r})",
        )
        lns_r = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(seq_id), "--lines", "0,500,1049"], capture_output=True, text=True, timeout=5)
        lns_ans = json.loads(lns_r.stdout) if lns_r.returncode == 0 and lns_r.stdout.strip() else {}
        lns_clip = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=3).stdout
        check(
            lns_ans.get("kind") == "block_copy" and lns_ans.get("lines") == 3 and lns_clip == "1\n501\n1050",
            f"block-copy --lines 0,500,1049 copied exact scattered lines (got={lns_clip!r})",
        )
        bad_lns_r = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(seq_id), "--lines", "abc"], capture_output=True, text=True, timeout=5)
        check(
            bad_lns_r.returncode != 0,
            f"block-copy rejects invalid --lines abc instead of copying full block (rc={bad_lns_r.returncode})",
        )
        # Verify progress-bar `\r\x1b[K\n` parity between block-lines and block-copy --range
        b_cr, _ = run_cmd("printf 'first\\r\\n50%%\\r\\033[K\\nold\\r\\033[32mnew\\033[0m\\nlast\\n'", 3.0)
        cr_id = b_cr["id"]
        cr_ln = json.loads(subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(cr_id), "--offset", "0", "--limit", "10"], check=True, capture_output=True, text=True, timeout=5).stdout)
        cr_texts = ["".join(s["text"] for s in l.get("spans", [])) for l in cr_ln.get("lines", [])]
        cr_cp = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(cr_id), "--range", "0:3"], capture_output=True, text=True, timeout=5)
        cr_clip = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=3).stdout
        check(
            cr_ln.get("total") == 4 and cr_texts == ["first", "", "new", "last"] and cr_cp.returncode == 0 and cr_clip == "first\n\nnew\nlast",
            f"\\r\\x1b[K\\n parity across block-lines and block-copy --range (lines={cr_texts!r}, clip={cr_clip!r})",
        )
        # Verify spooled 1-line output with trailing blanks reports exact parsed total=1 (no mismatch loop)
        b_sp_bl, _ = run_cmd("python3 -c 'print(\"a\"*600000); print(\"\\n\"*5)'", 4.0)
        sp_bl_id = b_sp_bl["id"]
        sp_bl_ln = json.loads(subprocess.run([BIN, "block-lines", "--terminal", tid, "--id", str(sp_bl_id), "--offset", "0", "--limit", "400"], check=True, capture_output=True, text=True, timeout=5).stdout)
        check(
            bool(b_sp_bl.get("spool_path")) and sp_bl_ln.get("total") == 1 and len(sp_bl_ln.get("lines", [])) == 1,
            f"spooled 1-line + trailing blanks returns exact parsed total=1 (total={sp_bl_ln.get('total')}, len={len(sp_bl_ln.get('lines', []))})",
        )
        cp_r = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(seq_id), "--prefix", "$ seq 1 1050"], capture_output=True, text=True, timeout=5)
        cp_ans = json.loads(cp_r.stdout) if cp_r.returncode == 0 and cp_r.stdout.strip() else {}
        cp_clip = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=3).stdout
        cp_lines = cp_clip.splitlines()
        check(
            cp_ans.get("kind") == "block_copy" and cp_ans.get("lines") == 1050 and len(cp_lines) == 1051 and cp_lines[0] == "$ seq 1 1050" and cp_lines[1] == "1" and cp_lines[-1] == "1050",
            f"block-copy copied all 1050 output lines to clipboard (clip_lines={len(cp_lines)})",
        )
        # Test block-edit-push (no-op unchanged -> changed=False; modified -> edited stage + diff)
        exp_seq = json.loads(subprocess.run([BIN, "block-output", "--terminal", tid, "--id", str(seq_id)], check=True, capture_output=True, text=True, timeout=5).stdout)
        ep_orig = exp_seq["path"]
        ep_copy = ep_orig + ".same"
        shutil.copyfile(ep_orig, ep_copy)
        ed_noop = json.loads(subprocess.run([BIN, "block-edit-push", "--terminal", tid, "--id", str(seq_id), "--orig", ep_orig, "--edited", ep_copy], check=True, capture_output=True, text=True, timeout=5).stdout)
        check(ed_noop.get("changed") is False, f"block-edit-push skips unchanged file (ans={ed_noop})")
        exp_seq2 = json.loads(subprocess.run([BIN, "block-output", "--terminal", tid, "--id", str(seq_id)], check=True, capture_output=True, text=True, timeout=5).stdout)
        ep2_orig = exp_seq2["path"]
        ep2_mod = ep2_orig + ".mod"
        raw_txt = open(ep2_orig, "r").read()
        open(ep2_mod, "w").write("EDITED_LINE_1\n" + "\n".join(raw_txt.splitlines()[1:]) + "\n")
        ed_ok = json.loads(subprocess.run([BIN, "block-edit-push", "--terminal", tid, "--id", str(seq_id), "--orig", ep2_orig, "--edited", ep2_mod], check=True, capture_output=True, text=True, timeout=5).stdout)
        b_ed = next((x for x in blocks().get("blocks", []) if x["id"] == seq_id), {})
        check(
            ed_ok.get("changed") is True and ed_ok.get("stage") == 1 and b_ed.get("pipe_edited") == [True] and b_ed.get("pipe_added") == 1 and b_ed.get("pipe_removed") == 1,
            f"block-edit-push created edited stage +1 -1 (ans={ed_ok}, edited={b_ed.get('pipe_edited')})",
        )
        flt_p_r = subprocess.run([BIN, "block-filter", "--terminal", tid, "--id", str(seq_id), "--pattern", r"(?i)^edited_\Kline_1$"], capture_output=True, text=True, timeout=5)
        flt_p_ans = json.loads(flt_p_r.stdout) if flt_p_r.returncode == 0 and flt_p_r.stdout.strip() else {}
        check(
            flt_p_ans.get("kind") == "block_filter" and flt_p_ans.get("matched") == 1,
            f"block-filter supports PCRE2 (?i)^edited_\\Kline_1$ pattern (ans={flt_p_ans.get('kind')}, matched={flt_p_ans.get('matched')})",
        )
        env_no_wl = os.environ.copy()
        env_no_wl["WAYLAND_DISPLAY"] = ""
        cp_fail_r = subprocess.run([BIN, "block-copy", "--terminal", tid, "--id", str(seq_id)], capture_output=True, text=True, timeout=5, env=env_no_wl)
        cp_fail_ans = json.loads(cp_fail_r.stdout) if cp_fail_r.stdout.strip() else {}
        check(
            cp_fail_ans.get("kind") == "error",
            f"block-copy reports error when wl-copy fails (got={cp_fail_ans})",
        )
        # Verify stale expected_stage rejects push and preserves user's edited file on disk
        exp_seq3 = json.loads(subprocess.run([BIN, "block-output", "--terminal", tid, "--id", str(seq_id)], check=True, capture_output=True, text=True, timeout=5).stdout)
        ep3_orig = exp_seq3["path"]
        ep3_mod = ep3_orig + ".stale"
        open(ep3_mod, "w").write("MUST_SURVIVE\n")
        ed_stale_r = subprocess.run(
            [BIN, "block-edit-push", "--terminal", tid, "--id", str(seq_id), "--orig", ep3_orig, "--edited", ep3_mod, "--expected-stage", "99"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ed_stale = json.loads(ed_stale_r.stdout) if ed_stale_r.stdout.strip() else {}
        stale_kept = os.path.exists(ep3_mod)
        if stale_kept:
            os.remove(ep3_mod)
        check(
            ed_stale.get("kind") == "error" and "stage changed" in str(ed_stale.get("message", "")) and stale_kept and ed_stale.get("saved_path") == ep3_mod,
            f"block-edit-push rejects stale --expected-stage and preserves edited file (ans={ed_stale}, kept={stale_kept})",
        )
        df_r = subprocess.run([BIN, "block-diff", "--terminal", tid, "--id", str(seq_id)], capture_output=True, text=True, timeout=5)
        df_ans = json.loads(df_r.stdout) if df_r.returncode == 0 and df_r.stdout.strip() else {}
        df_texts = ["".join(s["text"] for s in l.get("spans", [])) for l in df_ans.get("lines", [])]
        check(
            df_ans.get("kind") == "block_diff" and df_ans.get("added") == 1 and df_ans.get("removed") == 1 and "-1" in df_texts and "+EDITED_LINE_1" in df_texts,
            f"block-diff returned unified diff (+{df_ans.get('added')} -{df_ans.get('removed')}, sample={df_texts[:5]})",
        )
        # Verify direct Rust `block-edit` round-trip (zero polling / zero .done files)
        fake_ed = f"/tmp/comet-fake-ed-{os.getpid()}.sh"
        with open(fake_ed, "w") as f:
            f.write('#!/bin/sh\nprintf "RUST_DIRECT_EDIT\\n" >> "$1"\n')
        os.chmod(fake_ed, 0o700)
        try:
            ed_env = os.environ.copy()
            ed_env["VISUAL"] = ""
            ed_env["EDITOR"] = fake_ed
            be_r = subprocess.run([BIN, "block-edit", "--terminal", tid, "--id", str(seq_id), "--expected-stage", "1"], capture_output=True, text=True, timeout=8, env=ed_env)
        finally:
            try:
                os.remove(fake_ed)
            except OSError:
                pass
        b_be = next((x for x in blocks().get("blocks", []) if x["id"] == seq_id), {})
        check(
            be_r.returncode == 0 and b_be.get("pipe_stage") == 2 and b_be.get("pipe_added", 0) == 1 and b_be.get("pipe_removed", 0) == 0,
            f"direct Rust block-edit pushed stage 2 cleanly (rc={be_r.returncode}, stage={b_be.get('pipe_stage')}, +{b_be.get('pipe_added', 0)} -{b_be.get('pipe_removed', 0)})",
        )
        # Verify aborting $EDITOR with non-zero exit (:cq) discards edits instead of pushing a stage
        abort_ed = f"/tmp/comet-abort-ed-{os.getpid()}.sh"
        with open(abort_ed, "w") as f:
            f.write('#!/bin/sh\nprintf "ABORTED_EDIT\\n" >> "$1"\nexit 1\n')
        os.chmod(abort_ed, 0o700)
        try:
            ab_env = os.environ.copy()
            ab_env["VISUAL"] = ""
            ab_env["EDITOR"] = abort_ed
            ab_r = subprocess.run([BIN, "block-edit", "--terminal", tid, "--id", str(seq_id), "--expected-stage", "2"], capture_output=True, text=True, timeout=8, env=ab_env)
        finally:
            try:
                os.remove(abort_ed)
            except OSError:
                pass
        b_ab = next((x for x in blocks().get("blocks", []) if x["id"] == seq_id), {})
        check(
            ab_r.returncode == 0 and b_ab.get("pipe_stage") == 2 and b_ab.get("pipe_total") == 2,
            f"block-edit aborts cleanly on non-zero editor exit (:cq) without pushing stage (stage={b_ab.get('pipe_stage')}/{b_ab.get('pipe_total')})",
        )
        # Verify block-pipe --expected-stage rejects stale stage without mutating existing stages,
        # and block-pipe-clear --expected-stage is a safe no-op when stage doesn't match
        bp_stale_r = subprocess.run(
            [BIN, "block-pipe", "--terminal", tid, "--id", str(seq_id), "--cmd", "echo STALE", "--expected-stage", "0"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        bp_stale = json.loads(bp_stale_r.stdout) if bp_stale_r.stdout.strip() else {}
        b_after_stale_bp = next((x for x in blocks().get("blocks", []) if x["id"] == seq_id), {})
        check(
            bp_stale.get("kind") == "error" and b_after_stale_bp.get("pipe_stage") == 2 and b_after_stale_bp.get("pipe_total") == 2,
            f"block-pipe --expected-stage rejected stale stage without mutating chain (ans={bp_stale}, stage={b_after_stale_bp.get('pipe_stage')}/{b_after_stale_bp.get('pipe_total')})",
        )
        subprocess.run(
            [BIN, "block-pipe-clear", "--terminal", tid, "--id", str(seq_id), "--expected-stage", "1"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        b_after_noop_clr = next((x for x in blocks().get("blocks", []) if x["id"] == seq_id), {})
        check(
            b_after_noop_clr.get("pipe_stage") == 2 and b_after_noop_clr.get("pipe_total") == 2,
            f"block-pipe-clear --expected-stage was a safe no-op on mismatched stage (stage={b_after_noop_clr.get('pipe_stage')}/{b_after_noop_clr.get('pipe_total')})",
        )
        # Verify chunked prompt-stage handles >128 KiB UTF-8 prompts cleanly and cleans up on --remove
        huge_prompt = ("echo 'hello 🌍'\n" * 9000)  # ~153 KiB UTF-8 (> Linux 128 KiB MAX_ARG_STRLEN)
        huge_b64 = base64.urlsafe_b64encode(huge_prompt.encode("utf-8")).decode("ascii").rstrip("=")
        staged_path = None
        chunk_sz = 48 * 1024
        for off in range(0, len(huge_b64), chunk_sz):
            piece = huge_b64[off : off + chunk_sz]
            ps_args = [BIN, "prompt-stage", "--terminal", tid, "--chunk-b64", piece]
            if staged_path:
                ps_args.extend(["--path", staged_path])
            ps_r = subprocess.run(ps_args, check=True, capture_output=True, text=True, timeout=5)
            ps_ans = json.loads(ps_r.stdout)
            if not staged_path:
                staged_path = ps_ans.get("path")
        staged_ok = bool(staged_path and os.path.exists(staged_path) and open(staged_path, "r", encoding="utf-8").read() == huge_prompt)
        staged_mode = (os.stat(staged_path).st_mode & 0o777) if staged_path and os.path.exists(staged_path) else None
        if staged_path:
            subprocess.run([BIN, "prompt-stage", "--remove", staged_path], check=True, capture_output=True, text=True, timeout=5)
        staged_removed = bool(staged_path and not os.path.exists(staged_path))
        trav_r = subprocess.run([BIN, "prompt-stage", "--remove", "/tmp/not-allowed.sh"], capture_output=True, text=True, timeout=5)
        check(
            staged_ok and staged_mode == 0o600 and staged_removed and trav_r.returncode != 0,
            f"prompt-stage staged 153 KiB UTF-8 in chunks with 0600 perms, removed cleanly, rejected bad path (ok={staged_ok}, mode={oct(staged_mode) if staged_mode else None}, rm={staged_removed}, trav_rc={trav_r.returncode})",
        )

        # Post-refactor audit regressions:
        # 1. --replace-stage 0 and invalid --expected-stage return BadArgs (non-zero)
        rep0_r = subprocess.run(
            [BIN, "block-pipe", "--terminal", tid, "--id", str(seq_id), "--cmd", "cat", "--replace-stage", "0"],
            capture_output=True, text=True, timeout=5,
        )
        check(rep0_r.returncode != 0, f"block-pipe --replace-stage 0 rejected as BadArgs (rc={rep0_r.returncode})")
        bad_exp_r = subprocess.run(
            [BIN, "block-pipe", "--terminal", tid, "--id", str(seq_id), "--cmd", "cat", "--expected-stage", "notanint"],
            capture_output=True, text=True, timeout=5,
        )
        check(bad_exp_r.returncode != 0, f"block-pipe --expected-stage notanint rejected as BadArgs (rc={bad_exp_r.returncode})")

        # 2. Control characters (`\x04` Ctrl-D / `\x1b` / `\t`) in `comet-core complete` must never kill bash
        subprocess.run([BIN, "complete", "--terminal", tid, "--text", "ls \x04\x1b[A\t--"], check=True, capture_output=True, timeout=3)
        time.sleep(0.25)
        b_ctrl_ok, _ = run_cmd("echo still_alive_after_ctrl_complete", 3.0)
        ctrl_out = "\n".join("".join(s["text"] for s in l.get("spans", [])) for l in (b_ctrl_ok or {}).get("body", {}).get("lines", []))
        check(
            "still_alive_after_ctrl_complete" in ctrl_out,
            f"control chars in complete prefix did not kill shell (out={ctrl_out!r})",
        )

        # 3. SIGKILLed TUI that entered alt_screen (`\x1b[?1049h`) must recover to mode='blocks' on CmdDone
        b_alt_kill, st_alt_kill = run_cmd(
            "python3 -c 'import os, signal, sys; sys.stdout.write(\"\\x1b[?1049h\"); sys.stdout.flush(); os.kill(os.getpid(), signal.SIGKILL)'",
            4.0,
        )
        check(
            st_alt_kill.get("mode") == "blocks" and st_alt_kill.get("alt_screen") is False,
            f"SIGKILLed alt-screen TUI recovered cleanly to blocks mode (mode={st_alt_kill.get('mode')}, alt={st_alt_kill.get('alt_screen')})",
        )

        # 4. Non-UTF-8 filename in `comet-core files` must not abort search
        nonutf8_dir = tempfile.mkdtemp(prefix="comet_reg_nonutf8_")
        try:
            open(os.path.join(nonutf8_dir.encode("utf-8"), b"aaa_\xff_bad.txt"), "wb").close()
            open(os.path.join(nonutf8_dir, "zzz_utf8_survivor.txt"), "w").close()
            fr = subprocess.run([BIN, "files", "--cwd", nonutf8_dir, "--query", "zzz_utf8_survivor"], capture_output=True, text=True, timeout=5)
            f_ans = json.loads(fr.stdout) if fr.returncode == 0 and fr.stdout.strip() else {}
            f_items = f_ans.get("items", [])
            check(
                any("zzz_utf8_survivor.txt" in it for it in f_items),
                f"comet-core files survived non-UTF-8 filename (items={f_items!r})",
            )
        finally:
            shutil.rmtree(nonutf8_dir, ignore_errors=True)

        # 5. >1 MiB single-line output `block-snapshot` must write non-empty valid UTF-8 prefix (not 0 bytes)
        b_big1, _ = run_cmd(
            "python3 -c 'import sys, time\nfor _ in range(3):\n  sys.stdout.write(\"A\" * 450000)\n  sys.stdout.flush()\n  time.sleep(0.05)\nsys.stdout.write(\"\\n\")'",
            5.0,
        )
        big1_id = b_big1["id"]
        snap_r = subprocess.run([BIN, "block-snapshot", "--terminal", tid, "--id", str(big1_id)], capture_output=True, text=True, timeout=6)
        snap_ans = json.loads(snap_r.stdout) if snap_r.returncode == 0 and snap_r.stdout.strip() else {}
        snap_path = snap_ans.get("path", "")
        snap_valid = False
        if snap_path and os.path.exists(snap_path):
            try:
                raw_snap = open(snap_path, "rb").read()
                raw_snap.decode("utf-8")
                snap_valid = len(raw_snap) > 100000 and len(raw_snap) <= 1024 * 1024
            except Exception:
                snap_valid = False
            try:
                os.remove(snap_path)
            except OSError:
                pass
        check(
            snap_ans.get("kind") == "block_snapshot" and snap_ans.get("lines") == 1 and snap_ans.get("truncated") is True and snap_valid,
            f"block-snapshot >1 MiB line 1 wrote valid UTF-8 prefix (ans={snap_ans}, valid={snap_valid})",
        )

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
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    proc.wait(timeout=2)
                except Exception:
                    pass
        try:
            os.close(master)
        except OSError:
            pass
        subprocess.run([BIN, "clear-blocks", "--terminal", tid], capture_output=True)
        restore_clipboard(saved_clip)


def run_visual(shots_dir, use_os_keys=False):
    pid = os.getpid()
    os.makedirs(shots_dir, exist_ok=True)
    env = os.environ.copy()
    saved_clip = save_clipboard(env=env)
    hypr_dirs = glob.glob(os.path.join(RUNTIME_DIR, "hypr", "*"))
    if hypr_dirs:
        env["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(hypr_dirs[0])

    def run(cmd, check=False):
        return subprocess.run(cmd, capture_output=True, text=True, check=check, env=env)

    def assert_herdr_active():
        """Hard safety guard: refuse to ever send global wtype keys unless Herdr is active."""
        aw_raw = run(["hyprctl", "activewindow", "-j"]).stdout.strip()
        aw = json.loads(aw_raw) if aw_raw.startswith("{") else {}
        cls = str(aw.get("class", "")).lower()
        if "herdr" not in cls:
            raise RuntimeError(
                f"SAFETY ABORT: Hyprland active window is {cls!r} (title={aw.get('title')!r}), NOT Herdr — refusing to send wtype keys!"
            )

    def safe_wtype(*args):
        assert_herdr_active()
        return run(["wtype", *args])

    def ipc_cmd(payload):
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return run(["herdr-app", "do", f"comet-term.ipc:{b64}"], check=True)

    def matrix_ipc(payload):
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return run(["herdr-app", "do", f"matrix.ipc:{b64}"], check=True)

    def send_text(text):
        if use_os_keys:
            safe_wtype(text)
        else:
            ipc_cmd({"op": "type", "text": text})

    def send_key(ks):
        if use_os_keys:
            kmap = {
                "tab": ["-k", "Tab"],
                "shift-tab": ["-M", "shift", "-k", "Tab", "-m", "shift"],
                "enter": ["-k", "Return"],
                "shift-enter": ["-M", "shift", "-k", "Return", "-m", "shift"],
                "escape": ["-k", "Escape"],
                "space": ["-k", "space"],
                "ctrl-[": ["-M", "ctrl", "-k", "bracketleft", "-m", "ctrl"],
            }
            if ks in kmap:
                safe_wtype(*kmap[ks])
            elif ks.startswith("ctrl-") and len(ks) == 6:
                safe_wtype("-M", "ctrl", "-k", ks[-1], "-m", "ctrl")
            else:
                safe_wtype(ks)
        else:
            ipc_cmd({"op": "key", "keystroke": ks})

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

    # Only touch Hyprland window focus if --os-keys was explicitly requested;
    # default mode uses 100% isolated Herdr IPC (never steals focus or sends wtype).
    if use_os_keys:
        cl_raw = run(["hyprctl", "clients", "-j"]).stdout.strip()
        clients = json.loads(cl_raw) if cl_raw.startswith("[") else []
        for c in clients:
            if "herdr" in str(c.get("class", "")).lower():
                run(["hyprctl", "dispatch", "focuswindow", f"address:{c['address']}"])
                time.sleep(0.3)
                break
        assert_herdr_active()

    fails = []

    def check(cond, msg):
        print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
        if not cond:
            fails.append(msg)

    tabs_to_close = []
    tids_to_clear = []
    try:
        print(f"\n=== VISUAL 1: EMPTY STATE (mode={'OS-KEYS (guarded)' if use_os_keys else 'ISOLATED HERDR IPC'}) ===")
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
        send_text("ls --")
        time.sleep(0.2)
        # Switch to a second tab and back to verify draft persistence
        run(["herdr-app", "do", "tab.new", "--folder", REPO_ROOT, "--name", "reg-2"], check=True)
        time.sleep(0.9)
        t2, tid2 = get_active_herdr_term()
        tabs_to_close.append(t2)
        tids_to_clear.append(tid2)
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.45)
        send_key("tab")
        time.sleep(0.55)
        send_key("tab")
        time.sleep(0.2)
        send_key("tab")
        time.sleep(0.2)
        send_key("shift-tab")
        time.sleep(0.25)
        shot("03_tab_shifttab_draft.png")
        send_key("escape")
        time.sleep(0.15)
        send_key("ctrl-c")
        time.sleep(0.2)

        print("\n=== VISUAL 4: CTRL+T FUZZY FILES ===")
        send_key("ctrl-t")
        time.sleep(0.4)
        send_text("shell.rs")
        time.sleep(0.4)
        shot("04_ctrl_t_files.png")
        send_key("enter")
        time.sleep(0.25)
        shot("04b_ctrl_t_inserted.png")
        send_key("ctrl-c")
        time.sleep(0.2)

        print("\n=== VISUAL 5: CTRL+R FUZZY HISTORY ===")
        send_key("ctrl-r")
        time.sleep(0.35)
        send_text("git")
        time.sleep(0.45)
        shot("05_ctrl_r_filtered.png")
        send_key("enter")
        time.sleep(0.25)
        shot("05b_ctrl_r_loaded.png")
        send_key("ctrl-c")
        time.sleep(0.2)

        print("\n=== VISUAL 6: ZSH VI-MODE + NATIVE GPUI CLIPBOARD YANK ===")
        sentinel = "echo vi_clip_ok_987"
        send_text(sentinel)
        time.sleep(0.2)
        send_key("escape")
        time.sleep(0.2)
        send_text("yy")
        time.sleep(0.25)
        shot("06_vi_normal_yank.png")
        clip = run(["wl-paste", "-n"]).stdout
        check(clip == sentinel, f"vi `yy` wrote to clipboard (got={clip!r})")
        send_text("i")
        time.sleep(0.15)
        send_key("ctrl-c")
        time.sleep(0.2)

        # Live test standard terminal chords: Ctrl+H (BS), Ctrl+A, Ctrl+F, Ctrl+D, Ctrl+E, Ctrl+W, Ctrl+Y, Ctrl+[
        send_text("echo xchords_bad")
        time.sleep(0.15)
        for _ in range(4):
            send_key("ctrl-h")
        send_key("ctrl-a")
        for _ in range(5):
            send_key("ctrl-f")
        send_key("ctrl-d")
        send_key("ctrl-e")
        send_key("ctrl-w")
        send_key("ctrl-y")
        time.sleep(0.15)
        send_key("ctrl-[")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        chord_clip = run(["wl-paste", "-n"]).stdout
        check(chord_clip == "echo chords", f"live terminal chords (^H/^A/^F/^D/^E/^W/^Y/^[) -> {chord_clip!r}")
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.2)

        # C14: vi Normal `^` and `d^` must work cleanly (isSpace exported)
        send_text("   echo caret_ok")
        time.sleep(0.15)
        send_key("escape")
        time.sleep(0.15)
        send_text("^")
        time.sleep(0.1)
        send_text("d0")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        caret_clip = run(["wl-paste", "-n"]).stdout
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.15)
        send_text("   echo dcaret_ok")
        time.sleep(0.15)
        send_key("escape")
        time.sleep(0.15)
        send_text("0")
        time.sleep(0.1)
        send_text("d^")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        dcaret_clip = run(["wl-paste", "-n"]).stdout
        check(
            caret_clip == "echo caret_ok" and dcaret_clip == "echo dcaret_ok",
            f"C14 vi Normal `^` and `d^` worked without ReferenceError (caret={caret_clip!r}, dcaret={dcaret_clip!r})",
        )
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.2)

        print("\n=== VISUAL 7: ^b t CLASSIC TOGGLE & RESTORE ===")
        if use_os_keys:
            send_key("ctrl-b")
            time.sleep(0.2)
            send_text("t")
        else:
            run(["herdr-app", "do", "ram.term"], check=True)
        time.sleep(0.5)
        shot("07_classic_toggle.png")
        if use_os_keys:
            send_key("ctrl-b")
            time.sleep(0.2)
            send_text("t")
        else:
            run(["herdr-app", "do", "ram.term"], check=True)
        time.sleep(0.5)
        shot("07b_modern_restored.png")

        print("\n=== VISUAL 8: LIVE ZOXIDE `zi` & FZF `ff` TUI HANDOFF ===")
        run([BIN, "exec", "--terminal", tid1, "--text", "zi"])
        time.sleep(0.95)
        shot("08_zi_tui.png")
        if use_os_keys:
            send_key("escape")
        else:
            run(["hc", "keys", tid1, "esc"], check=True)
        time.sleep(0.75)

        run([BIN, "exec", "--terminal", tid1, "--text", "ff"])
        time.sleep(0.95)
        shot("09_ff_tui.png")
        if use_os_keys:
            send_key("escape")
        else:
            run(["hc", "keys", tid1, "esc"], check=True)
        time.sleep(0.75)
        shot("09b_after_ff.png")

        print("\n=== VISUAL 9: MULTIPLE MODERN TABS + SPLIT-SCREEN & UNSPLIT ===")
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.6)
        run([BIN, "exec", "--terminal", tid2, "--text", "echo 'TAB_2_ISOLATED' && pwd"])
        time.sleep(0.5)
        shot("10_tab2_isolated_modern.png")

        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.5)
        shot("10b_tab1_isolated_modern.png")

        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.5)
        if use_os_keys:
            send_key("ctrl-b")
            time.sleep(0.2)
            send_text("v")
        else:
            run(["herdr-app", "do", "pane.split", "--direction", "right"], check=True)
        time.sleep(1.1)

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

        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.5)
        shot("11b_tab1_modern_while_tab2_split.png")

        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.5)
        shot("11c_tab2_still_split.png")

        if len(t2_terms) == 2 and t2_terms[1].get("pane"):
            run(["herdr-app", "do", "pane.close", "--pane", t2_terms[1]["pane"]], check=True)
            time.sleep(0.8)
            shot("11d_tab2_unsplit_modern.png")

        print("\n=== VISUAL 10: NEW SPACE AUTO-NAMING & SPACES IN TAB COMPLETION ===")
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
            else:
                check(False, f"space.new did not return a terminal id (info={sp_info})")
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
            send_text("ls ")
            time.sleep(0.2)
            send_key("tab")
            time.sleep(0.6)
            send_key("tab")
            time.sleep(0.3)
            shot("12_tab_spaces_and_space_name.png")
            send_key("escape")
            time.sleep(0.15)
            send_key("ctrl-c")
            time.sleep(0.15)
        finally:
            if sp_new_tid:
                run([BIN, "exec", "--terminal", sp_new_tid, "--text", "exit"])
                time.sleep(0.55)
            shutil.rmtree(sp_tmp_root, ignore_errors=True)

        print("\n=== VISUAL 11: GHOST TEXT, MULTILINE, $EDITOR, BLOCK MODE, FILTER, PIPE & HEAP ===")
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.4)
        send_text("find com")
        time.sleep(0.3)
        shot("13_ghost_text.png")
        send_key("ctrl-f")
        time.sleep(0.15)
        send_key("ctrl-e")
        time.sleep(0.15)
        send_key("ctrl-c")
        time.sleep(0.15)
        send_text("for i in 1 2 3; do")
        send_key("shift-enter")
        send_text("  echo \"line_$i\"")
        send_key("shift-enter")
        send_text("done")
        time.sleep(0.25)
        shot("13_multiline_prompt.png")
        send_key("enter")
        time.sleep(0.6)
        shot("13_multiline_ran.png")

        # C15: Tab completion on line 2 of a multi-line prompt completes line 2 without executing line 1
        blks_pre_tab = json.loads(run([BIN, "blocks", "--terminal", tid1]).stdout or "{}").get("total_blocks", 0)
        send_text("echo keep_line_one")
        send_key("shift-enter")
        send_text("cat RE")
        time.sleep(0.15)
        send_key("tab")
        time.sleep(0.6)
        send_key("escape")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        ml_tab_line2 = run(["wl-paste", "-n"]).stdout
        blks_post_tab = json.loads(run([BIN, "blocks", "--terminal", tid1]).stdout or "{}").get("total_blocks", 0)
        check(
            ml_tab_line2 == "cat README.md " and blks_post_tab == blks_pre_tab,
            f"C15 multi-line Tab completed line 2 without executing line 1 (line2={ml_tab_line2!r}, blocks={blks_pre_tab}->{blks_post_tab})",
        )
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.15)

        # Verify Edit Prompt in $EDITOR (`Esc` -> `v` opens auto-closing editor tab and loads edits back)
        send_text("echo from_prompt")
        time.sleep(0.2)
        send_key("escape")
        time.sleep(0.15)
        send_text("v")
        edit_tab_seen = False
        ed_tid = None
        ed_tab_id = None
        for _ in range(15):
            time.sleep(0.2)
            ls_ed = json.loads(run(["herdr-app", "ls"]).stdout)
            for s in ls_ed.get("spaces", []):
                for t in s.get("tabs", []):
                    if t.get("name") == "edit prompt":
                        edit_tab_seen = True
                        ed_tab_id = t.get("id")
                        for tm in t.get("terminals", []):
                            if tm.get("terminal"):
                                ed_tid = tm["terminal"]
                        break
            if edit_tab_seen:
                break
        check(edit_tab_seen, "Esc+v opened auto-closing 'edit prompt' tab in $EDITOR")
        if edit_tab_seen:
            time.sleep(0.6)
            if use_os_keys or not ed_tid:
                send_text("o")
                time.sleep(0.15)
                send_text("echo from_editor")
                time.sleep(0.15)
                send_key("escape")
                time.sleep(0.15)
                send_text(":wq")
                send_key("enter")
            else:
                run(["hc", "keys", ed_tid, "o"], check=True)
                time.sleep(0.15)
                run(["hc", "send", ed_tid, "echo from_editor"], check=True)
                time.sleep(0.15)
                run(["hc", "keys", ed_tid, "esc"], check=True)
                time.sleep(0.2)
                run(["herdr-app", "do", "terminal.send_key", "--terminal", ed_tid, "--keys", "shift-z"], check=True)
                time.sleep(0.1)
                run(["herdr-app", "do", "terminal.send_key", "--terminal", ed_tid, "--keys", "shift-z"], check=True)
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
            if not edit_tab_closed and ed_tab_id:
                tabs_to_close.append(ed_tab_id)
            check(edit_tab_closed, "'edit prompt' tab auto-closed after :wq")
            time.sleep(0.6)
            ls_after_ed = json.loads(run(["herdr-app", "ls"]).stdout)
            active_tab_after_ed = next(
                (t.get("id") for s in ls_after_ed.get("spaces", []) if s.get("active") for t in s.get("tabs", []) if t.get("active")),
                None,
            )
            check(active_tab_after_ed == t1, f"returned to origin tab reg-1 after $EDITOR close (got={active_tab_after_ed}, want={t1})")
            shot("14_edit_in_editor_returned.png")
            send_key("escape")
            time.sleep(0.15)
            send_text("yy")
            time.sleep(0.2)
            ed_prompt_clip = run(["wl-paste", "--no-newline"]).stdout
            check("echo from_editor" in ed_prompt_clip, f"$EDITOR prompt edit loaded back into prompt (got={ed_prompt_clip!r})")
            # Verify `u` in Normal mode still undoes the $EDITOR change back to the pre-editor prompt
            send_text("u")
            time.sleep(0.15)
            send_text("yy")
            time.sleep(0.2)
            ed_undo_clip = run(["wl-paste", "--no-newline"]).stdout
            check(ed_undo_clip == "echo from_prompt", f"u after $EDITOR prompt edit restored pre-editor draft (got={ed_undo_clip!r})")
            send_text("i")
            time.sleep(0.1)
            send_key("ctrl-c")
            time.sleep(0.15)

        # Verify multi-line Normal-mode `dd` deletes only the current line (never the whole prompt)
        send_text("echo keep_line_1")
        send_key("shift-enter")
        send_text("echo drop_line_2")
        time.sleep(0.15)
        send_key("escape")
        time.sleep(0.15)
        send_text("dd")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        ml_dd_clip = run(["wl-paste", "--no-newline"]).stdout
        check(ml_dd_clip == "echo keep_line_1", f"multi-line Normal-mode dd deleted only line 2 (remaining={ml_dd_clip!r})")
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.15)

        # Deterministic output block for Block Mode filter / pipe / Tab-guard tests
        run([BIN, "exec", "--terminal", tid1, "--text", "printf 'alpha_10\\nbeta_20\\ngamma_none\\ndelta_30\\n'"], check=True)
        time.sleep(0.55)

        # Verify Phase 2: Pure-vim Block Mode (Esc+K, gg/G, v+y yank, Tab guard, /\d+/ -> rg pipe chain, H/L)
        send_key("escape")
        time.sleep(0.15)
        send_text("K")
        time.sleep(0.25)
        shot("16_block_mode_focused.png")
        # Pressing Tab inside Block Mode must NOT leak into the hidden prompt
        send_key("tab")
        time.sleep(0.25)
        send_text("gg")
        time.sleep(0.2)
        send_text("v")
        time.sleep(0.15)
        send_text("j")
        time.sleep(0.2)
        shot("16b_block_mode_visual.png")
        send_text("y")
        time.sleep(0.25)
        bm_clip = run(["wl-paste", "--no-newline"]).stdout
        check(len(bm_clip.splitlines()) == 2 and bm_clip.startswith("alpha_10"), f"Block Mode v+j+y yanked 2 deterministic lines (got={bm_clip!r})")
        send_text("/")
        time.sleep(0.15)
        send_text(r"\d+")
        time.sleep(0.25)
        send_key("enter")
        time.sleep(0.25)
        shot("16c_block_mode_regex_filter.png")
        send_text("gg")
        time.sleep(0.15)
        send_key("space")
        time.sleep(0.15)
        send_text("y")
        time.sleep(0.25)
        flt_clip = run(["wl-paste", "--no-newline"]).stdout
        check(flt_clip == "alpha_10", f"filtered Block Mode /\\d+/ Space+y yanked matching line (got={flt_clip!r})")
        # Keep `/\d+/` active (3 lines) and press `|` directly (`wc -l`):
        # verifies JS regex `\d+` promoted to `rg` Stage 1 & piped into `wc -l` Stage 2 (`3`)!
        send_text("|")
        time.sleep(0.15)
        send_text("wc -l")
        time.sleep(0.15)
        send_key("enter")
        time.sleep(0.75)
        send_text("y")
        time.sleep(0.25)
        pipe_cnt_clip = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(pipe_cnt_clip == "3", f"active /\\d+/ filter promoted to rg Stage 1 & piped into wc -l (got={pipe_cnt_clip!r}, want='3')")
        shot("17_pipe_chain_stage2.png")
        # Step back with H to Stage 1/2 (`rg --color=never -i -- '\d+'`), verify filter stage preserved in history!
        send_text("H")
        time.sleep(0.35)
        shot("17b_pipe_chain_stage1_H.png")
        # Step forward with L back to 2/2, then reset chain (`c`) and exit Block Mode (`q`)
        send_text("L")
        time.sleep(0.3)
        send_text("c")
        time.sleep(0.35)
        send_text("q")
        time.sleep(0.2)
        # Confirm hidden prompt remained clean (Tab inside Block Mode did not mutate it)
        send_text("echo tab_guard_ok")
        time.sleep(0.15)
        send_key("escape")
        time.sleep(0.15)
        send_text("yy")
        time.sleep(0.2)
        tg_clip = run(["wl-paste", "--no-newline"]).stdout
        check(tg_clip == "echo tab_guard_ok", f"Tab in Block Mode did not leak to hidden prompt (got={tg_clip!r})")
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.15)

        # Verify Full-Output Copy (Y), Full-Output Filter (/), Fullscreen (f), Universal Diff (d) & Editable $EDITOR (e)
        run([BIN, "exec", "--terminal", tid1, "--text", "seq 1 1050"], check=True)
        time.sleep(0.65)
        send_key("escape")
        time.sleep(0.15)
        send_text("K")
        time.sleep(0.25)
        # 1. Y copies all 1050 output lines (+ $ seq 1 1050 header = 1051 lines)
        send_text("Y")
        time.sleep(0.55)
        full_cp = run(["wl-paste", "--no-newline"]).stdout.splitlines()
        check(
            len(full_cp) == 1051 and full_cp[1] == "1" and full_cp[-1] == "1050",
            f"Y copied full 1050 lines past 1000-line cap (got {len(full_cp)} lines)",
        )
        # 2. Full-output / filter finds hidden line 1 (^1$) outside the 1000-line viewport
        send_text("/")
        time.sleep(0.15)
        send_text("^1$")
        time.sleep(0.2)
        send_key("enter")
        time.sleep(0.55)
        send_text("y")
        time.sleep(0.25)
        full_flt = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(full_flt == "1", f"full-output / filter found hidden line ^1$ (got={full_flt!r})")
        send_text("c")
        time.sleep(0.2)
        # 2b. Inline sliding window (NOT fullscreen!): gg jumps to line 1 of 1050 right inside the inline card,
        # and v+G+y cross-window visual-yanks all 1050 lines cleanly!
        send_text("gg")
        time.sleep(0.45)
        shot("18a_inline_sliding_top.png")
        send_text("y")
        time.sleep(0.3)
        inl_top = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(inl_top == "1", f"inline sliding window gg scrolled to line 1 of 1050 (got={inl_top!r})")
        # 2c. Two truncated blocks BOTH scrolled to top simultaneously must stay steady (no ping-pong storm!)
        send_text("q")
        time.sleep(0.15)
        run([BIN, "exec", "--terminal", tid1, "--text", "seq 1 1100"], check=True)
        time.sleep(0.65)
        send_key("escape")
        time.sleep(0.15)
        send_text("K")
        time.sleep(0.25)
        send_text("gg")
        time.sleep(0.45)
        send_text("y")
        time.sleep(0.25)
        blk2_top = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(blk2_top == "1", f"two scrolled truncated blocks stayed steady (block2 top={blk2_top!r})")
        # Step back to previous block (`seq 1 1050`) with K, verify it still kept its top window cleanly
        send_text("K")
        time.sleep(0.25)
        send_text("y")
        time.sleep(0.25)
        blk1_top = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(blk1_top == "1", f"previous scrolled truncated block kept top window cleanly (block1 top={blk1_top!r})")
        shot("18a2_two_scrolled_blocks.png")
        send_text("v")
        time.sleep(0.15)
        send_text("G")
        time.sleep(0.3)
        send_text("y")
        time.sleep(0.45)
        cross_vis = run(["wl-paste", "--no-newline"]).stdout.splitlines()
        check(
            len(cross_vis) == 1050 and cross_vis[0] == "1" and cross_vis[-1] == "1050",
            f"cross-window visual v+G+y yanked all 1050 lines (got={len(cross_vis)}, first={cross_vis[0] if cross_vis else None!r}, last={cross_vis[-1] if cross_vis else None!r})",
        )
        # 2d. Verify mid-block cursor stays preserved across fullscreen toggle (`f` -> `f`)
        send_text("gg")
        time.sleep(0.35)
        for _ in range(15):
            send_text("j")
        time.sleep(0.2)
        send_text("f")
        time.sleep(0.35)
        send_text("f")
        time.sleep(0.35)
        send_text("y")
        time.sleep(0.25)
        mid_cur = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(mid_cur == "16", f"mid-block cursor stayed on line 16 across fullscreen enter+exit (got={mid_cur!r})")
        # 3. Fullscreen (`f`) expands block & uses the same sliding window (gg -> line 1!)
        send_text("f")
        time.sleep(0.45)
        shot("18_fullscreen_block.png")
        send_text("gg")
        time.sleep(0.4)
        send_text("y")
        time.sleep(0.3)
        fs_top = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(fs_top == "1", f"fullscreen (f) loaded line 1 of 1050 (got={fs_top!r})")
        # 3b. Filter /^1$/ inside fullscreen, then exit fullscreen (`f`): must still display line 1 (remote fallback)!
        send_text("/")
        time.sleep(0.15)
        send_text("^1$")
        time.sleep(0.2)
        send_key("enter")
        time.sleep(0.25)
        send_text("f")
        time.sleep(0.55)
        send_text("y")
        time.sleep(0.25)
        after_fs_flt = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(after_fs_flt == "1", f"exiting fullscreen preserved /^1$/ filter match on hidden line 1 (got={after_fs_flt!r})")
        send_text("c")
        time.sleep(0.2)
        send_text("f")
        time.sleep(0.45)
        # 4. Pipe + Universal diff toggle (`d`) inside fullscreen, then verify short diff preserves cursor entering fullscreen
        send_text("|")
        time.sleep(0.15)
        send_text("sed 's/^1$/ONE/'")
        time.sleep(0.15)
        send_key("enter")
        time.sleep(0.75)
        send_text("d")
        time.sleep(0.55)
        shot("18b_fullscreen_diff.png")
        send_text("f")
        time.sleep(0.25)
        send_text("j")
        time.sleep(0.15)
        send_text("f")
        time.sleep(0.4)
        send_text("y")
        time.sleep(0.25)
        kept_cur_diff = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(kept_cur_diff == "-1", f"short diff entering fullscreen preserved cursor on line 2 (got={kept_cur_diff!r})")
        # 4b. Sticky diff across Stage 0 (H -> original output -> L -> diff automatically resumes!)
        send_text("H")
        time.sleep(0.45)
        send_text("gg")
        time.sleep(0.35)
        shot("18c_diff_stage0_paused.png")
        send_text("y")
        time.sleep(0.25)
        st0_orig = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(st0_orig == "1", f"H to Stage 0 showed clean original output while keeping diff sticky (got={st0_orig!r})")
        send_text("L")
        time.sleep(0.6)
        shot("18d_diff_resumed_on_L.png")
        send_text("j")
        time.sleep(0.15)
        send_text("y")
        time.sleep(0.25)
        st1_resumed = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(st1_resumed == "-1", f"L from Stage 0 automatically resumed diff without pressing d again (got={st1_resumed!r})")
        # Pressing d at Stage 0 explicitly turns sticky diff off, so L returns to normal output
        send_text("H")
        time.sleep(0.4)
        send_text("d")
        time.sleep(0.2)
        send_text("L")
        time.sleep(0.45)
        send_text("gg")
        time.sleep(0.35)
        send_text("y")
        time.sleep(0.25)
        st1_plain = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(st1_plain == "ONE", f"d at Stage 0 disabled sticky diff so L showed normal stage output (got={st1_plain!r})")
        send_text("f")
        time.sleep(0.25)
        send_text("c")
        time.sleep(0.35)
        # 5. Open block output in $EDITOR (`e`), modify line 1, save (:wq / ZZ) -> creates amber edited stage + diff
        send_text("e")
        out_ed_seen = False
        out_ed_tid = None
        out_ed_tab = None
        for _ in range(15):
            time.sleep(0.2)
            ls_oe = json.loads(run(["herdr-app", "ls"]).stdout)
            for s in ls_oe.get("spaces", []):
                for t in s.get("tabs", []):
                    if str(t.get("name", "")).startswith("output:"):
                        out_ed_seen = True
                        out_ed_tab = t.get("id")
                        for tm in t.get("terminals", []):
                            if tm.get("terminal"):
                                out_ed_tid = tm["terminal"]
                        break
            if out_ed_seen:
                break
        check(out_ed_seen, "Block Mode `e` opened output in $EDITOR tab")
        if out_ed_seen:
            time.sleep(0.65)
            if use_os_keys or not out_ed_tid:
                send_text("gg")
                time.sleep(0.1)
                send_text("C")
                time.sleep(0.1)
                send_text("EDITED_FROM_VIM")
                time.sleep(0.15)
                send_key("escape")
                time.sleep(0.15)
                send_text(":wq")
                send_key("enter")
            else:
                run(["hc", "keys", out_ed_tid, "g"], check=True)
                run(["hc", "keys", out_ed_tid, "g"], check=True)
                time.sleep(0.1)
                run(["herdr-app", "do", "terminal.send_key", "--terminal", out_ed_tid, "--keys", "shift-c"], check=True)
                time.sleep(0.15)
                run(["hc", "send", out_ed_tid, "EDITED_FROM_VIM"], check=True)
                time.sleep(0.15)
                run(["hc", "keys", out_ed_tid, "esc"], check=True)
                time.sleep(0.2)
                run(["herdr-app", "do", "terminal.send_key", "--terminal", out_ed_tid, "--keys", "shift-z"], check=True)
                time.sleep(0.1)
                run(["herdr-app", "do", "terminal.send_key", "--terminal", out_ed_tid, "--keys", "shift-z"], check=True)
            out_ed_closed = False
            for _ in range(15):
                time.sleep(0.2)
                ls_oe = json.loads(run(["herdr-app", "ls"]).stdout)
                if not any(
                    str(t.get("name", "")).startswith("output:")
                    for s in ls_oe.get("spaces", [])
                    for t in s.get("tabs", [])
                ):
                    out_ed_closed = True
                    break
            if not out_ed_closed and out_ed_tab:
                tabs_to_close.append(out_ed_tab)
            check(out_ed_closed, "output $EDITOR tab auto-closed after save")
            time.sleep(0.85)
            shot("19_edited_stage.png")
            send_text("d")
            time.sleep(0.55)
            shot("19b_edited_stage_diff.png")
            # Yank line 2 of the unified diff (`-1`) to verify returning from $EDITOR restored Block Mode & diff toggled cleanly
            send_text("j")
            time.sleep(0.15)
            send_text("y")
            time.sleep(0.25)
            ed_diff_line = run(["wl-paste", "--no-newline"]).stdout.strip()
            check(ed_diff_line == "-1", f"edited stage returned in Block Mode & `d` showed unified diff (line 2={ed_diff_line!r})")
            send_text("d")
            time.sleep(0.2)
            send_text("c")
            time.sleep(0.3)
        send_text("q")
        time.sleep(0.2)

        # Verify ^b ? keymaps modal opens with COMET-TERM section
        if use_os_keys:
            send_key("ctrl-b")
            time.sleep(0.25)
            send_text("?")
        else:
            run(["herdr-app", "do", "ram.keys"], check=True)
        time.sleep(0.45)
        shot("15_keymaps_comet_term.png")
        if use_os_keys:
            send_key("escape")
        else:
            run(["herdr-app", "do", "ram.keys-close"], check=True)
        time.sleep(0.25)

        run([BIN, "exec", "--terminal", tid1, "--text", "echo 'building...' && sleep 2.5"], check=True)
        time.sleep(1.3)
        shot("13_heap_running_cmd.png")
        time.sleep(2.1)
        shot("13b_heap_idle_clean.png")

        print("\n=== VISUAL 12: TAB STATE PERSISTENCE, FILES FOCUS, DROP HARDENING & ^b w NAVIGATE ===")
        # 12a. Diff mode, cursor, Block Mode & fullscreen persist across tab switch (reg-1 -> reg-2 -> reg-1)
        run([BIN, "exec", "--terminal", tid1, "--text", "seq 1 5"], check=True)
        time.sleep(0.55)
        send_key("escape")
        time.sleep(0.15)
        send_text("K")
        time.sleep(0.25)
        send_text("|")
        time.sleep(0.15)
        send_text("sed 's/^1$/ONE/'")
        time.sleep(0.15)
        send_key("enter")
        time.sleep(0.7)
        send_text("d")
        time.sleep(0.5)
        # Move diff cursor to line 2 (`-1`) and enter fullscreen before switching tabs
        send_text("j")
        time.sleep(0.15)
        send_text("f")
        time.sleep(0.35)
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.45)
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.75)
        # Should ALREADY be back in fullscreen Block Mode with diff on AND cursor still on line 2 (`-1`)!
        send_text("y")
        time.sleep(0.25)
        diff_after_switch = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(diff_after_switch == "-1", f"diff + cursor + Block Mode + fullscreen persisted across tab switch (line 2={diff_after_switch!r})")
        shot("20_diff_persisted_across_tabs.png")
        # Exit fullscreen + diff, apply / filter + cursor, verify filter + cursor persist across tab switch too!
        send_text("f")
        time.sleep(0.25)
        send_text("d")
        time.sleep(0.25)
        send_text("c")
        time.sleep(0.35)
        send_text("/")
        time.sleep(0.15)
        send_text("[24]")
        time.sleep(0.2)
        send_key("enter")
        time.sleep(0.2)
        send_text("gg")
        time.sleep(0.15)
        run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
        time.sleep(0.4)
        run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
        time.sleep(0.65)
        send_text("y")
        time.sleep(0.25)
        flt_after_switch = run(["wl-paste", "--no-newline"]).stdout.strip()
        check(flt_after_switch == "2", f"block / filter + cursor + Block Mode persisted across tab switch (got={flt_after_switch!r})")
        send_text("c")
        time.sleep(0.2)
        send_text("q")
        time.sleep(0.2)

        # 12b. Files focus round-trip (^b F -> ^b l -> ^b h -> drop paths -> ^b h -> ^b S)
        run(["herdr-app", "do", "ram.files"], check=True)
        time.sleep(0.45)
        shot("21_files_focused.png")
        run(["herdr-app", "do", "mod.open", "--name", "prefix"], check=True)
        time.sleep(0.25)
        run(["herdr-app", "do", "prefix.pane.go:right"], check=True)
        time.sleep(0.5)
        shot("21b_ctrlb_l_modern_term.png")
        run(["herdr-app", "do", "mod.open", "--name", "prefix"], check=True)
        time.sleep(0.25)
        run(["herdr-app", "do", "prefix.pane.go:left"], check=True)
        time.sleep(0.5)
        shot("21c_ctrlb_h_back_to_files.png")

        # 12c. Drop paths: refuses control characters, quotes spaces/globs, & focuses modern term
        bad_drop = base64.urlsafe_b64encode(
            json.dumps({"op": "drop", "paths": ["/tmp/evil\nrm -rf /", "/tmp/esc\x1b[31m.txt", "/tmp/nul\x00x"]}).encode()
        ).decode().rstrip("=")
        run(["herdr-app", "do", f"comet-term.ipc:{bad_drop}"], check=True)
        time.sleep(0.3)
        drop_payload = base64.urlsafe_b64encode(
            json.dumps({"op": "drop", "paths": ["/tmp/alpha.txt", "/tmp/my file (1)*.txt", "/tmp/bad\rpath"]}).encode()
        ).decode().rstrip("=")
        run(["herdr-app", "do", f"comet-term.ipc:{drop_payload}"], check=True)
        time.sleep(0.45)
        shot("22_drop_paths_focused.png")
        send_key("escape")
        time.sleep(0.15)
        send_text("yy")
        drop_clip = ""
        for _ in range(6):
            time.sleep(0.2)
            drop_clip = run(["wl-paste", "--no-newline"]).stdout
            if drop_clip == "/tmp/alpha.txt '/tmp/my file (1)*.txt' ":
                break
        check(
            drop_clip == "/tmp/alpha.txt '/tmp/my file (1)*.txt' ",
            f"dropped paths refused control chars & quoted literal globs/spaces (got={drop_clip!r})",
        )
        send_text("i")
        time.sleep(0.1)
        send_key("ctrl-c")
        time.sleep(0.15)
        run(["herdr-app", "do", "mod.open", "--name", "prefix"], check=True)
        time.sleep(0.25)
        run(["herdr-app", "do", "prefix.ram.stack"], check=True)
        time.sleep(0.45)

        # 12d. ^b w navigate across spaces: modern term must NOT steal focus while navigating, and regains focus on stay
        sp_before_nav = json.loads(run(["herdr-app", "status"]).stdout).get("space")
        ls_all = json.loads(run(["herdr-app", "ls"]).stdout)
        if len(ls_all.get("spaces", [])) >= 2:
            run(["herdr-app", "do", "mod.open", "--name", "prefix"], check=True)
            time.sleep(0.25)
            run(["herdr-app", "do", "prefix.navigate"], check=True)
            time.sleep(0.3)
            run(["herdr-app", "do", "prefix.pane.go:down"], check=True)
            time.sleep(0.45)
            sp_nav_down = json.loads(run(["herdr-app", "status"]).stdout).get("space")
            check(sp_nav_down != sp_before_nav, f"^b w j stepped to another space ({sp_nav_down} != {sp_before_nav})")
            run(["herdr-app", "do", "prefix.pane.go:up"], check=True)
            time.sleep(0.55)
            st_nav_modern = json.loads(run(["herdr-app", "status"]).stdout)
            check(
                st_nav_modern.get("space") == sp_before_nav and "prefix" in st_nav_modern.get("overlays", []),
                f"^b w stayed open over modern term space (overlays={st_nav_modern.get('overlays')})",
            )
            shot("23_nav_modern_no_steal.png")
            run(["herdr-app", "do", "prefix.pane.go:down"], check=True)
            time.sleep(0.4)
            sp_nav_down2 = json.loads(run(["herdr-app", "status"]).stdout).get("space")
            check(sp_nav_down2 != sp_before_nav, "^b w still moved away from modern term on second j")
            run(["herdr-app", "do", "prefix.pane.go:up"], check=True)
            time.sleep(0.45)
            run(["herdr-app", "do", "prefix.stay"], check=True)
            time.sleep(0.55)
            st_after_nav = json.loads(run(["herdr-app", "status"]).stdout)
            check("prefix" not in st_after_nav.get("overlays", []), f"^b w closed cleanly on stay (overlays={st_after_nav.get('overlays')})")
            shot("23b_nav_after_stay_focused.png")

        # 13. Matrix modular visual canvas (Start/Out bookends, full-width ANSI-clean output + Wrap/Copy,
        #     pinned scrollable Wire Monitor, centered port ring, cat path suggestions + Herdr Files drop, Run hint bar!)
        mx_log = f"/tmp/mx_vis_verify_{pid}.jsonl"
        with open(mx_log, "w") as _mf:
            _mf.write(
                '{"id":1,"lvl":"ERROR","msg":"drwxr-xr-x - paracite 31 Dec 05:22 Desktop_Full_Name_Visible_🔥🚀"}\n'
                '{"id":2,"lvl":"INFO","msg":"health_ok"}\n'
                '{"id":3,"lvl":"ERROR","msg":"db_timeout_retry_with_long_untruncated_line_check_end"}\n'
                '{"id":4,"lvl":"ERROR","msg":"net_drop"}\n'
                '{"id":5,"lvl":"ERROR","msg":"auth_fail"}\n'
                '{"id":6,"lvl":"ERROR","msg":"cache_miss"}\n'
                '{"id":7,"lvl":"INFO","msg":"ping_ok"}\n'
                '{"id":8,"lvl":"ERROR","msg":"disk_slow"}\n'
                '{"id":9,"lvl":"ERROR","msg":"queue_full"}\n'
                '{"id":10,"lvl":"ERROR","msg":"tls_reset"}\n'
                '{"id":11,"lvl":"ERROR","msg":"worker_oom"}\n'
                '{"id":12,"lvl":"ERROR","msg":"shard_lag"}\n'
                '{"id":13,"lvl":"ERROR","msg":"rpc_retry"}\n'
                '{"id":14,"lvl":"ERROR","msg":"dns_nx"}\n'
                '{"id":15,"lvl":"ERROR","msg":"pool_empty"}\n'
                '{"id":16,"lvl":"INFO","msg":"ready"}\n'
            )
        try:
            mx_tab, mx_tid = get_active_herdr_term()
            # First run `cat <mx_log>` so a real executed block exists in Modern Term for Blocks shelf + Container test,
            # then put `cat <mx_log>` in the prompt and open Matrix from the Prompt icon (`open-matrix-prompt`)!
            send_text(f"cat {mx_log}")
            time.sleep(0.15)
            send_key("enter")
            time.sleep(0.85)
            send_text(f"cat {mx_log}")
            time.sleep(0.15)
            ipc_cmd({"op": "open-matrix-prompt"})
            time.sleep(1.1)
            # Shot 24: Prompt Matrix opens with `IN` (left) + `cat` + `OUT` (right) + vertical Category sidebar!
            shot("24_matrix_start_out_kdl_palette.png")

            # Block nodes: 1=cat, 2=IN, 3=OUT. Splice grep ("ERROR") between cat (1) -> OUT (3) -> node 4=grep!
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "grep", "target_node": 1, "target_port": "out", "target_side": "out"}})
            time.sleep(0.35)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "text", "value": "ERROR"}})
            time.sleep(0.35)
            # Drop Tap (node 5) tapping grep (4), resize Tap to 34x20, plus unrouted scratch grep (node 6)!
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "tap", "gx": 62, "gy": 16}})
            time.sleep(0.3)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 4, "from_port": "out", "to_node": 5, "to_port": "in"}})
            time.sleep(0.3)
            matrix_ipc({"action": "cmd", "payload": {"op": "resize_node", "node_id": 5, "gw": 34, "gh": 20}})
            time.sleep(0.3)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "grep", "gx": 22, "gy": 18}, "fit": True})
            time.sleep(0.35)
            cam_dump = f"/tmp/mx_cam_verify_{pid}.json"
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "inspectorWidth": 380, "dumpCameraTo": cam_dump})
            time.sleep(0.2)
            cam_before = json.loads(open(cam_dump, "r", encoding="utf-8").read()) if os.path.isfile(cam_dump) else {}
            matrix_ipc({"action": "ui", "runHere": True, "inspectorWidth": 520, "hoverRun": True, "dumpCameraTo": cam_dump})
            time.sleep(0.45)
            cam_after = json.loads(open(cam_dump, "r", encoding="utf-8").read()) if os.path.isfile(cam_dump) else {}
            check(
                cam_before.get("inspectorWidth") == 380
                and cam_after.get("inspectorWidth") == 520
                and (cam_after.get("panX", 0) - cam_before.get("panX", 0)) == -140,
                f"Inspector resize compensated camera.panX by -140 so grid stays pinned (before={cam_before}, after={cam_after})",
            )
            try:
                os.remove(cam_dump)
            except OSError:
                pass
            # Shot 25a: Wide Left Inspector showing FULL untruncated line + Wrap/Copy + Green Run dot + Bottom Hint Bar + IN/OUT + Unrouted scratch node + Tap!
            shot("25a_matrix_fullwidth_out_run_hint_unrouted.png")
            matrix_ipc({"action": "ui", "hoverRun": False, "inspectorWidth": 380})
            time.sleep(0.2)

            # Shot 25a2: Zoomed Tap centered on canvas with Wrap + Line Numbers (`#`) + Copy (`⧉`) + scrollbar & resize grip!
            matrix_ipc({"action": "ui", "tapOpts": {"nodeId": 5, "wrap": True, "lineNums": True}, "zoom": 0.92, "centerNodeId": 5})
            time.sleep(0.35)
            shot("25a2_matrix_tap_wrap_linenums_scrollbar.png")
            matrix_ipc({"action": "ui", "tapOpts": {"nodeId": 5, "wrap": False, "lineNums": False}, "fit": True})
            time.sleep(0.2)

            # Shot 25a3: Unified WYSIWYG Mods Browser drag ghost + flush docking preview + zero 44px chrome drift check!
            pg_dump = f"/tmp/mx_pghost_verify_{pid}.json"
            try:
                os.remove(pg_dump)
            except OSError:
                pass
            # Bitwig 4-mode DropIntent verification (commit-on-drop, ZERO live hover pushing!):
            #   1) `module_edge` -> tall vertical glowing insertion bar along right side of node 6
            matrix_ipc({"action": "ui", "zoom": 0.78, "centerNodeId": 6})
            time.sleep(0.2)
            matrix_ipc({"action": "ui", "previewPaletteGhost": {"nodeType": "grep", "targetNodeId": 6, "mode": "edge", "side": "right", "dumpTo": pg_dump}})
            time.sleep(0.35)
            pg_edge = json.loads(open(pg_dump, "r", encoding="utf-8").read()) if os.path.isfile(pg_dump) else {}
            check(
                pg_edge.get("stageOff", {}).get("top") == 229
                and pg_edge.get("intentKind") == "module_edge"
                and pg_edge.get("docked") is True
                and pg_edge.get("dockSide") == "right"
                and pg_edge.get("livePushCount") == 0,
                f"Bitwig Mode 2 (module_edge tall vertical bar, 0 live push, top=229): state={pg_edge}",
            )
            shot("25a3_matrix_bitwig_edge_bar.png")

            #   2) `single_port` -> compact port-sized bounding box right on grep's `arg:text` (Pattern) jack!
            matrix_ipc({"action": "ui", "previewPaletteGhost": {"nodeType": "cat", "targetNodeId": 6, "mode": "port", "portId": "arg:text", "portSide": "in", "dumpTo": pg_dump}})
            time.sleep(0.35)
            pg_port = json.loads(open(pg_dump, "r", encoding="utf-8").read()) if os.path.isfile(pg_dump) else {}
            check(
                pg_port.get("intentKind") == "single_port" and pg_port.get("targetPort") == "arg:text" and pg_port.get("livePushCount") == 0,
                f"Bitwig Mode 1 (single_port compact box on arg:text Pattern jack): state={pg_port}",
            )
            shot("25a4_matrix_bitwig_port_box.png")

            #   3) `module_body` -> swap/replace bounding frame around stationary node 6!
            matrix_ipc({"action": "ui", "previewPaletteGhost": {"nodeType": "cat", "targetNodeId": 6, "mode": "body", "dumpTo": pg_dump}})
            time.sleep(0.35)
            pg_body = json.loads(open(pg_dump, "r", encoding="utf-8").read()) if os.path.isfile(pg_dump) else {}
            check(
                pg_body.get("intentKind") == "module_body" and pg_body.get("targetNodeId") == 6 and pg_body.get("livePushCount") == 0,
                f"Bitwig Mode 3 (module_body swap frame over node 6): state={pg_body}",
            )
            shot("25a5_matrix_bitwig_swap_frame.png")

            #   4) `empty_canvas` -> full module-sized ghost card snapped flush below node 6 (gy=28), 0 live push!
            matrix_ipc({"action": "ui", "previewPaletteGhost": {"nodeType": "grep", "gx": 22, "gy": 29, "dumpTo": pg_dump}})
            time.sleep(0.3)
            pg_v = json.loads(open(pg_dump, "r", encoding="utf-8").read()) if os.path.isfile(pg_dump) else {}
            check(
                pg_v.get("intentKind") == "empty_canvas" and pg_v.get("vSnapped") is True and pg_v.get("snapGy") == 28 and pg_v.get("livePushCount") == 0,
                f"Bitwig Mode 4 (empty_canvas ghost card with 4-side vertical flush snap, 0 push): state={pg_v}",
            )
            shot("25a6_matrix_bitwig_empty_ghost.png")
            try:
                os.remove(pg_dump)
            except OSError:
                pass
            matrix_ipc({"action": "ui", "previewPaletteGhost": {"clear": True}, "fit": True})
            time.sleep(0.15)

            # Shot 25b: Wire-Hover centered symmetric port rings + Focus Spotlight + Live Peek!
            matrix_ipc({"action": "ui", "hover": {"kind": "wire", "wireId": 2}, "zoom": 0.92, "centerNodeId": 4})
            time.sleep(0.35)
            shot("25b_matrix_wire_hover_centered_port_ring.png")
            matrix_ipc({"action": "ui", "hover": None})
            time.sleep(0.2)

            # Shot 25b2: Click-to-Pin World-Space Wire Monitor (Search bar, native Scrollbar, Wrap, Copy, Max, resize corner)!
            matrix_ipc({"action": "ui", "pinWire": 2})
            time.sleep(0.35)
            shot("25b2_matrix_pinned_wire_monitor.png")

            # Shot 25b3: Resize pinned monitor into a big window + live Search filter + scrollbar verification!
            pw_dump = f"/tmp/mx_pwire_verify_{pid}.json"
            try:
                os.remove(pw_dump)
            except OSError:
                pass
            # C8/H12: Ctrl+F with a pinned wire monitor focuses search without TypeError
            matrix_ipc({"action": "key", "keystroke": "ctrl-f"})
            time.sleep(0.25)
            matrix_ipc({"action": "ui", "pinWireOpts": {"wireId": 2, "dumpTo": pw_dump}})
            time.sleep(0.2)
            pw_cf = json.loads(open(pw_dump, "r", encoding="utf-8").read()) if os.path.isfile(pw_dump) else {}
            check(
                pw_cf.get("searchFocused") is True,
                f"C8/H12 Ctrl+F focused pinned wire search without TypeError (state={pw_cf})",
            )
            matrix_ipc({"action": "ui", "pinWireOpts": {"wireId": 2, "w": 680, "h": 340, "query": "oom", "filterMode": True, "wrap": False, "dumpTo": pw_dump}})
            time.sleep(0.35)
            pw_state = {}
            if os.path.isfile(pw_dump):
                with open(pw_dump, "r", encoding="utf-8") as fh:
                    pw_state = json.loads(fh.read())
            check(
                pw_state.get("w") == 680 and pw_state.get("h") == 340 and pw_state.get("matchCount", 0) >= 1 and pw_state.get("displayCount") == pw_state.get("matchCount"),
                f"Pinned wire monitor resized (680x340) and filtered 'oom' (state={pw_state})",
            )
            shot("25b3_matrix_pinned_wire_search_resized.png")

            # Shot 25b4: Maximized big window + All-lines highlight mode + Wrap ON + native scroll_to_item verification!
            matrix_ipc({"action": "ui", "pinWireOpts": {"wireId": 2, "maximized": True, "query": "ERROR", "filterMode": False, "wrap": True, "scrollToItem": 12}})
            time.sleep(0.35)
            matrix_ipc({"action": "ui", "pinWireOpts": {"wireId": 2, "dumpTo": pw_dump}})
            time.sleep(0.25)
            pw_big = {}
            if os.path.isfile(pw_dump):
                with open(pw_dump, "r", encoding="utf-8") as fh:
                    pw_big = json.loads(fh.read())
            check(
                pw_big.get("maximized") is True and pw_big.get("wrap") is True and pw_big.get("matchCount", 0) >= 5,
                f"Pinned wire monitor maximized with All-mode highlight & Wrap ON (state={pw_big})",
            )
            shot("25b4_matrix_pinned_wire_maximized.png")
            try:
                os.remove(pw_dump)
            except OSError:
                pass
            matrix_ipc({"action": "ui", "pinWire": None})
            time.sleep(0.2)

            # Shot 25b5: Multi-Select Inspector (clickable mini-chips + combined timing + boundary output)!
            matrix_ipc({"action": "select", "node_ids": [1, 4], "wire_ids": []})
            time.sleep(0.25)
            shot("25b5_matrix_multiselect_inspector.png")

            # Shot 25c: Gate active on `grep` (node 4) -> pauses downstream `OUT` & unrouted nodes while keeping `IN` active!
            matrix_ipc({"action": "select", "node_ids": [4], "wire_ids": []})
            time.sleep(0.15)
            matrix_ipc({"action": "ui", "gateNodeId": 4, "fit": True})
            time.sleep(0.35)
            shot("25c_matrix_gate_keeps_in_active.png")
            matrix_ipc({"action": "ui", "gateNodeId": None})
            time.sleep(0.2)

            # Shot 25c2: Custom Category sidebar + minimal `+ New Node` on right + real GPUI Input Quick-Add + 3-zone top bar!
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "createCategory": "Docker Ops", "cat": "yours", "quickAdd": True})
            time.sleep(0.35)
            shot("25c2_matrix_quick_add_and_categories.png")
            # J-C1: Verify key event while Quick-Add InputState is mounted does not double-insert or error
            matrix_ipc({"action": "key", "keystroke": "g"})
            time.sleep(0.15)
            st_qa = json.loads(run(["herdr-app", "status"]).stdout)
            check(
                st_qa.get("errors") == [],
                f"J-C1 Quick-Add keystroke while InputState mounted succeeded with zero errors (errors={st_qa.get('errors')})",
            )
            # Verify right-click category menu opens immediately via rootCx notify (no mouse-move lag!)
            matrix_ipc({"action": "ui", "quickAdd": False, "openCatMenu": "io"})
            time.sleep(0.25)
            shot("25c3_matrix_cat_lock_menu.png")
            matrix_ipc({"action": "ui", "openCatMenu": False, "deleteCategory": {"id": "docker-ops", "deleteNodes": False}})
            time.sleep(0.2)

            # Shot 25c4: Mods Browser right-click node context menu (Phase B)
            matrix_ipc({"action": "ui", "cat": "all", "openPalNodeMenu": "grep"})
            time.sleep(0.25)
            shot("25c4_matrix_palnode_menu.png")
            matrix_ipc({"action": "ui", "openPalNodeMenu": False})
            time.sleep(0.15)

            # Shot 25c5: Editable IN working directory (IN.cwd) + scoped `(cd ... && ...)` Bash (Phase B)
            st_dump = f"/tmp/mx_state_verify_{pid}.json"
            try:
                os.remove(st_dump)
            except OSError:
                pass
            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            matrix_ipc({"action": "ui", "setSessionCwd": "/tmp", "dumpStateTo": st_dump})
            time.sleep(0.35)
            in_st1 = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
            check(
                in_st1.get("cwd") == "/tmp" and in_st1.get("bash", "").startswith("(cd /tmp || exit 1; "),
                f"Editable IN.cwd scoped Bash to /tmp cleanly (state={in_st1})",
            )
            shot("25c5_matrix_editable_in_cwd.png")
            matrix_ipc({"action": "ui", "setSessionCwd": "", "dumpStateTo": st_dump})
            time.sleep(0.25)
            in_st2 = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
            check(
                in_st2.get("cwd") == in_st2.get("orig_cwd") and not in_st2.get("bash", "").startswith("(cd "),
                f"Resetting IN.cwd restored orig_cwd with zero cd wrapper (state={in_st2})",
            )
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            time.sleep(0.15)

            # Shot 25d..25d3: Embedded Chromeless Neovim Floating Window + 2 Simultaneous Editors + Tab Switch + Fullscreen!
            nv_dump = f"/tmp/mx_nvim_verify_{pid}.json"
            try:
                os.remove(nv_dump)
            except OSError:
                pass
            matrix_ipc({"action": "nvim_editor", "op": "open", "nodeId": 4, "tab": "bash", "dumpTo": nv_dump})
            time.sleep(1.2)
            nv1 = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d_matrix_embedded_nvim_float.png")
            bdir_grep = os.path.expanduser("~/.config/matrix/nodes/grep")
            check(
                nv1.get("open") is True and bool(nv1.get("tid")) and bool(nv1.get("overlayId")) and nv1.get("fullscreen") is False,
                f"Embedded Neovim floating window opened over Matrix (state={nv1})",
            )
            check(
                all(os.path.isfile(os.path.join(bdir_grep, fn)) for fn in ["node.kdl", "run.sh", ".matrix_env.sh", "README.md"])
                and os.path.isfile(os.path.expanduser("~/.config/matrix/nvim_embed.lua")),
                f"Embedded Neovim materialized node bundle + nvim_embed.lua in {bdir_grep}",
            )

            # Switch tab live from run.sh -> node.kdl in the SAME Neovim instance!
            matrix_ipc({"action": "nvim_editor", "op": "tab", "tab": "kdl", "dumpTo": nv_dump})
            time.sleep(0.55)
            nv2 = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d2_matrix_embedded_nvim_kdl.png")
            check(
                nv2.get("tab") == "kdl" and nv2.get("split") is False and nv2.get("tid") == nv1.get("tid"),
                f"Embedded Neovim switched to node.kdl inside same tid (before={nv1.get('tid')}, after={nv2})",
            )

            # Toggle Split Screen (run.sh | node.kdl side-by-side via native :vsplit in SAME tid)!
            matrix_ipc({"action": "nvim_editor", "op": "toggle_split", "dumpTo": nv_dump})
            time.sleep(0.55)
            nv2b = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d2b_matrix_embedded_nvim_split.png")
            check(
                nv2b.get("split") is True and nv2b.get("tid") == nv1.get("tid") and nv2b.get("open") is True,
                f"Embedded Neovim split screen opened run.sh | node.kdl inside same tid (state={nv2b})",
            )

            # Phase C: Open a SECOND simultaneous floating Neovim editor (`cat`, node 1) alongside `grep` (node 4)!
            matrix_ipc({"action": "nvim_editor", "op": "open", "nodeId": 1, "tab": "bash", "dumpTo": nv_dump})
            time.sleep(1.1)
            nv_two = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d2c_matrix_two_nvim_editors.png")
            ed1_id = nv1.get("editorId")
            ed2_id = nv_two.get("editorId")
            open_tids = {e.get("tid") for e in (nv_two.get("openEditors") or []) if e.get("tid")}
            check(
                nv_two.get("openCount") == 2 and len(open_tids) == 2 and ed2_id and ed2_id != ed1_id,
                f"Two simultaneous independent Neovim windows opened (state={nv_two})",
            )
            # Close ONLY editor #2 -> editor #1 (`grep`) MUST stay open untouched!
            matrix_ipc({"action": "nvim_editor", "op": "close_discard", "editorId": ed2_id, "dumpTo": nv_dump})
            time.sleep(0.55)
            nv_one_left = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            check(
                nv_one_left.get("openCount") == 1 and nv_one_left.get("tid") == nv1.get("tid"),
                f"Closing 2nd Neovim left 1st Neovim alive untouched (state={nv_one_left})",
            )
            matrix_ipc({"action": "cmd", "payload": {"op": "reset_factory_node", "node_type": "cat"}})
            time.sleep(0.2)

            # Toggle Fullscreen while in Split mode -> MUST keep exact same live tid (zero restart)!
            matrix_ipc({"action": "nvim_editor", "op": "toggle_fullscreen", "dumpTo": nv_dump})
            time.sleep(0.55)
            nv3 = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d3_matrix_embedded_nvim_fullscreen.png")
            check(
                nv3.get("fullscreen") is True and nv3.get("split") is True and nv3.get("tid") == nv1.get("tid") and nv3.get("open") is True,
                f"Embedded Neovim fullscreen split kept exact same live tid with zero restart (state={nv3})",
            )

            # Restore back to floating and test Phase 4:
            #   1) Corner-grip floating window resize on same live tid
            #   2) Explicit-save-only (`● unsaved · :w` badge, NO auto-save on tab switch!)
            #   3) Tab-scoped visibility (hides on tab switch with zero overlay bleed, restores same tid on return!)
            #   4) Unsaved-changes confirmation bar (`Save & Close` / `Discard & Close` / `Cancel`)
            matrix_ipc({"action": "nvim_editor", "op": "toggle_fullscreen", "dumpTo": nv_dump})
            time.sleep(0.35)
            matrix_ipc({"action": "nvim_editor", "op": "tab", "tab": "bash", "dumpTo": nv_dump})
            time.sleep(0.4)

            # 4.1 Floating resize keeps exact same live tid
            matrix_ipc({"action": "nvim_editor", "op": "resize", "width": 820, "height": 530, "done": True, "dumpTo": nv_dump})
            time.sleep(0.45)
            nv_rsz = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            check(
                nv_rsz.get("open") is True
                and nv_rsz.get("tid") == nv1.get("tid")
                and nv_rsz.get("width") == 820
                and nv_rsz.get("height") == 530,
                f"Embedded Neovim resized to 820x530 keeping exact same live tid (state={nv_rsz})",
            )

            # 4.2 Explicit-save-only: edit in memory WITHOUT :w -> dirty=True, tab switch does NOT auto-save!
            run_sh_path = os.path.join(bdir_grep, "run.sh")
            marker = "# p4_unsaved_marker_771"
            matrix_ipc({"action": "nvim_editor", "op": "send_keys", "keys": f"<Esc>Go{marker}<Esc>", "dumpTo": nv_dump})
            time.sleep(0.55)
            nv_dirty = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            check(
                nv_dirty.get("dirty") is True and nv_dirty.get("tid") == nv1.get("tid"),
                f"Unsaved Neovim edit flagged dirty=True via state hook (state={nv_dirty})",
            )
            # Switch tab bash -> kdl -> bash: MUST remain dirty and MUST NOT write marker to disk!
            matrix_ipc({"action": "nvim_editor", "op": "tab", "tab": "kdl", "dumpTo": nv_dump})
            time.sleep(0.45)
            matrix_ipc({"action": "nvim_editor", "op": "tab", "tab": "bash", "dumpTo": nv_dump})
            time.sleep(0.45)
            nv_after_tab = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            disk_during = open(run_sh_path, "r", encoding="utf-8").read() if os.path.isfile(run_sh_path) else ""
            check(
                nv_after_tab.get("dirty") is True and marker not in disk_during,
                f"Tab switch did NOT auto-save (dirty={nv_after_tab.get('dirty')}, marker_on_disk={marker in disk_during})",
            )

            # 4.3 Tab-scoped overlay visibility: switch to t2 -> overlay hidden (0 bleed, ram-matrix hidden),
            #     switch back to t1 -> exact same live Neovim tid & dirty state restored!
            run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
            time.sleep(0.65)
            st_other_tab = json.loads(run(["herdr-app", "status"]).stdout)
            shot("25d5_matrix_nvim_tab_hidden.png")
            check(
                len(st_other_tab.get("overlays", [])) == 0 and len(st_other_tab.get("errors", [])) == 0,
                f"Switching to another Herdr tab hid Neovim overlay cleanly with zero toasts/errors (overlays={st_other_tab.get('overlays')}, errors={st_other_tab.get('errors')})",
            )
            run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
            time.sleep(0.75)
            st_back_tab = json.loads(run(["herdr-app", "status"]).stdout)
            matrix_ipc({"action": "nvim_editor", "op": "status", "dumpTo": nv_dump})
            time.sleep(0.25)
            nv_restored = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            check(
                nv_restored.get("hiddenByTab") is False
                and nv_restored.get("tid") == nv1.get("tid")
                and nv_restored.get("dirty") is True
                and bool(nv_restored.get("overlayId"))
                and len(st_back_tab.get("overlays", [])) >= 1,
                f"Returning to Matrix tab restored exact same live Neovim tid & dirty state (overlays={st_back_tab.get('overlays')}, state={nv_restored})",
            )

            # 4.3b H19: fast tab-switch (<150ms) away and back must keep Neovim alive and visible with zero errors!
            run(["herdr-app", "do", "tab.select", "--id", t2], check=True)
            time.sleep(0.12)
            run(["herdr-app", "do", "tab.select", "--id", t1], check=True)
            time.sleep(0.55)
            matrix_ipc({"action": "nvim_editor", "op": "status", "dumpTo": nv_dump})
            time.sleep(0.2)
            nv_fast = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            check(
                nv_fast.get("open") is True and nv_fast.get("hiddenByTab") is False and nv_fast.get("tid") == nv1.get("tid") and bool(nv_fast.get("overlayId")),
                f"H19 fast tab-switch (<150ms) kept Neovim alive and visible (state={nv_fast})",
            )

            # 4.4 Clicking Close (`x`) while dirty opens inline Unsaved Changes confirmation bar (does NOT silently save or drop!)
            matrix_ipc({"action": "nvim_editor", "op": "close", "dumpTo": nv_dump})
            time.sleep(0.45)
            nv_cfm = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            shot("25d4_matrix_nvim_unsaved_confirm.png")
            check(
                nv_cfm.get("open") is True and nv_cfm.get("confirmClose") is True and nv_cfm.get("dirty") is True,
                f"Closing dirty Neovim prompted Save/Discard/Cancel confirmation (state={nv_cfm})",
            )

            # 4.5 Clicking Discard & Close drops unsaved buffer without writing to disk!
            matrix_ipc({"action": "nvim_editor", "op": "close_discard", "dumpTo": nv_dump})
            time.sleep(0.55)
            nv4 = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            disk_after_discard = open(run_sh_path, "r", encoding="utf-8").read() if os.path.isfile(run_sh_path) else ""
            check(
                nv4.get("open") is False and marker not in disk_after_discard,
                f"Discard & Close exited cleanly without writing unsaved changes to disk (state={nv4}, marker_on_disk={marker in disk_after_discard})",
            )

            # 4.6 C10: Saving a brand-new node (`:w`) and immediately clicking Close MUST NOT rm -rf the saved node!
            matrix_ipc({"action": "nvim_editor", "op": "open", "newNode": True, "tab": "bash", "dumpTo": nv_dump})
            time.sleep(1.1)
            nv_new = json.loads(open(nv_dump, "r", encoding="utf-8").read()) if os.path.isfile(nv_dump) else {}
            new_dir = nv_new.get("dir")
            new_slug = nv_new.get("nodeType")
            if nv_new.get("open") and new_dir:
                matrix_ipc({"action": "nvim_editor", "op": "send_keys", "keys": "<Esc>Go# c10_saved_ok<Esc>:w<CR>", "dumpTo": nv_dump})
                # Immediately close within ~150ms (inside old 360ms poll window!)
                time.sleep(0.15)
                matrix_ipc({"action": "nvim_editor", "op": "close", "dumpTo": nv_dump})
                time.sleep(0.55)
                survived = bool(new_dir and os.path.isfile(os.path.join(new_dir, "run.sh")))
                check(
                    survived,
                    f"C10 saving a new node with :w and closing fast preserved {new_dir} (survived={survived})",
                )
                if new_slug:
                    matrix_ipc({"action": "cmd", "payload": {"op": "delete_custom_node", "node_type": new_slug}})
                    time.sleep(0.2)
                if new_dir and os.path.isdir(new_dir):
                    shutil.rmtree(new_dir, ignore_errors=True)
            else:
                check(False, f"C10 failed to open new node editor (state={nv_new})")
            try:
                os.remove(nv_dump)
            except OSError:
                pass
            matrix_ipc({"action": "cmd", "payload": {"op": "reset_factory_node", "node_type": "grep"}})
            time.sleep(0.25)
            matrix_ipc({"action": "ui", "cat": "all", "inspectorWidth": 376})
            time.sleep(0.2)

            # Shot 25i: Phase D — Step-by-Step Debugger + Breakpoints + `[ ↺ ] [ ▶ Continue ] [ ⏭ 1/2 ]` (Reset on LEFT!)
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "toggleBreakpoint": 4, "fit": True})
            time.sleep(0.25)
            matrix_ipc({"action": "ui", "debugContinue": True, "dumpStateTo": st_dump})
            time.sleep(0.5)
            dbg1 = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
            dbg_v1 = dbg1.get("debug") or {}
            nodes_by_id = {n["id"]: n for n in (dbg1.get("nodes") or [])}
            check(
                dbg_v1.get("active") is True
                and dbg_v1.get("done_count") == 1
                and dbg_v1.get("paused_at_breakpoint") is True
                and dbg_v1.get("next_node_id") == 4
                and nodes_by_id.get(1, {}).get("debug_state") == "done"
                and nodes_by_id.get(4, {}).get("debug_state") == "paused_bp",
                f"DebugContinue ran cat and paused right before breakpoint on grep (state={dbg1})",
            )
            shot("25i_matrix_step_debugger_breakpoint.png")
            # Step once -> finishes `grep`, synthesizes `last_run` with 13 matching ERROR lines!
            matrix_ipc({"action": "ui", "debugStep": True, "dumpStateTo": st_dump})
            time.sleep(0.5)
            dbg2 = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
            check(
                (dbg2.get("debug") or {}).get("done_count") == 2
                and (dbg2.get("last_run") or {}).get("exit_code") == 0
                and (dbg2.get("last_run") or {}).get("total_stdout_lines") == 13,
                f"DebugStep finished grep and synthesized last_run (state={dbg2})",
            )
            # Reset clears debug state cleanly & remove breakpoint
            matrix_ipc({"action": "ui", "debugReset": True, "toggleBreakpoint": 4, "dumpStateTo": st_dump})
            time.sleep(0.3)
            dbg3 = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
            check(
                dbg3.get("debug") is None and dbg3.get("has_breakpoints") is False,
                f"DebugReset cleared debugger and removed breakpoint cleanly (state={dbg3})",
            )

            # Shot 25j: Phase D — Interactive Floating-PTY Run (`effect="interactive"` pauses for input & resumes!)
            pty_proj = f"/tmp/mx_vis_pty_proj_{pid}"
            pty_node_dir = os.path.join(pty_proj, ".matrix", "nodes", "ask-name")
            os.makedirs(pty_node_dir, exist_ok=True)
            with open(os.path.join(pty_node_dir, "node.kdl"), "w", encoding="utf-8") as _kf:
                _kf.write(
                    'node "ask-name" family="custom" effect="interactive" summary="Ask user name" {\n'
                    '  ports {\n'
                    '    out "out" kind="stream" help="greeting"\n'
                    '  }\n'
                    '}\n'
                )
            with open(os.path.join(pty_node_dir, "run.sh"), "w", encoding="utf-8") as _rf:
                _rf.write('read -r -p "Name: " _n\nprintf "HELLO_%s\\n" "$_n"\n')
            pty_dump = f"/tmp/mx_runpty_verify_{pid}.json"
            try:
                os.remove(pty_dump)
            except OSError:
                pass
            try:
                matrix_ipc({"action": "ui", "setSessionCwd": pty_proj})
                time.sleep(0.35)
                matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "ask-name", "gx": 6, "gy": 30}})
                time.sleep(0.35)
                matrix_ipc({"action": "ui", "dumpStateTo": st_dump})
                time.sleep(0.2)
                st_i = json.loads(open(st_dump, "r", encoding="utf-8").read()) if os.path.isfile(st_dump) else {}
                ask_id = next((n["id"] for n in (st_i.get("nodes") or []) if n.get("node_type") == "ask-name"), None)
                check(ask_id is not None, f"Project-local interactive node 'ask-name' spawned (nodes={st_i.get('nodes')})")
                if ask_id is not None:
                    # Trigger interactive Run via floating PTY (connect ask-name -> OUT first? No, `active_routed_nodes` already treats `Interactive` as an active sink!)
                    matrix_ipc({"action": "ui", "runInteractive": True})
                    time.sleep(1.0)
                    matrix_ipc({"action": "run_pty", "op": "status", "dumpTo": pty_dump})
                    time.sleep(0.25)
                    rp_live = json.loads(open(pty_dump, "r", encoding="utf-8").read()) if os.path.isfile(pty_dump) else {}
                    shot("25j_matrix_interactive_pty_overlay.png")
                    check(
                        rp_live.get("running") is True and bool(rp_live.get("tid")) and bool(rp_live.get("overlayId")),
                        f"Interactive floating PTY overlay launched and paused waiting for user input (state={rp_live})",
                    )
                    # Type user input into live floating PTY and press Enter!
                    matrix_ipc({"action": "run_pty", "op": "send_keys", "keys": "CatalystUser\r"})
                    rp_done = {}
                    for _ in range(20):
                        time.sleep(0.25)
                        matrix_ipc({"action": "run_pty", "op": "status", "dumpTo": pty_dump})
                        time.sleep(0.15)
                        if os.path.isfile(pty_dump):
                            rp_done = json.loads(open(pty_dump, "r", encoding="utf-8").read())
                            if rp_done.get("running") is False:
                                break
                    lr_pty = rp_done.get("lastRun") or {}
                    check(
                        rp_done.get("running") is False
                        and lr_pty.get("exit_code") == 0
                        and "HELLO_CatalystUser" in (lr_pty.get("stdout_lines") or []),
                        f"Interactive PTY captured typed input and returned HELLO_CatalystUser into Matrix RUN OUTPUT (state={rp_done})",
                    )
                    # Clean up ask-name node & restore orig_cwd
                    matrix_ipc({"action": "cmd", "payload": {"op": "delete_selection", "node_ids": [ask_id], "wire_ids": []}})
                    time.sleep(0.25)
            finally:
                matrix_ipc({"action": "ui", "setSessionCwd": ""})
                time.sleep(0.25)
                shutil.rmtree(pty_proj, ignore_errors=True)
                for _tf in (st_dump, pty_dump):
                    try:
                        os.remove(_tf)
                    except OSError:
                        pass
            rt_pty_dir = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "matrix-pty")
            leaked_pty = glob.glob("/tmp/mx_pty_*") + glob.glob(os.path.join(rt_pty_dir, "mx_pty_*"))
            check(len(leaked_pty) == 0, f"Zero leaked mx_pty_* files (found={leaked_pty})")

            # Shot 25e: Inline typing inside `cat` card showing live Path Suggestions dropdown + Herdr Files drop test!
            matrix_ipc({"action": "ui", "zoom": 0.95, "inlineEdit": {"nodeId": 1, "field": "paths"}})
            time.sleep(0.45)
            shot("25e_matrix_cat_path_suggestions.png")
            matrix_ipc({"action": "ui", "inlineEdit": False})
            time.sleep(0.2)
            matrix_ipc({"action": "ui", "dropExternalFile": {"paths": [mx_log], "targetNodeId": 1}})
            time.sleep(0.35)
            matrix_ipc({"action": "ui", "closeModal": True})
            time.sleep(0.3)
            shot("25f_matrix_close_modal.png")
            matrix_ipc({"action": "ui", "closeModal": False})
            time.sleep(0.2)

            # Shot 25g: Disconnect wire into OUT (node 3) -> Inspector immediately clears stale RUN OUTPUT,
            #           dims unrouted nodes, shows clean `!` visual hint on card (no verbose banner!), and full warning in Inspector!
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "disconnect_to_node", "node_id": 3, "fit": True})
            time.sleep(0.4)
            shot("25g_matrix_out_disconnected.png")
            matrix_ipc({"action": "select", "node_ids": [3], "wire_ids": []})
            time.sleep(0.3)
            shot("25g2_matrix_out_selected_warning_inspector.png")
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            time.sleep(0.15)

            # Shot 25h: Close Matrix (preserving saved session) & re-open the SAME prompt session ->
            #           MUST resume with OUT still disconnected (never auto-rewired)!
            matrix_ipc({"action": "close_keep"})
            time.sleep(0.6)
            ipc_cmd({"op": "open-matrix-prompt"})
            time.sleep(0.95)
            shot("25h_matrix_resumed_out_disconnected.png")

            # Undo disconnect so `OUT` is wired again before verifying `Done` returns the grep pipeline!
            matrix_ipc({"action": "cmd", "payload": {"op": "undo"}, "fit": True})
            time.sleep(0.35)

            # Tab-scoping check: switching to another tab MUST hide Matrix cleanly
            run(["herdr-app", "do", "tab.new", "--name", "mx-other-tab"], check=True)
            time.sleep(0.7)
            other_tab, other_tid = get_active_herdr_term()
            if other_tab:
                tabs_to_close.append(other_tab)
            if other_tid:
                tids_to_clear.append(other_tid)
            shot("27_matrix_tab_switch_hidden.png")

            # Switch back to Matrix tab & click Done -> bash returns into comet-term prompt!
            if mx_tab:
                run(["herdr-app", "do", "tab.select", "--id", mx_tab], check=True)
                time.sleep(0.7)
            matrix_ipc({"action": "done", "run": False})
            time.sleep(0.7)
            shot("28_matrix_done_prompt.png")
            send_key("escape")
            time.sleep(0.15)
            send_text("yy")
            mx_clip = ""
            for _ in range(6):
                time.sleep(0.2)
                mx_clip = run(["wl-paste", "--no-newline"]).stdout
                if "grep" in mx_clip and "ERROR" in mx_clip:
                    break
            check(
                "grep" in mx_clip and "ERROR" in mx_clip and "tap" not in mx_clip,
                f"Matrix Done returned zero-overhead KDL pipeline to prompt (got={mx_clip!r})",
            )
            send_text("i")
            time.sleep(0.1)
            send_key("ctrl-c")
            time.sleep(0.2)

            # Shot 28c & 28d: Container Matrix -> locked Container #N node + multi-stage H/L push & atomic re-edit (C13)!
            ipc_cmd({"op": "open-matrix-block"})
            time.sleep(1.0)
            # Container node=1, OUT=2, wire=1. Splice grep ("ERROR") onto wire 1 -> node 3!
            matrix_ipc({"action": "cmd", "payload": {"op": "insert_node_on_wire", "node_type": "grep", "wire_id": 1, "gx": 22, "gy": 4}})
            time.sleep(0.3)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "text", "value": "ERROR"}, "fit": True})
            time.sleep(0.4)
            shot("28c_matrix_container_node.png")
            # Apply -> pushes H/L stage 1/1 directly onto the origin container in Modern Term!
            matrix_ipc({"action": "done", "run": False})
            time.sleep(0.9)
            shot("28d_container_hl_stage_applied.png")
            if mx_tid:
                b_out = run(["comet-core", "blocks", "--terminal", mx_tid]).stdout
                b_frame = json.loads(b_out) if b_out.strip() else {}
                last_blk = (b_frame.get("blocks") or [{}])[-1]
                check(
                    last_blk.get("pipe_stage") == 1 and last_blk.get("pipe_total") == 1 and last_blk.get("total_lines") == 13,
                    f"Container Matrix pushed H/L pipe stage 1/1 onto container (stage={last_blk.get('pipe_stage')}/{last_blk.get('pipe_total')}, lines={last_blk.get('total_lines')})",
                )
                # C13: Re-edit stage 1 atomically (`ERROR` -> `retry`, 2 lines), push stage 2 (`cat`),
                # then push stage 3 via Container Matrix (`grep rpc_retry`, 1 line) to verify stage>=2 JSON keys (`ans.stage`/`ans.total`)!
                ipc_cmd({"op": "open-matrix-block"})
                time.sleep(1.0)
                matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "text", "value": "retry"}, "fit": True})
                time.sleep(0.35)
                matrix_ipc({"action": "done", "run": False})
                time.sleep(0.95)
                b_out2 = run(["comet-core", "blocks", "--terminal", mx_tid]).stdout
                b_frame2 = json.loads(b_out2) if b_out2.strip() else {}
                last_blk2 = (b_frame2.get("blocks") or [{}])[-1]
                check(
                    last_blk2.get("pipe_stage") == 1 and last_blk2.get("pipe_total") == 1 and last_blk2.get("total_lines") == 2,
                    f"C13 Container Matrix re-edited stage 1 atomically (stage={last_blk2.get('pipe_stage')}/{last_blk2.get('pipe_total')}, lines={last_blk2.get('total_lines')})",
                )
                run([BIN, "block-pipe", "--terminal", mx_tid, "--id", str(last_blk2["id"]), "--cmd", "cat"], check=True)
                time.sleep(0.45)
                ipc_cmd({"op": "open-matrix-block"})
                time.sleep(1.0)
                matrix_ipc({"action": "cmd", "payload": {"op": "insert_node_on_wire", "node_type": "grep", "wire_id": 1, "gx": 22, "gy": 4}})
                time.sleep(0.3)
                matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "text", "value": "rpc_retry"}, "fit": True})
                time.sleep(0.35)
                matrix_ipc({"action": "done", "run": False})
                time.sleep(0.95)
                b_out3 = run(["comet-core", "blocks", "--terminal", mx_tid]).stdout
                b_frame3 = json.loads(b_out3) if b_out3.strip() else {}
                last_blk3 = (b_frame3.get("blocks") or [{}])[-1]
                check(
                    last_blk3.get("pipe_stage") == 3 and last_blk3.get("pipe_total") == 3 and last_blk3.get("total_lines") == 1,
                    f"C13 Container Matrix pushed stage 3/3 cleanly (stage={last_blk3.get('pipe_stage')}/{last_blk3.get('pipe_total')}, lines={last_blk3.get('total_lines')})",
                )
            # Exit block mode back to prompt before H18 & prompt-selection tests!
            send_key("escape")
            time.sleep(0.2)

            # H18 + C-H8: Pressing ^b t (`ram.term`) while Matrix is open hides Matrix cleanly without stacking
            ipc_cmd({"op": "open-matrix-prompt"})
            time.sleep(0.9)
            run(["herdr-app", "do", "ram.term"], check=True)
            time.sleep(0.55)
            st_h18 = json.loads(run(["herdr-app", "status"]).stdout)
            run(["herdr-app", "do", "ram.term"], check=True)
            time.sleep(0.55)
            check(
                st_h18.get("errors") == [],
                f"H18 ram.term (^b t) while Matrix open toggled cleanly with zero errors (errors={st_h18.get('errors')})",
            )

            # Verify comet-term prompt selection highlight + copy + backspace deletion!
            send_text("echo hello_world_select")
            time.sleep(0.15)
            ipc_cmd({"op": "select-prompt", "start": 5, "end": 16})
            time.sleep(0.25)
            shot("28b_prompt_text_selection.png")
            send_key("ctrl-c")
            sel_clip = ""
            for _ in range(6):
                time.sleep(0.15)
                sel_clip = run(["wl-paste", "--no-newline"]).stdout
                if sel_clip == "hello_world":
                    break
            check(sel_clip == "hello_world", f"Ctrl+C copied highlighted prompt selection (got={sel_clip!r})")
            send_key("backspace")
            time.sleep(0.15)
            send_key("escape")
            time.sleep(0.15)
            send_text("yy")
            after_del = ""
            for _ in range(6):
                time.sleep(0.15)
                after_del = run(["wl-paste", "--no-newline"]).stdout
                if after_del == "echo _select":
                    break
            check(after_del == "echo _select", f"Backspace deleted highlighted prompt selection cleanly (got={after_del!r})")
            send_text("i")
            time.sleep(0.1)
            send_key("ctrl-c")
            time.sleep(0.15)
        finally:
            try:
                matrix_ipc({"action": "nvim_editor", "op": "close_all"})
                matrix_ipc({"action": "done", "run": False})
            except Exception:
                pass
            try:
                os.remove(mx_log)
            except OSError:
                pass

        st = json.loads(run(["herdr-app", "status"]).stdout)
        check(st.get("errors") == [], f"herdr-app status errors={st.get('errors')}")
        print(f"\nVISUAL SUMMARY: {len(fails)} failure(s)")
        return len(fails) == 0
    finally:
        try:
            st_fin = json.loads(run(["herdr-app", "status"]).stdout)
            if "prefix" in st_fin.get("overlays", []):
                run(["herdr-app", "do", "prefix.cancel"])
                time.sleep(0.2)
            run(["herdr-app", "do", "ram.stack"])
            time.sleep(0.2)
        except Exception:
            pass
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
        restore_clipboard(saved_clip, env=env)
        print(f"Restored focus to agent={orig_agent or orig_tab}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", action="store_true", help="Run Gate 3 backend PTY regression suite")
    ap.add_argument("--visual", action="store_true", help="Run Gate 4 live Herdr visual regression suite (isolated IPC by default)")
    ap.add_argument("--all", action="store_true", help="Run both backend and visual suites")
    ap.add_argument("--os-keys", action="store_true", help="Use guarded Wayland wtype instead of isolated Herdr IPC (aborts immediately if focus leaves Herdr)")
    ap.add_argument("--shots-dir", default="/tmp/comet-term-shots", help="Directory for visual screenshots")
    args = ap.parse_args()
    if not (args.backend or args.visual or args.all):
        args.all = True

    ok = True
    if args.all or args.backend:
        ok = run_backend() and ok
    if args.all or args.visual:
        ok = run_visual(args.shots_dir, use_os_keys=args.os_keys) and ok
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
