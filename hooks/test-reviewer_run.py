#!/usr/bin/env python3
"""Regression suite for reviewer_run.py (issue #296: reviewer stdin and deadline
are owned resources).

Every case runs the REAL tool as a subprocess against a fake reviewer that
behaves like `codex exec` with a positional prompt: when stdin is not a TTY it
reads stdin to EOF before answering. Assertions read the tool's exit status,
its final status line, the files it leaves, and whether the processes it
started are still alive. No network, no real codex.
"""
import importlib.util
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.realpath(__file__))
TOOL = os.path.join(HERE, "reviewer_run.py")
PY = sys.executable

# FAKE_MODE: answer  - read stdin to EOF (as codex does with a positional prompt), print PROCEED
#            exit3   - print PROCEED, exit 3
#            hang    - print PROCEED, write pids, start a same-group grandchild, sleep forever
#            stubborn- like hang, but ignore SIGTERM
#            cat     - copy stdin to stdout
#            linger  - print PROCEED, leave a same-group grandchild that writes "FIX R1" 1s later, exit 0
#            termkid - die on SIGTERM, but first start a same-group grandchild that ignores SIGTERM
#            selfkill- print PROCEED, then die of SIGKILL
#            setsidw - print PROCEED, leave a setsid descendant holding stdout that writes "FIX F1" 0.5s later
FAKE = r'''#!%(py)s
import os, signal, subprocess, sys, time
mode = os.environ["FAKE_MODE"]
if mode == "answer":
    if len(sys.argv) > 1 and not sys.stdin.isatty():
        sys.stdin.read()  # blocks until EOF, like codex's <stdin> block
    print("PROCEED"); sys.exit(0)
if mode == "exit3":
    print("PROCEED"); sys.exit(3)
if mode == "cat":
    sys.stdout.write(sys.stdin.read()); sys.exit(0)
if mode == "linger":
    print("PROCEED", flush=True)
    kid = subprocess.Popen([sys.executable, "-c",
                            "import sys, time; time.sleep(1); print('FIX R1', flush=True); time.sleep(600)"])
    with open(os.environ["FAKE_PIDS"], "w") as f:
        f.write("%%d %%d" %% (os.getpid(), kid.pid))
    sys.exit(0)
if mode == "selfkill":
    print("PROCEED", flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "termkid":
    ready = os.environ["FAKE_PIDS"] + ".ready"
    kid = subprocess.Popen([sys.executable, "-c",
                            "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            "open(sys.argv[1], 'w').close(); time.sleep(600)", ready])
    while not os.path.exists(ready):  # publish pids only once SIGTERM is really ignored
        time.sleep(0.01)
    with open(os.environ["FAKE_PIDS"], "w") as f:
        f.write("%%d %%d" %% (os.getpid(), kid.pid))
    time.sleep(600)
if mode == "setsidw":
    print("PROCEED", flush=True)
    if os.fork() == 0:  # leaves the group, keeps the reviewer's stdout, writes after the exit
        os.setsid()
        with open(os.environ["FAKE_PIDS"], "w") as f:
            f.write("%%d %%d" %% (os.getppid(), os.getpid()))
        time.sleep(0.5)
        try:
            os.write(1, b"FIX F1\n")
        except OSError:
            pass
        time.sleep(600)
    time.sleep(0.2)  # let the descendant publish its pid first
    sys.exit(0)
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("PROCEED", flush=True)
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
with open(os.environ["FAKE_PIDS"], "w") as f:
    f.write("%%d %%d" %% (os.getpid(), kid.pid))
time.sleep(600)
'''

FAILS = []


