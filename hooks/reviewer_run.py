#!/usr/bin/env python3
"""Run ONE external reviewer command with stdin and a wall-clock deadline that
this process OWNS - a development tool, not a hook (nothing registers it; run
it by hand or as the last command of a background task).

Why it exists (issue #296, 2026-11-02): a cross-model-review dry-run sat
blocked for about three days on its Codex leg. The reviewer was launched with
a POSITIONAL prompt from a background process whose inherited stdin never
reached EOF. `codex exec --help` documents that when stdin is piped and a
prompt is also given, stdin is appended as an extra input block - so codex
waited for an EOF that never came. Nothing bounded the wait. The Grok leg in
the same run finished, because it read a prompt file and never touched stdin.
The plumbing was at fault, not the reviewer.

This tool makes both resources structural instead of conventional:

  stdin     never inherited. `/dev/null` by default (pattern A: positional
            prompt), or `--stdin-file F` (pattern B: `codex exec ... -`
            reading the prompt from stdin). F must be a REGULAR file: pipes,
            FIFOs, terminals and devices (so also /dev/stdin) are refused as
            a launch error, because none of them is guaranteed to reach EOF.
  deadline  required, finite, owned here - not by the reviewer, and with no
            timeout(1) dependency (absent on stock macOS). On expiry the
            child's whole process group gets SIGTERM, then SIGKILL after
            --grace seconds, and the direct child is reaped. SIGTERM, SIGHUP
            or SIGINT sent to THIS process do the same (status INTERRUPTED);
            a repeated signal does not cut the grace short.

A deadline is a MISSING LENS, never a verdict: the reviewer writes into
pipes, and THIS process is the only writer of `<out>.partial` and
`<out>.err` (both created fresh by it). `<out>.partial` is renamed to `<out>`
only when the child exits on its own and no stop signal arrived, and only after everything left in its
process group is killed and gone and both pipes are drained and closed. A
process that still holds the reviewer's stdout (one that left the group)
then writes into a closed pipe, so `<out>` cannot change through it after
the status line. After a deadline, interrupt, signal death or launch error,
`<out>` does not exist, so a half-written "PROCEED" can never be read as the
review. One run at a time per `--out`: a second run on the same path while
the first holds `<out>.lock` is a LAUNCH_ERROR (the lock file is left behind).

Usage:

    python3 hooks/reviewer_run.py --deadline 600 --out review.txt -- codex exec -m MODEL "$(cat packet.md)"
    python3 hooks/reviewer_run.py --deadline 600 --out review.txt --stdin-file packet.md -- codex exec -m MODEL -

stderr goes to `<out>.err`. Read `<out>` only after the final status line says
COMPLETED, then still check the body per cross-model-review §5 (exit 0 with an
empty or error body is not a pass).

Status (final stdout line) and exit code:
  COMPLETED          <child's>  the child exited on its own; lens present
  SIGNALLED          128+N      the child died of signal N it was not sent by
                                this tool (OOM killer, an outside kill); lens missing
  DEADLINE_EXCEEDED  124        killed at the deadline; lens missing
  INTERRUPTED        128+N      this tool got signal N and killed the reviewer;
                                lens missing
  LAUNCH_ERROR       125        the command could not be started, or --out
                                / --stdin-file could not be opened; lens missing
  (no status line)   2          usage error
The exit code alone is ambiguous - a reviewer may itself exit 124, 125 or 2.
The status line decides:
  REVIEWER_RUN status=<S> exit=<n> elapsed=<s>s lens=<present|missing> out=<path>

Does NOT guarantee: that a descendant which left the process group (its own
setsid) is killed - it is outside the group and can outlive this run, though
not write to `<out>` or `<out>.err` through the fds it inherited; anything if THIS process is
SIGKILLed (no handler can run; the reviewer is then unbounded); that a
group signal sent after the direct child is reaped cannot reach a reused
group id (only possible once the group is empty and the pid space wrapped
in between; a non-reaping wait, os.waitid, is absent on macOS); that the body
is a valid verdict (that is the caller's §5 check). Python 3.8+, stdlib only,
POSIX.
"""
import argparse
import errno
import fcntl
import math
import os
import select
import signal
import stat
import subprocess
import sys
import time

STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
POLL = 0.1  # seconds between checks for a received signal while the reviewer runs


def positive_seconds(text):
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number: %r" % text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite number > 0, got %r" % text)
    return value


def killpg_quiet(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        # group gone; Darwin reports a group holding only zombies as EPERM
        pass


def kill_group(proc, grace):
    """SIGTERM the child's process group, SIGKILL it after `grace`, reap the child."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        killpg_quiet(proc.pid, sig)
        try:
            proc.wait(timeout=wait)
            break
        except subprocess.TimeoutExpired:
            continue
    # the group may still hold members after the direct child died: SIGKILL them
    killpg_quiet(proc.pid, signal.SIGKILL)


def wait_group_gone(pgid, seconds):
    """Poll until no member of the group can still run (a zombie cannot write)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):  # Darwin: zombie-only group is EPERM
            return
        time.sleep(0.02)


