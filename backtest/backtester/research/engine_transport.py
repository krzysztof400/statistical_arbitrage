"""Synchronous barrier transport for the offline C++ engine."""

from collections import Counter
import json
import os
import select
import subprocess
import tempfile
import time

from ..data.parser import checked_integer
from ..data.serialization import canonical

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 16_000_000


class EngineProtocolError(RuntimeError):
    pass


class EngineProcess:
    def __init__(self, binary, config, *, timeout=10.0):
        self.binary, self.config, self.timeout = binary, config, timeout
        self.barrier = self.command_fence = 0
        self.fences = Counter()
        self.pending = bytearray()

    def __enter__(self):
        self.stderr = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                [self.binary, "--replay", "--config", self.config],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
            )
        except BaseException:
            self.stderr.close()
            raise
        os.set_blocking(self.process.stdin.fileno(), False)
        return self

    def __exit__(self, *_):
        try:
            if self.process.poll() is None:
                self.process.kill()
            self.process.communicate()
        finally:
            self.stderr.close()

    def exchange(self, channel, time_ns, event):
        checked_integer(time_ns, label="engine virtual time")
        self.barrier += 1
        self.fences[channel] += 1
        request = {"version": PROTOCOL_VERSION, "barrier": self.barrier, "channel": channel,
                   "sequence": self.fences[channel], "time_ns": time_ns, "event": event}
        deadline = time.monotonic() + self.timeout
        try:
            response = self._round_trip(canonical(request), deadline)
            keys = ("version", "barrier", "channel", "sequence")
            if not isinstance(response, dict) or any(response.get(key) != request[key] for key in keys):
                raise ValueError("incoming fence mismatch")
            commands = response["commands"]
            if not isinstance(commands, list):
                raise ValueError("invalid command batch")
            for command in commands:
                self.command_fence += 1
                if command["sequence"] != self.command_fence:
                    raise ValueError("outgoing command sequence mismatch")
            if response["command_fence"] != self.command_fence:
                raise ValueError("outgoing command fence mismatch")
            return response
        except (OSError, ValueError, KeyError, TypeError) as exc:
            detail = os.pread(self.stderr.fileno(), 4096, 0).decode(errors="replace").strip()
            message = f"engine barrier {self.barrier} ({channel}, {time_ns} ns): {exc}"
            raise EngineProtocolError(f"{message}: {detail}" if detail else message) from exc

    def _round_trip(self, request, deadline):
        if len(request) > MAX_FRAME_BYTES:
            raise ValueError("request exceeds frame budget")
        incoming, outgoing = self.process.stdout.fileno(), self.process.stdin.fileno()
        remaining = memoryview(request)
        while remaining:
            if not select.select([], [outgoing], [], max(0, deadline - time.monotonic()))[1]:
                raise TimeoutError("engine request timed out")
            remaining = remaining[os.write(outgoing, remaining):]
        while b"\n" not in self.pending:
            if not select.select([incoming], [], [], max(0, deadline - time.monotonic()))[0]:
                raise TimeoutError("engine response timed out")
            chunk = os.read(incoming, 65536)
            if not chunk:
                raise ValueError("engine exited before acknowledging the barrier")
            self.pending.extend(chunk)
            if len(self.pending) > MAX_FRAME_BYTES:
                raise ValueError("response exceeds frame budget")
        line, _, self.pending = self.pending.partition(b"\n")
        return json.loads(line)

    def finish(self):
        try:
            status = self.process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise EngineProtocolError("engine did not exit after stop") from exc
        if status:
            raise EngineProtocolError(f"engine exited with status {status}")