def check(name, cond, info=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  <- " + info))
    if not cond:
        FAILS.append(name)


def final(text):
    lines = [l for l in text.strip().splitlines() if l.startswith("REVIEWER_RUN ")]
    return lines[-1] if lines else ""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0); ask ps for a live state
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def gone_within(pids, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not any(alive(p) for p in pids):
            return True
        time.sleep(0.1)
    return not any(alive(p) for p in pids)


def main():
    root = tempfile.mkdtemp(prefix="reviewer-run-test-")
    try:
        fake = os.path.join(root, "fake-codex")
        with open(fake, "w") as f:
            f.write(FAKE % {"py": PY})
        os.chmod(fake, 0o755)
        out = os.path.join(root, "review.txt")
        pids = os.path.join(root, "pids")

        def tool(mode, *args, deadline="10", stdin=subprocess.DEVNULL, timeout=60):
            env = dict(os.environ, FAKE_MODE=mode, FAKE_PIDS=pids)
            argv = [PY, TOOL, "--deadline", deadline, "--out", out] + list(args)
            held = None
            if stdin == "open":
                # the incident's ambient stdin: a pipe whose write end stays open, so it
                # never reaches EOF (communicate() would close a PIPE it created)
                r, held = os.pipe()
                stdin = r
            p = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 env=env, text=True)
            if held is not None:
                os.close(r)
            try:
                o, e = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:  # the tool itself hung: a FAIL, not a crash
                p.kill()
                o, e = p.communicate()
                return None, o, e + "\n[test: tool did not exit within %ss]" % timeout
            finally:
                if held is not None:
                    os.close(held)
            return p.returncode, o, e

        # R1 RED reproduction (bounded): a positional-prompt reviewer that inherits an
        # open stdin never returns. This is the #296 failure without the tool.
        env = dict(os.environ, FAKE_MODE="answer", FAKE_PIDS=pids)
        naive = subprocess.Popen([fake, "the packet"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        try:
            naive.wait(timeout=2)
            blocked = False
        except subprocess.TimeoutExpired:
            blocked = True
        finally:
            naive.kill()
            naive.wait()
        check("R1 RED: naive launch with inherited open stdin is still blocked after 2s", blocked)

        # R2 same reviewer through the tool, tool itself holding an open never-closed stdin
        t = time.monotonic()
        rc, o, e = tool("answer", "--", fake, "the packet", stdin="open")
        body = open(out).read() if os.path.exists(out) else ""
        check("R2 tool gives the child DEVNULL: COMPLETED exit 0 fast, body kept",
              rc == 0 and "status=COMPLETED" in final(o) and "lens=present" in final(o)
              and body.strip() == "PROCEED" and time.monotonic() - t < 10,
              "rc=%s %s %s" % (rc, o, e))

        # R3 a normal child keeps its real exit status
        rc, o, e = tool("exit3", "--", fake, "p")
        check("R3 real exit passed through (3, COMPLETED)", rc == 3 and "status=COMPLETED exit=3" in final(o),
              "rc=%s %s" % (rc, o))

        # R4 hanging reviewer that already printed PROCEED: bounded, no verdict, reaped
        with open(out, "w") as f:
            f.write("PROCEED\n")  # stale body from an earlier run
        t = time.monotonic()
        rc, o, e = tool("hang", "--grace", "0.5", "--", fake, "p", deadline="3")
        took = time.monotonic() - t
        check("R4 deadline -> exit 124 DEADLINE_EXCEEDED lens=missing within 10s",
              rc == 124 and "status=DEADLINE_EXCEEDED" in final(o) and "lens=missing" in final(o) and took < 10,
              "rc=%s took=%.1f %s %s" % (rc, took, o, e))
        check("R4 timeout never a verdict: <out> absent (stale one removed), body only in .partial",
              not os.path.exists(out) and "PROCEED" in open(out + ".partial").read(),
              "out exists=%s" % os.path.exists(out))
        child, grandchild = map(int, open(pids).read().split())
        check("R4 direct reviewer and same-group grandchild reaped",
              gone_within([child, grandchild], 3), "alive: %s" % [p for p in (child, grandchild) if alive(p)])

        # R5 a reviewer that ignores SIGTERM is still killed (SIGKILL after grace)
        os.remove(pids)
        rc, o, e = tool("stubborn", "--grace", "0.5", "--", fake, "p", deadline="3")
        child, grandchild = map(int, open(pids).read().split())
        check("R5 SIGTERM-ignoring reviewer: 124, then gone",
              rc == 124 and gone_within([child, grandchild], 3), "rc=%s %s" % (rc, o))

        # R6 pattern B: prompt via a finite stdin file completes
        packet = os.path.join(root, "packet.md")
        with open(packet, "w") as f:
            f.write("review this\n")
        rc, o, e = tool("cat", "--stdin-file", packet, "--", fake, "-", stdin="open")
        check("R6 --stdin-file is the child's stdin (finite EOF), COMPLETED",
              rc == 0 and open(out).read() == "review this\n", "rc=%s %s %s" % (rc, o, e))

        # R7 launch errors are a missing lens, never a pass
        rc, o, e = tool("answer", "--", os.path.join(root, "no-such-reviewer"))
        check("R7 missing command -> 125 LAUNCH_ERROR, no <out>",
              rc == 125 and "status=LAUNCH_ERROR" in final(o) and not os.path.exists(out), "rc=%s %s" % (rc, o))
        rc, o, e = tool("cat", "--stdin-file", os.path.join(root, "nope.md"), "--", fake, "-")
        check("R7 unreadable --stdin-file -> 125 LAUNCH_ERROR", rc == 125 and "status=LAUNCH_ERROR" in final(o),
              "rc=%s %s" % (rc, o))

        # R8 usage: the deadline is required and finite
        for bad in ("0", "-5", "nan", "inf"):
            p = subprocess.run([PY, TOOL, "--deadline", bad, "--out", out, "--", fake],
                               capture_output=True, text=True, timeout=30)
            check("R8 --deadline %s rejected (exit 2)" % bad, p.returncode == 2, p.stderr[-200:])
        p = subprocess.run([PY, TOOL, "--out", out, "--", fake], capture_output=True, text=True, timeout=30)
        check("R8 missing --deadline rejected (exit 2)", p.returncode == 2, p.stderr[-200:])
        p = subprocess.run([PY, TOOL, "--deadline", "5", "--out", out], capture_output=True, text=True, timeout=30)
        check("R8 missing command rejected (exit 2)", p.returncode == 2, p.stderr[-200:])

        def wait_pids(seconds=10):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if os.path.exists(pids) and len(open(pids).read().split()) == 2:
                    return list(map(int, open(pids).read().split()))
                time.sleep(0.05)
            raise AssertionError("fake reviewer never wrote its pids")

        def start(mode, *args, deadline="30"):
            if os.path.exists(pids):
                os.remove(pids)
            env = dict(os.environ, FAKE_MODE=mode, FAKE_PIDS=pids)
            return subprocess.Popen([PY, TOOL, "--deadline", deadline, "--out", out] + list(args),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=env, text=True)

        # R9 the tool itself is signalled (task stopped, terminal closed): the reviewer must
        # not be orphaned, and a second signal during --grace must not cut the cleanup short
        p = start("stubborn", "--grace", "1", "--", fake, "p")
        child, grandchild = wait_pids()
        p.send_signal(signal.SIGTERM)
        time.sleep(0.3)
        p.send_signal(signal.SIGINT)  # lands inside the grace period
        time.sleep(0.3)
        in_grace = alive(child)  # SIGTERM-ignoring child: only the SIGKILL after --grace 1 ends it
        o, e = p.communicate(timeout=30)
        check("R9 a second signal does not cut --grace short (child alive 0.6s in)", in_grace)
        check("R9 SIGTERM to the tool -> INTERRUPTED exit 143 lens=missing, no <out>",
              p.returncode == 143 and "status=INTERRUPTED" in final(o) and "lens=missing" in final(o)
              and not os.path.exists(out), "rc=%s %s %s" % (p.returncode, o, e[-300:]))
        check("R9 SIGTERM-ignoring reviewer and grandchild gone despite a second signal",
              gone_within([child, grandchild], 3), "alive: %s" % [x for x in (child, grandchild) if alive(x)])

        # R10 direct child dies on SIGTERM, grandchild ignores it: the final group SIGKILL
        p = start("termkid", "--grace", "0.5", "--", fake, "p", deadline="3")
        child, grandchild = wait_pids()
        o, e = p.communicate(timeout=30)
        check("R10 SIGTERM-ignoring grandchild of a SIGTERM-dying reviewer is killed",
              p.returncode == 124 and gone_within([child, grandchild], 3),
              "rc=%s alive: %s" % (p.returncode, [x for x in (child, grandchild) if alive(x)]))

        # R11 a reviewer that exits on its own leaves no writer behind: <out> is final
        rc, o, e = tool("linger", "--", fake, "p")
        child, grandchild = map(int, open(pids).read().split())
        # killed by the tool, not by SIGPIPE on its 1s write: gone well before that write
        killed_by_tool = gone_within([grandchild], 0.4)
        time.sleep(1.5)  # the grandchild would have written FIX R1 by now
        body = open(out).read() if os.path.exists(out) else None
        check("R11 COMPLETED body does not change after the status line; leftover group killed",
              rc == 0 and "status=COMPLETED" in final(o) and body == "PROCEED\n" and killed_by_tool,
              "rc=%s body=%r killed_by_tool=%s" % (rc, body, killed_by_tool))
        if alive(grandchild):
            os.kill(grandchild, signal.SIGKILL)

        # R12 a reviewer killed by a signal it was not sent by the tool is not a finished review
        rc, o, e = tool("selfkill", "--", fake, "p")
        check("R12 signal death -> SIGNALLED exit 137 lens=missing, no <out>",
              rc == 137 and "status=SIGNALLED" in final(o) and "lens=missing" in final(o)
              and not os.path.exists(out), "rc=%s %s" % (rc, o))

        # R13 --stdin-file must be a regular file: a writerless FIFO must not hang the tool
        fifo = os.path.join(root, "fifo")
        os.mkfifo(fifo)
        t = time.monotonic()
        rc, o, e = tool("cat", "--stdin-file", fifo, "--", fake, "-", deadline="1", timeout=15)
        check("R13 FIFO --stdin-file -> 125 LAUNCH_ERROR fast",
              rc == 125 and "status=LAUNCH_ERROR" in final(o) and time.monotonic() - t < 5,
              "rc=%s %s %s" % (rc, o, e[-300:]))

        # R14 one run per --out: a concurrent run on the same path is refused
        p = start("hang", "--grace", "0.5", "--", fake, "p")
        child, grandchild = wait_pids()
        rc, o, e = tool("answer", "--", fake, "p")
        check("R14 concurrent run on the same --out -> 125 LAUNCH_ERROR",
              rc == 125 and "status=LAUNCH_ERROR" in final(o) and "another" in e, "rc=%s %s %s" % (rc, o, e))
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=30)
        gone_within([child, grandchild], 3)

        # R15 kill_group on a child that exited but is not reaped (Darwin: EPERM) must not raise
        spec = importlib.util.spec_from_file_location("reviewer_run", TOOL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        z = subprocess.Popen(["true"], start_new_session=True)
        time.sleep(0.3)
        try:
            mod.kill_group(z, 0.5)
            raised = None
        except Exception as exc:
            raised = repr(exc)
        check("R15 kill_group on an exited, unreaped child does not raise", raised is None, str(raised))
        z.wait()
        real_killpg = mod.os.killpg

        def eperm(pgid, sig):
            raise PermissionError(1, "Operation not permitted")
        mod.os.killpg = eperm
        try:
            z = subprocess.Popen(["true"], start_new_session=True)
            z.wait()
            mod.kill_group(z, 0.1)
            mod.wait_group_gone(z.pid, 1.0)
            raised = None
        except Exception as exc:
            raised = repr(exc)
        finally:
            mod.os.killpg = real_killpg
        check("R15 EPERM from killpg (Darwin zombie group) tolerated on any OS", raised is None, str(raised))

        # R16 a descendant that left the group and kept the reviewer's stdout cannot change
        # <out> after the status line
        rc, o, e = tool("setsidw", "--", fake, "p")
        body = open(out).read() if os.path.exists(out) else None
        _, desc = map(int, open(pids).read().split())
        time.sleep(1.0)  # the descendant writes at 0.5s
        later = open(out).read() if os.path.exists(out) else None
        check("R16 setsid descendant cannot rewrite <out> after COMPLETED",
              rc == 0 and "status=COMPLETED" in final(o) and body == later == "PROCEED\n",
              "rc=%s at-status=%r later=%r" % (rc, body, later))
        try:
            os.kill(desc, signal.SIGKILL)
        except ProcessLookupError:
            pass

        # R17 a stale <out>.err that is a FIFO must not hang the tool: it is replaced
        os.remove(out + ".err")
        os.mkfifo(out + ".err")
        t = time.monotonic()
        rc, o, e = tool("exit3", "--", fake, "p", deadline="5", timeout=15)
        check("R17 FIFO at <out>.err does not hang the tool; replaced by a regular file",
              rc == 3 and time.monotonic() - t < 10 and stat.S_ISREG(os.stat(out + ".err").st_mode),
              "rc=%s %s %s" % (rc, o, e[-200:]))

        # R18/R19 run in a child interpreter: they monkeypatch the module and install handlers
        def inproc(body, timeout):
            code = ("import importlib.util, os, signal, sys, time\n"
                    "spec = importlib.util.spec_from_file_location('rr', %r)\n"
                    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                    % TOOL) + body
            try:
                r = subprocess.run([sys.executable, "-c", code, out], capture_output=True,
                                   text=True, timeout=timeout, stdin=subprocess.DEVNULL)
                return r.returncode, r.stdout
            except subprocess.TimeoutExpired as exc:
                return None, "hung past %ss" % timeout

        # R18 a reviewer that keeps its pipe full, read by a slow sink, still meets the deadline
        t = time.monotonic()
        rc, o = inproc(
            "real = m.drain\n"
            "class Slow:\n"
            "    def __init__(s, d): s.d = d\n"
            "    def write(s, b): time.sleep(0.05); s.d.write(b)\n"
            "m.drain = lambda fd, dst, **k: real(fd, Slow(dst), **k)\n"
            "sys.exit(m.main(['--deadline', '2', '--grace', '0.5', '--out', sys.argv[1], '--', 'yes', 'reviewer-run-r18']))\n",
            timeout=20)
        subprocess.run(["pkill", "-f", "yes reviewer-run-r18"], capture_output=True)
        check("R18 continuous output + slow sink -> deadline still enforced",
              rc == 124 and "status=DEADLINE_EXCEEDED" in final(o) and time.monotonic() - t < 6,
              "rc=%s %s" % (rc, o[-300:]))

        # R19 a stop signal during natural-exit cleanup -> INTERRUPTED, nothing promoted
        if os.path.exists(out):
            os.remove(out)
        rc, o = inproc(
            "real = m.wait_group_gone\n"
            "def hit(pgid, s):\n"
            "    os.kill(os.getpid(), signal.SIGTERM); return real(pgid, s)\n"
            "m.wait_group_gone = hit\n"
            "sys.exit(m.main(['--deadline', '10', '--out', sys.argv[1], '--', sys.executable, '-c', 'print(\"PROCEED\")']))\n",
            timeout=20)
        check("R19 SIGTERM during natural-exit cleanup -> 143 INTERRUPTED, <out> absent",
              rc == 143 and "status=INTERRUPTED" in final(o) and not os.path.exists(out),
              "rc=%s %s exists=%s" % (rc, o[-300:], os.path.exists(out)))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("checks failed: %d" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
