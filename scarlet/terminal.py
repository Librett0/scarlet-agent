"""terminal.py - shell sessions for the PC app (standard library only).

Each session is a shell started with pty.fork() inside a task's folder. The page shows the output
(read()) and types into the shell (write()). A reader thread per session drains the master fd into
a buffer that keeps the last 512 KiB of output plus a running total, so read(after=...) can give the
client everything since its last offset without duplicating output.
"""
import errno
import fcntl
import os
import secrets
import shutil
import signal
import struct
import threading
import time
import termios
import warnings

KEEP = 512 * 1024  # bytes of output kept per session
MAX_SESSIONS = 6


class Session:
    """One pty-backed shell. Reader thread fills `buf` (the last KEEP bytes) and bumps `total`."""

    def __init__(self, cwd, cols, rows, shell):
        self.id = secrets.token_hex(4)
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        self.shell = shell
        self.started = time.time()
        self.cond = threading.Condition()
        self.buf = bytearray()   # keeps the last KEEP bytes of output
        self.total = 0           # bytes ever produced
        self.exit = None         # None while running, exit code afterwards
        self.last_used = self.started
        # everything Python-level happens before the fork: the server is threaded, and the child only makes
        # system calls until exec
        env = dict(os.environ)
        env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor", "SCARLET_TERMINAL": "1"})
        argv = ["-" + os.path.basename(shell)]
        self.master, slave = os.openpty()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            os.close(self.master)
            try:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            except OSError:
                pass
            if slave != 0:
                os.dup2(slave, 0)
                os.dup2(slave, 1)
                os.dup2(slave, 2)
                if slave > 2:
                    os.close(slave)
            try:
                os.chdir(cwd)
                os.execve(shell, argv, env)
            except OSError:
                os._exit(127)
        os.close(slave)
        self.pid = pid
        self.pgid = pid  # setsid() in the child -> pgid == pid
        self.reader = threading.Thread(target=self._read_loop, name="term-reader-" + self.id, daemon=True)
        self.reader.start()

    def _read_loop(self):
        while True:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                data = b""
            if not data:
                break
            with self.cond:
                self.buf.extend(data)
                if len(self.buf) > KEEP:
                    del self.buf[:-KEEP]
                self.total += len(data)
                self.cond.notify_all()
        self.exit = self._wait_exit()
        with self.cond:
            self.cond.notify_all()

    def _wait_exit(self):
        """Wait for the child, reaping it; returns its exit code (or -signal, or 255 if unknown)."""
        while True:
            try:
                pid, status = os.waitpid(self.pid, 0)
            except ChildProcessError:
                return 255
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                return 255
            if os.WIFSIGNALED(status):
                return -os.WTERMSIG(status)
            return os.WEXITSTATUS(status)

    def touch(self):
        self.last_used = time.time()

    def write(self, data):
        payload = data.encode("utf-8")
        view = memoryview(payload)
        while view:
            try:
                n = os.write(self.master, view)
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                raise
            view = view[n:]

    def read(self, after=0, wait=0.0):
        wait = min(max(wait, 0.0), 25.0)
        deadline = time.time() + wait
        while True:
            with self.cond:
                base = self.total - len(self.buf)  # offset of the first byte kept in buf
                start = max(after, base, 0)
                chunk = bytes(self.buf[start - base:])
                ended = self.exit is not None
                if chunk or ended or wait <= 0:
                    break
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
        with self.cond:
            return {"data": chunk.decode("utf-8", errors="replace"),
                    "next": self.total, "alive": self.exit is None, "exit": self.exit}

    def resize(self, cols, rows):
        self.cols = min(max(cols, 20), 400)
        self.rows = min(max(rows, 5), 200)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
        try:
            os.killpg(self.pgid, signal.SIGWINCH)
        except OSError:
            pass

    def close(self):
        try:
            os.killpg(self.pgid, signal.SIGHUP)
        except OSError:
            pass
        deadline = time.time() + 2.0
        reaped = False
        while time.time() < deadline:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                reaped = True
                break
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                break
            if pid:
                reaped = True
                break
            time.sleep(0.05)
        if not reaped:
            try:
                os.killpg(self.pgid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(self.pid, 0)
            except (ChildProcessError, OSError):
                pass
        try:
            os.close(self.master)
        except OSError:
            pass


class Terminals:
    """Registry of shell sessions, guarded by one lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}

    def _session(self, id):
        session = self.sessions.get(id)
        if session is None:
            raise KeyError("no terminal " + str(id))
        return session

    def open(self, cwd, cols=100, rows=30, shell=None):
        cwd = os.path.abspath(cwd)
        if not os.path.isdir(cwd):
            raise ValueError("no such directory: " + cwd)
        shell = shell or os.environ.get("SHELL") or "/bin/bash"
        if not os.path.isabs(shell):
            shell = shutil.which(shell) or "/bin/sh"
        cols = min(max(cols, 20), 400)
        rows = min(max(rows, 5), 200)
        with self.lock:
            if len(self.sessions) >= MAX_SESSIONS:
                raise ValueError("too many terminals (max %d)" % MAX_SESSIONS)
            session = Session(cwd, cols, rows, shell)
            self.sessions[session.id] = session
            return session.id

    def write(self, id, data):
        session = self._session(id)
        session.write(data)
        session.touch()

    def read(self, id, after=0, wait=0.0):
        session = self._session(id)
        session.touch()
        return session.read(after, wait)

    def resize(self, id, cols, rows):
        session = self._session(id)
        session.resize(cols, rows)
        session.touch()

    def close(self, id):
        session = self.sessions.pop(id, None)
        if session is None:
            raise KeyError("no terminal " + str(id))
        session.close()

    def list(self):
        with self.lock:
            return [{"id": s.id, "cwd": s.cwd, "alive": s.exit is None, "started": s.started,
                     "cols": s.cols, "rows": s.rows} for s in self.sessions.values()]

    def reap(self, idle=1800):
        now = time.time()
        with self.lock:
            doomed = [s for s in self.sessions.values()
                      if (now - s.last_used) >= idle or (s.exit is not None and now - s.started >= 60)]
            for s in doomed:
                self.sessions.pop(s.id, None)
        for s in doomed:
            s.close()

    def close_all(self):
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for s in sessions:
            s.close()


TERMINALS = Terminals()
