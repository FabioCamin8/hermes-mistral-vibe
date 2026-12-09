"""Minimal request/response helper for the local fake ACP subprocess."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


class ACPClient:
    def __init__(self, scenario: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "fake_acp", "--scenario", str(scenario)],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        self._next_id = 1
        self.notifications: list[dict[str, Any]] = []
        self._stdout_buffer = b""

    def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 1.0
    ) -> dict[str, Any]:
        if self.process.stdin is None or self.process.stdout is None:
            raise RuntimeError("ACP subprocess pipes are closed")
        request_id = self._next_id
        self._next_id += 1
        request: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        self.process.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        self.process.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self._stdout_buffer:
                line, self._stdout_buffer = self._stdout_buffer.split(b"\n", 1)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise TimeoutError(f"timed out waiting for {method}")
                chunk = os.read(self.process.stdout.fileno(), 4096)
                if not chunk:
                    raise EOFError(f"fake ACP exited while waiting for {method}")
                self._stdout_buffer += chunk
                continue
            message = json.loads(line)
            if "id" not in message:
                self.notifications.append(message)
            elif message["id"] == request_id:
                return message
            else:
                self.notifications.append(message)

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()

    def __enter__(self) -> ACPClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
