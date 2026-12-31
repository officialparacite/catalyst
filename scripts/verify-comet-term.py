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
        import base64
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


def run_visual(shots_dir, use_os_keys=False):
    import base64
    os.makedirs(shots_dir, exist_ok=True)
    env = os.environ.copy()
    hypr_dirs = glob.glob(f"/run/user/{os.getuid()}/hypr/*")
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
        import base64 as _b64
        bad_drop = _b64.urlsafe_b64encode(
            json.dumps({"op": "drop", "paths": ["/tmp/evil\nrm -rf /", "/tmp/esc\x1b[31m.txt", "/tmp/nul\x00x"]}).encode()
        ).decode().rstrip("=")
        run(["herdr-app", "do", f"comet-term.ipc:{bad_drop}"], check=True)
        time.sleep(0.3)
        drop_payload = _b64.urlsafe_b64encode(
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

        # 13. Matrix modular visual canvas: Block Enter -> pinned spool -> Bitwig port-drop + fan-out -> .toml config -> tab scoping -> Done returns bash to prompt
        mx_log = "/tmp/mx_vis_verify.log"
        with open(mx_log, "w") as _mf:
            _mf.write(
                "10:00 ERROR db_timeout_exact_utf8_edge_🔥🚀📁_emoji_ok\n"
                "10:01 INFO ok\n"
                "10:02 error db_timeout\n"
                "10:03 Error net_drop\n"
                "10:04 ERROR auth_fail\n"
                "10:05 ERROR cache_miss\n"
                "10:06 INFO health_ok\n"
                "10:07 ERROR disk_slow\n"
                "10:08 ERROR queue_full\n"
                "10:09 ERROR tls_reset\n"
                "10:10 ERROR worker_oom\n"
                "10:11 INFO ping_ok\n"
                "10:12 ERROR shard_lag\n"
                "10:13 ERROR rpc_retry\n"
                "10:14 ERROR dns_nx\n"
                "10:15 ERROR pool_empty\n"
                "10:16 INFO ready\n"
            )
        try:
            mx_tab, _ = get_active_herdr_term()
            send_text(f"cat {mx_log}")
            time.sleep(0.15)
            send_key("enter")
            time.sleep(0.85)
            ipc_cmd({"op": "open-matrix-block"})
            time.sleep(1.1)
            shot("24_matrix_block_opened.png")

            # Patch Keep lines -> Count lines + fan-out Top errors (Yours)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "keep-lines", "target_node": 1, "target_port": "out", "target_side": "out"}})
            time.sleep(0.35)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 2, "field": "text", "value": "error"}})
            time.sleep(0.35)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "count-lines", "target_node": 2, "target_port": "out", "target_side": "out"}})
            time.sleep(0.35)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "top-errors", "gx": 42, "gy": 14}})
            time.sleep(0.35)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 2, "from_port": "out", "to_node": 4, "to_port": "in"}, "fit": True})
            time.sleep(0.45)
            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            time.sleep(0.35)
            shot("25_matrix_patched_fanout.png")

            # Verify zoomed-in adaptive 16px grid + command search ("grep") + resizable inspector (420px)
            matrix_ipc({"action": "ui", "zoom": 1.35, "query": "grep", "inspectorWidth": 420})
            time.sleep(0.35)
            shot("25b_matrix_zoom_grid_and_search.png")

            # Verify wide zoom-out true Bitwig uniform vector scaling (34%, Grid 128px) + wire-only selection
            matrix_ipc({"action": "ui", "query": "", "zoom": 0.34, "inspectorWidth": 340})
            time.sleep(0.25)
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": [1]})
            time.sleep(0.3)
            shot("25c_matrix_zoom_out_vector.png")

            # Verify live Scope (probe) oscilloscope spliced onto wire + Run Here inside Matrix + Bypass + Diff + Quick-Add!
            matrix_ipc({"action": "cmd", "payload": {"op": "insert_node_on_wire", "node_type": "probe", "wire_id": 1}, "fit": True})
            time.sleep(0.45)
            matrix_ipc({"action": "ui", "runHere": True})
            time.sleep(0.45)
            shot("25e_matrix_scope_oscilloscope.png")
            # Group Mute grep + wc via Inspector `set_bypass` -> Run Here again -> verify grayed-out muted cards + Run-to-Run Diff + multi-select Mute button!
            matrix_ipc({"action": "cmd", "payload": {"op": "set_bypass", "node_ids": [2, 3], "bypassed": True}})
            time.sleep(0.35)
            matrix_ipc({"action": "ui", "runHere": True})
            time.sleep(0.45)
            matrix_ipc({"action": "ui", "liveOutTab": "diff", "liveOutScroll": 0, "inspScrollTarget": "bottom"})
            time.sleep(0.35)
            shot("25g_matrix_bypass_run_diff_scroll.png")
            # Select both muted nodes to verify Multi-Selection `⏻ Unmute 2 [m]` button in Inspector!
            matrix_ipc({"action": "select", "node_ids": [2, 3], "wire_ids": []})
            time.sleep(0.3)
            shot("25h_matrix_group_mute_inspector.png")
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "liveOutTab": "output", "liveOutScroll": 0, "inspScrollTarget": 0})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "undo"}})
            time.sleep(0.25)
            matrix_ipc({"action": "ui", "quickAdd": True})
            time.sleep(0.25)
            shot("25f_matrix_quick_add.png")
            matrix_ipc({"action": "ui", "quickAdd": False})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "undo"}, "fit": True})
            time.sleep(0.3)

            # Verify centered Delete Confirmation Modal dialog
            matrix_ipc({"action": "ui", "fit": True, "deleteModal": {"nodeType": "top-errors", "name": "Top errors"}})
            time.sleep(0.3)
            shot("25d_matrix_delete_modal.png")
            matrix_ipc({"action": "ui", "deleteModal": None})
            time.sleep(0.2)

            # Inspect & LIVE-EDIT a factory node (`grep`) `.toml` config!
            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            time.sleep(0.2)
            matrix_ipc({"action": "ui", "tab": "config", "editToml": "keep-lines"})
            time.sleep(0.35)
            shot("26_matrix_node_config.png")
            matrix_ipc({"action": "ui", "editToml": False})
            time.sleep(0.2)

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
                if "mktemp" in mx_clip and "grep" in mx_clip and "wc -l" in mx_clip:
                    break
            check(
                "mktemp" in mx_clip and "grep" in mx_clip and "wc -l" in mx_clip,
                f"Matrix Done returned patched fan-out bash to prompt (got={mx_clip!r})",
            )
            send_text("i")
            time.sleep(0.1)
            send_key("ctrl-c")
            time.sleep(0.15)

            # Visual huge-script import test (variables, 6-stage pipeline, if/else, for, while, &&/||)
            ipc_cmd({"op": "open-matrix-block"})
            time.sleep(0.85)
            huge_vis = (
                'APP_DIR="/var/log/app"\n'
                'export MODE="prod"\n'
                "find . -type f -name '*.log' | grep -i error | sed 's/ERROR/ERR/g' | sort -u | head -n 10 | wc -l\n"
                "if [ -f app.log ]; then echo found; else echo missing; fi\n"
                'for f in *.log; do [ -e "$f" ] || continue; echo "$f"; done\n'
                "echo step1 && echo step2 || true"
            )
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "huge-vis-verify",
                    "mode": "file",
                    "cwd": "/tmp",
                    "cmd": huge_vis,
                    "start_collapsed": False,
                },
                "fit": True,
            })
            time.sleep(0.55)
            matrix_ipc({"action": "ui", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("29_matrix_huge_script.png")

            # Visual Milestones A & B showcase: Blocks shelf + Sub-Grid block + Solo (`s`) + Universal Scope (`status`) + Pre-Cord stub!
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "subgrid-solo-vis",
                    "mode": "scratch",
                    "cwd": "/tmp",
                    "cmd": None,
                },
            })
            time.sleep(0.25)
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "drop_terminal_block",
                    "block_id": 99,
                    "cmd": f"cat {mx_log}",
                    "cwd": "/var/log",
                    "spool_path": mx_log,
                    "gx": 2,
                    "gy": 6,
                },
            })
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "keep-lines", "target_node": 1, "target_port": "out", "target_side": "out"}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 2, "field": "text", "value": "error"}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "count-lines", "target_node": 2, "target_port": "out", "target_side": "out"}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "probe", "gx": 22, "gy": 18}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 1, "from_port": "status", "to_node": 4, "to_port": "in"}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "print", "gx": 2, "gy": 18}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 5, "field": "text", "value": "$DEPLOY_ENV"}})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_solo", "node_id": 2}, "fit": True})
            time.sleep(0.35)
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "blocks", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25i_matrix_subgrid_solo_precords.png")

            matrix_ipc({"action": "cmd", "payload": {"op": "set_solo", "node_id": None}, "fit": True})
            time.sleep(0.25)
            matrix_ipc({"action": "select", "node_ids": [1], "wire_ids": []})
            time.sleep(0.3)
            shot("25j_matrix_subgrid_inspector.png")

            # Verify direct inline typing inside a node card (`Input.new` inside grep card) & Close Confirmation Modal!
            matrix_ipc({"action": "ui", "zoom": 0.9, "inlineEdit": {"nodeId": 2, "field": "text"}})
            time.sleep(0.35)
            shot("25k_matrix_inline_node_edit.png")
            matrix_ipc({"action": "ui", "inlineEdit": False, "closeModal": True})
            time.sleep(0.3)
            shot("25l_matrix_close_modal.png")
            matrix_ipc({"action": "ui", "closeModal": False})
            time.sleep(0.2)

            # Visual showcase: Bitwig flush module-on-module docking + thick colored outer borders (no top line!) + Effect card!
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "dock-borders-vis",
                    "mode": "scratch",
                    "cwd": "/tmp",
                    "cmd": "echo alpha | wc -l",
                    "start_collapsed": False,
                },
            })
            time.sleep(0.25)
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "dock_module",
                    "node_id": None,
                    "node_type": "keep-lines",
                    "target_node": 2,
                    "side": "left",
                    "auto_wire": True,
                },
            })
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "text", "value": "alpha"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "make-dir", "gx": 2, "gy": 18}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "path", "value": "dist/out"}})
            time.sleep(0.25)
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "all", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25m_matrix_flush_dock_borders.png")

            # Visual showcase: Unix PortMode (`int`/`arg`) + `set-var` hoisting + `math` & `compare` nodes!
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "modes-math-cmp-vis",
                    "mode": "scratch",
                    "cwd": "/tmp",
                    "cmd": f"cat {mx_log} | wc -l",
                    "start_collapsed": False,
                },
            })
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "set-var", "gx": 42, "gy": 2}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "name", "value": "COUNT"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 2, "from_port": "out", "to_node": 3, "to_port": "arg:value"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "math", "gx": 64, "gy": 2}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "op", "value": "*"}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "b", "value": "2"}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 3, "from_port": "value", "to_node": 4, "to_port": "arg:a"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "compare", "gx": 64, "gy": 15}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 5, "field": "op", "value": ">"}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 5, "field": "b", "value": "10"}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 3, "from_port": "value", "to_node": 5, "to_port": "arg:a"}})
            time.sleep(0.2)
            matrix_ipc({"action": "select", "node_ids": [5], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "variables", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25n_matrix_math_compare_var_hoist.png")

            # Visual showcase: Checkpoint 1 — Extra flags + `--help` chips + Dry-Run Effects Ledger & unified file diff!
            cp1_dir = "/tmp/mx_vis_cp1"
            os.makedirs(cp1_dir, exist_ok=True)
            with open(os.path.join(cp1_dir, "errors.log"), "w") as f_cp1:
                f_cp1.write("10:00 ERROR legacy_timeout\n10:02 error db_timeout\n")
            with open(os.path.join(cp1_dir, "stale.tmp"), "w") as f_cp1:
                f_cp1.write("tmp\n")
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "cp1-effects-vis",
                    "mode": "scratch",
                    "cwd": cp1_dir,
                    "cmd": f"cat {mx_log} | grep -i error | head -n 3",
                    "start_collapsed": False,
                },
            })
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 2, "field": "extra_flags", "value": "-n --color=never"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_port", "node_type": "save-copy", "target_node": 3, "target_port": "out", "target_side": "out"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "file", "value": "errors.log"}})
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "make-dir", "gx": 2, "gy": 16}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 5, "field": "path", "value": "dist/out"}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "command", "gx": 24, "gy": 16}})
            time.sleep(0.15)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 6, "field": "raw", "value": "rm *.tmp"}})
            time.sleep(0.25)
            matrix_ipc({"action": "select", "node_ids": [], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "shell", "tab": "inspector", "liveOutTab": "effects", "fit": True})
            time.sleep(0.35)
            shot("25o_matrix_effects_ledger_diff.png")

            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            matrix_ipc({"action": "ui", "showFlagHints": True})
            time.sleep(0.55)
            shot("25p_matrix_extra_flags_help.png")
            matrix_ipc({"action": "ui", "showFlagHints": False, "liveOutTab": "output"})
            import shutil as _sh_cp1
            _sh_cp1.rmtree(cp1_dir, ignore_errors=True)

            # Visual showcase: Checkpoint 2 — Power Pack (`awk`/`jq` code-faceplates + recipes, `fzf` mock picker, `cut`, `write >`, `curl`)!
            cp2_dir = "/tmp/mx_vis_cp2"
            os.makedirs(cp2_dir, exist_ok=True)
            with open(os.path.join(cp2_dir, "picked.txt"), "w") as f_cp2:
                f_cp2.write("legacy.log\n")
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "cp2-awk-jq-vis",
                    "mode": "scratch",
                    "cwd": cp2_dir,
                    "cmd": None,
                },
            })
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "print", "gx": 2, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 1, "field": "text", "value": "10,alpha\n25,beta\n5,gamma"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "awk", "gx": 22, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_fields", "node_id": 2, "fields": {"sep": ",", "program": "{ s += $1 } END { print s }"}}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 1, "from_port": "out", "to_node": 2, "to_port": "in"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "print", "gx": 2, "gy": 15}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 3, "field": "text", "value": '[{"name":"alpha"},{"name":"beta"}]'}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "jq", "gx": 22, "gy": 15}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "filter", "value": ".[] | .name"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 3, "from_port": "out", "to_node": 4, "to_port": "in"}})
            time.sleep(0.35)
            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "text", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25q_matrix_power_pack_awk_jq_recipes.png")

            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "cp2-fzf-write-vis",
                    "mode": "scratch",
                    "cwd": cp2_dir,
                    "cmd": None,
                },
            })
            time.sleep(0.2)
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "print", "gx": 2, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 1, "field": "text", "value": "src/main.rs:12:err\nsrc/ops.rs:48:warn\nsrc/graph.rs:99:ok"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "fzf", "gx": 22, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 1, "from_port": "out", "to_node": 2, "to_port": "in"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 2, "field": "mock_pick", "value": 1}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "cut-cols", "gx": 42, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 2, "from_port": "out", "to_node": 3, "to_port": "in"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "write-file", "gx": 62, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 4, "field": "file", "value": "picked.txt"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 3, "from_port": "out", "to_node": 4, "to_port": "in"}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "curl", "gx": 2, "gy": 15}})
            matrix_ipc({"action": "cmd", "payload": {"op": "set_field", "node_id": 5, "field": "method", "value": "POST"}})
            time.sleep(0.4)
            matrix_ipc({"action": "select", "node_ids": [2], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "io", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25r_matrix_fzf_mock_write_curl.png")
            _sh_cp1.rmtree(cp2_dir, ignore_errors=True)

            # Visual showcase: Checkpoint 3 — True Nested Sub-Grids (`for` Iteration Scrubber, `if/else` THEN/ELSE lanes, `fn()`, `rg-fzf` import)!
            cp3_dir = "/tmp/mx_vis_cp3"
            os.makedirs(cp3_dir, exist_ok=True)
            with open(os.path.join(cp3_dir, "alpha.log"), "w") as f3:
                f3.write("INFO alpha service ok\n")
            with open(os.path.join(cp3_dir, "beta.log"), "w") as f3:
                f3.write("ERROR beta timeout 504\nWARN beta retry\n")
            with open(os.path.join(cp3_dir, "gamma.log"), "w") as f3:
                f3.write("INFO gamma healthy\n")

            # Shot 25s: Inside `for f in *.log` Sub-Grid with Iteration Scrubber on `beta.log` (2/3) feeding live `cat "$f"` -> `grep` -> `Scope`!
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "cp3-loop-subgrid-vis",
                    "mode": "scratch",
                    "cwd": cp3_dir,
                    "cmd": 'for f in *.log; do [ -e "$f" ] || continue; cat "$f" | grep -i beta; done',
                },
            })
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "dive_subgrid", "node_id": 1, "lane": None}, "fit": True})
            time.sleep(0.25)
            matrix_ipc({"action": "cmd", "payload": {"op": "set_subgrid_iter", "index": 1}})
            matrix_ipc({"action": "cmd", "payload": {"op": "drop_node_on_canvas", "node_type": "probe", "gx": 44, "gy": 2}})
            matrix_ipc({"action": "cmd", "payload": {"op": "connect", "from_node": 2, "from_port": "out", "to_node": 3, "to_port": "in"}})
            time.sleep(0.35)
            matrix_ipc({"action": "ui", "cat": "loops", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25s_matrix_subgrid_loop_scrubber.png")

            # Shot 25t: Root canvas of an `rg-fzf`-style script with `fn()` (`die()`), `for cmd in rg fzf bat jq`, and `if` (`● THEN` active pill + `↘ Dive` buttons)!
            rg_vis_src = (
                'die() {\n  echo "error: $1" >&2\n  exit 1\n}\n'
                'for cmd in rg fzf bat jq; do echo "$cmd"; done\n'
                'if [ -f alpha.log ]; then cat alpha.log | grep -i alpha; else echo missing; fi\n'
            )
            matrix_ipc({
                "action": "cmd",
                "payload": {
                    "op": "open_session",
                    "session_id": "cp3-if-fn-vis",
                    "mode": "scratch",
                    "cwd": cp3_dir,
                    "cmd": rg_vis_src,
                },
            })
            time.sleep(0.3)
            matrix_ipc({"action": "select", "node_ids": [3], "wire_ids": []})
            matrix_ipc({"action": "ui", "cat": "shell", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25t_matrix_subgrid_if_lanes_and_fn.png")

            # Shot 25u: Inside `if` Sub-Grid showing `Root › if [ -f alpha.log ] [THEN]` breadcrumb + live `● THEN` / `ELSE` lane tabs!
            matrix_ipc({"action": "cmd", "payload": {"op": "dive_subgrid", "node_id": 3, "lane": "then"}, "fit": True})
            time.sleep(0.35)
            matrix_ipc({"action": "ui", "cat": "conditions", "tab": "inspector", "fit": True})
            time.sleep(0.35)
            shot("25u_matrix_subgrid_if_then_else.png")
            _sh_cp1.rmtree(cp3_dir, ignore_errors=True)

            matrix_ipc({"action": "done", "run": False})
            time.sleep(0.5)

            # Verify comet-term prompt selection highlight + copy + backspace deletion!
            send_key("ctrl-c")
            time.sleep(0.15)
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
                run(["herdr-app", "do", "mod.open", "--name", "prefix"])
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