def open_fresh(path):
    """Create `path` as a new regular file this process alone writes (no FIFO, no symlink)."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644), "wb")


def drain(fd, dst, max_reads=16):
    """Copy what pipe `fd` holds to `dst`, at most `max_reads` reads, never blocking; True at EOF.

    Bounded so a writer that keeps the pipe full (or a slow `dst`) cannot keep the
    caller from its deadline and signal checks."""
    for _ in range(max_reads):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return False
        if not data:
            return True
        dst.write(data)
    return False


def open_stdin(path):
    """/dev/null, or `path` if it is a regular file. Never blocks on open."""
    if path is None:
        return open(os.devnull, "rb")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # a writerless FIFO must not block here
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file (pipes, FIFOs, terminals and "
                                        "devices are refused: they may never reach EOF)", path)
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--deadline", type=positive_seconds, required=True,
                        help="wall-clock seconds before the reviewer is killed (required)")
    parser.add_argument("--out", required=True, help="final path of the reviewer's stdout")
    parser.add_argument("--stdin-file", help="regular file to use as the child's stdin (default /dev/null)")
    parser.add_argument("--grace", type=positive_seconds, default=5.0,
                        help="seconds between SIGTERM and SIGKILL at the deadline (default 5)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the reviewer argv")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no reviewer command given (put it after --)")

    # record a stop signal instead of dying of it: the reviewer is in its own session,
    # so dying here would orphan it with no deadline. A signal the caller set to
    # SIG_IGN (nohup, a background `&`) stays ignored.
    received = []

    def on_signal(signum, _frame):
        received.append(signum)

    for sig in STOP_SIGNALS:
        if signal.getsignal(sig) is not signal.SIG_IGN:
            signal.signal(sig, on_signal)

    out_path = os.path.abspath(args.out)
    partial, err_path = out_path + ".partial", out_path + ".err"
    start = time.monotonic()

    def finish(status, code):
        lens = "present" if status == "COMPLETED" else "missing"
        try:
            print("REVIEWER_RUN status=%s exit=%d elapsed=%.1fs lens=%s out=%s"
                  % (status, code, time.monotonic() - start, lens, out_path), flush=True)
        except OSError:  # stdout gone (closed terminal): the exit code still carries it
            pass
        return code

    # one run per --out: a concurrent run sharing the path could remove our .partial
    # and have its own still-running body promoted by us. Held until this process exits.
    try:
        lock_fd = os.open(out_path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NONBLOCK, 0o644)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("reviewer_run: another reviewer_run is using --out %s" % out_path, file=sys.stderr)
        return finish("LAUNCH_ERROR", 125)
    except OSError as exc:
        print("reviewer_run: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return finish("LAUNCH_ERROR", 125)

    # a stale body from an earlier run must never be mistaken for this run's
    try:
        os.remove(out_path)
    except FileNotFoundError:
        pass

    stdin = out_f = err_f = None
    try:
        try:
            stdin = open_stdin(args.stdin_file)
            out_f = open_fresh(partial)
            err_f = open_fresh(err_path)
        except OSError as exc:
            print("reviewer_run: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
            return finish("LAUNCH_ERROR", 125)
        if received:
            return finish("INTERRUPTED", 128 + received[0])
        try:
            proc = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
        except OSError as exc:  # not found, not executable, exec format error, ...
            print("reviewer_run: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
            return finish("LAUNCH_ERROR", 125)
        deadline_at = time.monotonic() + args.deadline
        pipes = {proc.stdout.fileno(): out_f, proc.stderr.fileno(): err_f}
        for fd in pipes:
            os.set_blocking(fd, False)
        live = set(pipes)

        def close_pipes():
            # drain what is buffered (a bounded budget: a writer that left the group may
            # never stop), then close: it now writes into a closed pipe, never into our files
            for fd in list(live):
                drain(fd, pipes[fd], max_reads=256)
            proc.stdout.close()
            proc.stderr.close()

        status = None
        try:
            while True:
                if received:
                    status = ("INTERRUPTED", 128 + received[0])
                    break
                remaining = deadline_at - time.monotonic()
                if remaining <= 0:
                    status = ("DEADLINE_EXCEEDED", 124)
                    break
                ready = select.select(list(live), [], [], min(POLL, remaining))[0] if live else []
                if not live:
                    time.sleep(min(POLL, remaining))
                for fd in ready:
                    if drain(fd, pipes[fd]):
                        live.discard(fd)
                rc = proc.poll()
                if rc is not None:
                    break
        except BaseException:
            kill_group(proc, args.grace)  # a crash here must not orphan the reviewer
            raise
        if status is not None:
            kill_group(proc, args.grace)
            wait_group_gone(proc.pid, 5.0)
            close_pipes()
            return finish(*status)
        # the reviewer exited on its own; anything it left in its group could still
        # write before we declare the body final: kill it and wait until it is gone
        killpg_quiet(proc.pid, signal.SIGKILL)
        wait_group_gone(proc.pid, 5.0)
        close_pipes()
    finally:
        for f in (stdin, out_f, err_f):
            if f is not None:
                f.close()

    if received:  # a stop signal that arrived during cleanup still means no verdict
        return finish("INTERRUPTED", 128 + received[0])
    if rc < 0:  # died of a signal it was not sent by us: not a finished review
        return finish("SIGNALLED", 128 - rc)
    os.replace(partial, out_path)
    return finish("COMPLETED", rc)


if __name__ == "__main__":
    sys.exit(main())
