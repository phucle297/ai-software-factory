"""Bounded POSIX subprocess I/O for trusted operator-supplied commands."""

import contextlib
import os
import selectors
import signal
import subprocess
import tempfile
import time


class LaunchError(ValueError):
    """The command never ran. Changing project files cannot fix that."""


def command(argv):
    if (not isinstance(argv, list) or not argv or
            any(not isinstance(arg, str) or '\0' in arg for arg in argv) or
            not argv[0].strip()):
        raise ValueError("expected a nonempty command argument list")
    return list(argv)


def duration(seconds):
    if type(seconds) not in (float, int) or not 0 < seconds <= 86400:
        raise ValueError("expected a positive timeout up to 24 hours")
    return seconds


def run(argv, *, cwd, timeout, cancel, consume, payload=b"", limit=4 << 20, env=None):
    """Deliver bounded binary chunks to consume(channel, bytes), return exit code."""
    deadline = time.monotonic() + duration(timeout)

    def check():
        if cancel is not None and cancel.is_set():
            raise ValueError("command cancelled")
        if time.monotonic() >= deadline:
            raise ValueError("command timed out")

    check()
    try:
        # A private file prevents a large request deadlocking with a full output pipe.
        with tempfile.TemporaryFile() as source, selectors.DefaultSelector() as streams:
            source.write(payload)
            source.seek(0)
            env = {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
            try:
                process = subprocess.Popen(command(argv), cwd=cwd, env=env, stdin=source,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True)
            except OSError as error:
                raise LaunchError(f"command could not start: {error.strerror}") from None
            with process as child:
                try:
                    streams.register(child.stdout, selectors.EVENT_READ, "stdout")
                    streams.register(child.stderr, selectors.EVENT_READ, "stderr")
                    while streams.get_map() or child.poll() is None:
                        check()
                        for key, _ in streams.select(0.025):
                            data = os.read(key.fd, 65536)
                            if not data:
                                streams.unregister(key.fd)
                                continue
                            limit -= len(data)
                            if limit < 0:
                                raise ValueError("command output limit exceeded")
                            consume(key.data, data)
                    check()
                    return child.returncode
                finally:
                    # Also remove background descendants left after a normal exit.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        raise ValueError("command could not run") from None
