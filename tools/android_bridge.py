"""ADB transport for an opted-in development player's private command channel."""

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid


class AndroidBridgeError(RuntimeError):
    pass


class AndroidEventStream:
    """Receive structured, package-scoped events without polling ADB for files."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.process = None
        self.events = queue.Queue(maxsize=1024)
        self.pending = []
        self.reader = None
        self.overflow = threading.Event()

    def __enter__(self):
        try:
            self.process = subprocess.Popen(
                self.bridge.prefix + ["logcat", "-T", "1000", "-v", "raw",
                                      "-s", "UnityAgentBridge:I", "*:S"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
        except OSError as exc:
            raise AndroidBridgeError("Could not start the Android event stream") from exc
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def __exit__(self, *_):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
            if self.reader is not None:
                self.reader.join(timeout=3)
            self.process.stdout.close()

    def _read(self):
        for line in self.process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (not isinstance(event, dict) or event.get("protocol") != 1 or
                    event.get("package") != self.bridge.package or
                    event.get("channel") != self.bridge.channel or
                    not isinstance(event.get("session"), str) or not event["session"] or
                    type(event.get("sequence")) is not int or event["sequence"] < 1 or
                    event.get("type") not in ("state", "step", "response")):
                continue
            try:
                self.events.put_nowait(event)
            except queue.Full:
                self.overflow.set()

    def wait_for(self, predicate, timeout):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid event timeout")
        deadline = time.monotonic() + timeout
        while True:
            if self.overflow.is_set():
                raise AndroidBridgeError("Android event stream overflowed")
            for index, event in enumerate(self.pending):
                if predicate(event):
                    return self.pending.pop(index)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AndroidBridgeError("Timed out waiting for Android player event")
            try:
                event = self.events.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self.process.poll() is not None:
                    raise AndroidBridgeError("Android event stream stopped")
                continue
            if predicate(event):
                return event
            self.pending.append(event)
            if len(self.pending) > 1024:
                raise AndroidBridgeError("Android event backlog exceeded its limit")


class AndroidBridge:
    def __init__(self, adb, serial, package, channel="agentbridge"):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package):
            raise ValueError("Invalid Android package identifier")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", channel):
            raise ValueError("Invalid Android bridge channel")
        self.prefix = [adb, "-s", serial]
        self.serial = serial
        self.package = package
        self.channel = channel
        self.directory = f"files/{channel}"

    def events(self):
        """Subscribe before sending commands or starting the player."""
        return AndroidEventStream(self)

    @contextmanager
    def reserve(self):
        """Keep one same-host runner on a device for a complete route."""
        lock_name = hashlib.sha256(self.serial.encode("utf-8")).hexdigest()[:20]
        lock_path = Path(tempfile.gettempdir()) / f"unity-agent-bridge-{lock_name}.lock"
        with lock_path.open("a+b") as lock:
            lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise AndroidBridgeError(f"Device {self.serial} is reserved by another bridge runner") from exc
            yield

    def private(self, command, *, data=None, optional=False):
        args = self.prefix + ["shell", "-T", f"run-as {self.package} sh -c '{command}'"]
        try:
            result = subprocess.run(args, input=data, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AndroidBridgeError("ADB private channel is unavailable") from exc
        if result.returncode and not optional:
            raise AndroidBridgeError("ADB private channel failed; check device authorization and package")
        return result

    def enable(self):
        self.private(f"mkdir -p {self.directory} && touch {self.directory}/enabled")

    def send(self, action, fields=None, timeout=60, event_stream=None):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", action):
            raise ValueError("Invalid action name")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid timeout")
        if fields is not None and (not isinstance(fields, dict) or {"id", "action"} & fields.keys()):
            raise ValueError("Payload must be an object and cannot set id or action")

        stamp = uuid.uuid4().hex
        body = {"id": stamp, "action": action, **(fields or {})}
        body = json.dumps(body, allow_nan=False).encode("utf-8")
        if len(body) > 65536:
            raise ValueError("Player request exceeds 64 KiB")

        stage = f"{self.directory}/{stamp}.tmp"
        request = f"{self.directory}/command.json"
        response = f"{self.directory}/{stamp}.json"
        lock = f"{self.directory}/publish.lock"
        # Serialize the host-side existence check and rename. Android run-as
        # can rename app-private files, but SELinux may forbid hard links.
        sent = self.private(
            f"umask 077; trap \"rm -f {stage}\" EXIT; cat > {stage} && mkdir {lock} || exit 1; "
            f"trap \"rm -f {stage}; rmdir {lock}\" EXIT; "
            f"test ! -e {request} && mv {stage} {request}", data=body, optional=True)
        if sent.returncode:
            raise AndroidBridgeError("Could not queue player request; check the channel or another runner")

        deadline = time.monotonic() + timeout
        pause = 0.1
        try:
            if event_stream is not None:
                event_stream.wait_for(lambda event: event.get("type") == "response" and
                                      event.get("id") == stamp, max(deadline - time.monotonic(), 0.001))
            while time.monotonic() < deadline:
                output = self.private(f"cat {response}", optional=True)
                if output.returncode == 0:
                    try:
                        result = json.loads(output.stdout)
                    except ValueError as exc:
                        raise AndroidBridgeError("Invalid JSON in player response") from exc
                    if (not isinstance(result, dict) or result.get("id") != stamp
                            or result.get("action") != action or type(result.get("ok")) is not bool):
                        raise AndroidBridgeError("Unexpected player response")
                    return result
                if event_stream is not None:
                    raise AndroidBridgeError("Player signaled a response but its result is unavailable")
                time.sleep(pause)
                pause = min(pause * 2, 0.5)
            raise AndroidBridgeError(f"No response for {action}; check the running development player")
        finally:
            # Remove a pending request only when it belongs to this caller.
            try:
                self.private(f"rm -f {response}; mkdir {lock} 2>/dev/null || exit 0; "
                             f"trap \"rmdir {lock}\" EXIT; "
                             f"if grep -q {stamp} {request} 2>/dev/null; then rm -f {request}; fi",
                             optional=True)
            except AndroidBridgeError:
                pass
