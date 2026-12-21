"""POSIX worker transport: one absolute deadline covers every byte and parsing.

The supervisor owns each process/session. There are no reader threads or shared
queues, so a retired generation cannot deliver into its replacement's channel.
"""

from __future__ import annotations
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time


class WorkerError(RuntimeError):
    status = "worker_error"

    def __init__(self, message, *, exit_code=None, evidence=None, partial_output=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.evidence = evidence
        self.partial_output = partial_output


class HardTimeout(WorkerError, TimeoutError):
    status = "hard_timeout"


class WorkerProtocolError(WorkerError):
    status = "protocol_error"


class WorkerExited(WorkerError):
    status = "worker_exit"


def remaining_seconds(absolute_deadline_ns):
    remaining = (absolute_deadline_ns - time.monotonic_ns()) / 1e9
    if remaining <= 0:
        raise HardTimeout("Absolute request deadline exhausted")
    return remaining


def _reject_json_constant(value):
    raise ValueError("Nonstandard JSON numeric constant: " + value)


def _finite_json_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON numeric literal overflows finite representation: " + value)
    return number


def _strict_json_loads(value):
    return json.loads(value, parse_constant=_reject_json_constant, parse_float=_finite_json_float)


class Worker:
    def __init__(self, command, stderr_path, absolute_deadline_ns, *, max_response_bytes=134217728):
        if os.name != "posix":
            raise RuntimeError("The controller requires Linux nonblocking pipes")
        remaining_seconds(absolute_deadline_ns)
        self.command = list(map(str, command))
        self.stderr_path = Path(stderr_path)
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        self.stderr = self.stderr_path.open("xb")
        self.closed = False
        self.buffer = bytearray()
        self.max_response_bytes = max_response_bytes
        self.selector = selectors.DefaultSelector()
        self.process = None
        begin = time.monotonic_ns()
        try:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr,
                start_new_session=True,
                bufsize=0,
            )
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            self.selector.register(self.process.stdout, selectors.EVENT_READ, "read")
            row = self._read_response(absolute_deadline_ns)
            self.ready = row
            if row.get("type") != "ready":
                raise WorkerProtocolError("Invalid ready handshake")
            remaining_seconds(absolute_deadline_ns)
        except BaseException as exc:
            cleanup = self.terminate_and_reap(absolute_deadline_ns)
            setattr(exc, "cleanup", cleanup)
            raise
        self.startup_ms = (time.monotonic_ns() - begin) / 1e6

    def _exit_error(self, absolute_deadline_ns):
        try:
            code = self.process.wait(timeout=remaining_seconds(absolute_deadline_ns))
        except subprocess.TimeoutExpired:
            raise HardTimeout("EOF received but owned worker has not exited")
        evidence = []
        self.stderr.flush()
        for line in self.stderr_path.read_text(encoding="utf8", errors="replace").splitlines():
            try:
                record = _strict_json_loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(record, dict):
                evidence.append(record)
        raise WorkerExited(
            "Worker exited before a complete response",
            exit_code=code,
            evidence=evidence,
            partial_output=bytes(self.buffer).decode("utf8", "replace"),
        )

    def _take_line(self, absolute_deadline_ns):
        newline = self.buffer.find(b"\n")
        if newline < 0:
            return None
        line = bytes(self.buffer[:newline])
        del self.buffer[: newline + 1]
        remaining_seconds(absolute_deadline_ns)
        try:
            row = _strict_json_loads(line)
        except (ValueError, UnicodeDecodeError) as exc:
            raise WorkerProtocolError(
                "Malformed JSON response", partial_output=line.decode("utf8", "replace")
            ) from exc
        if not isinstance(row, dict):
            raise WorkerProtocolError("Response is not a JSON object")
        remaining_seconds(absolute_deadline_ns)
        return row

    def _read_response(self, absolute_deadline_ns):
        while True:
            row = self._take_line(absolute_deadline_ns)
            if row is not None:
                return row
            ready = self.selector.select(remaining_seconds(absolute_deadline_ns))
            if not ready:
                raise HardTimeout(
                    "Absolute deadline while reading worker response",
                    partial_output=bytes(self.buffer).decode("utf8", "replace"),
                )
            for key, mask in ready:
                if key.data != "read":
                    continue
                try:
                    chunk = os.read(self.process.stdout.fileno(), 262144)
                except BlockingIOError:
                    continue
                if not chunk:
                    self._exit_error(absolute_deadline_ns)
                self.buffer.extend(chunk)
                if len(self.buffer) > self.max_response_bytes:
                    raise WorkerProtocolError("Response exceeds frozen transport size limit")

    def request_until(self, payload, absolute_deadline_ns):
        """Send all bytes and receive one JSON line without resetting the deadline."""
        remaining_seconds(absolute_deadline_ns)
        if self.closed:
            raise WorkerProtocolError("Request sent to closed generation")
        if self.buffer:
            raise WorkerProtocolError(
                "Unsolicited output remained before next request",
                partial_output=bytes(self.buffer).decode("utf8", "replace"),
            )
        data = payload.encode("utf8") if isinstance(payload, str) else bytes(payload)
        remaining_seconds(absolute_deadline_ns)
        view = memoryview(data)
        self.selector.register(self.process.stdin, selectors.EVENT_WRITE, "write")
        try:
            while view:
                ready = self.selector.select(remaining_seconds(absolute_deadline_ns))
                if not ready:
                    raise HardTimeout("Absolute deadline while writing worker request")
                for key, mask in ready:
                    if key.data == "read":
                        try:
                            chunk = os.read(self.process.stdout.fileno(), 262144)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            self._exit_error(absolute_deadline_ns)
                        self.buffer.extend(chunk)
                        if len(self.buffer) > self.max_response_bytes:
                            raise WorkerProtocolError("Unexpected output exceeds transport limit")
                    elif key.data == "write":
                        try:
                            count = os.write(self.process.stdin.fileno(), view[:262144])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            self._exit_error(absolute_deadline_ns)
                        view = view[count:]
                remaining_seconds(absolute_deadline_ns)
        finally:
            try:
                self.selector.unregister(self.process.stdin)
            except (KeyError, ValueError):
                pass
        return self._read_response(absolute_deadline_ns)

    def terminate_and_reap(self, absolute_deadline_ns, *, force=True, grace_seconds=5.0):
        """Only cleanup is permitted in the grace period; no replacement starts here."""
        begin = time.monotonic_ns()
        if self.closed:
            return dict(
                reaped=self.process is None or self.process.poll() is not None,
                exit_code=None if self.process is None else self.process.returncode,
                cleanup_ms=0.0,
                cleanup_grace_ms=0.0,
                cleanup_failure=False,
                already_closed=True,
            )
        self.closed = True
        cleanup_deadline = begin + int(grace_seconds * 1e9)
        reaped = self.process is None
        try:
            if self.process is not None:
                if force and self.process.poll() is None:
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if self.process.stdin:
                    self.process.stdin.close()
                try:
                    available = max(
                        0.0,
                        (min(cleanup_deadline, absolute_deadline_ns) - time.monotonic_ns()) / 1e9,
                    )
                    self.process.wait(timeout=available)
                    reaped = True
                except subprocess.TimeoutExpired:
                    if self.process.poll() is None:
                        try:
                            os.killpg(self.process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    try:
                        self.process.wait(
                            timeout=max(0.0, (cleanup_deadline - time.monotonic_ns()) / 1e9)
                        )
                        reaped = True
                    except subprocess.TimeoutExpired:
                        reaped = False
        finally:
            self.selector.close()
            if self.process is not None and self.process.stdout:
                self.process.stdout.close()
            self.stderr.close()
        end = time.monotonic_ns()
        return dict(
            reaped=reaped,
            exit_code=None if self.process is None else self.process.returncode,
            cleanup_ms=(end - begin) / 1e6,
            cleanup_grace_ms=max(0, end - max(begin, absolute_deadline_ns)) / 1e6,
            cleanup_failure=not reaped,
            already_closed=False,
        )
