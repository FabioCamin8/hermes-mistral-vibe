"""Synchronous JSON-RPC client for ACP over newline-delimited stdio."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import CLIENT_INFO, SUPPORTED_AGENT_VERSIONS
from .runtime import kill_group, spawn

BILLABLE_METHODS = {"session/prompt"}
_EOF = object()


class AcpError(Exception):
    """An ACP transport or JSON-RPC error."""

    def __init__(self, code: int | None, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class AcpTimeout(AcpError):
    """An ACP request exceeded its deadline."""


class AcpClient:
    """One-request-at-a-time ACP stdio client."""

    def __init__(
        self,
        argv: list[str],
        *,
        env: dict[str, str],
        cwd: str,
        timeout: float = 60.0,
        allow_prompt: bool = False,
        client_capabilities: dict[str, Any] | None = None,
        fs_root: str | Path | None = None,
        permission_policy: str = "cancel",
        permission_hook: Callable[[dict[str, Any], list[Any]], str | None] | None = None,
    ) -> None:
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.timeout = timeout
        self.allow_prompt = allow_prompt
        self.client_capabilities = client_capabilities
        self.fs_root = Path(fs_root).resolve() if fs_root is not None else None
        if permission_policy not in {"cancel", "allow-once"}:
            raise ValueError("permission_policy must be cancel or allow-once")
        self.permission_policy = permission_policy
        self.permission_hook = permission_hook
        self.notifications: list[dict[str, Any]] = []
        self.notification_times: list[float] = []
        # Called with each notification as it arrives (streaming display); errors are ignored.
        self.on_notification: Callable[[dict[str, Any]], None] | None = None
        self.permission_requests = 0
        self.server_requests: list[dict[str, Any]] = []
        self.proc: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[object] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=200)
        self._stderr_lock = threading.Lock()
        self._next_id = 0
        self._closed = False
        # cancel() writes from another thread while request() owns the reader loop.
        self._write_lock = threading.Lock()

    def start(self) -> dict[str, Any]:
        """Spawn ACP and perform the non-billable initialize handshake."""
        if self.proc is not None:
            raise RuntimeError("ACP client already started")
        self.proc = spawn(self.argv, env=self.env, cwd=self.cwd)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        try:
            capabilities = self.client_capabilities
            if capabilities is None:
                capabilities = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
            result = self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": capabilities,
                    "clientInfo": CLIENT_INFO,
                },
            )
            self._check_agent_version(result)
            return result
        except Exception:
            self.close()
            raise

    @staticmethod
    def _check_agent_version(result: dict[str, Any]) -> None:
        """Refuse an agent outside the supported version window, fail-closed.

        A missing/malformed `agentInfo.version` is refused, not allowed: we
        cannot distinguish "old agent" from "not the agent we pinned".
        """
        agent_info = result.get("agentInfo")
        version = agent_info.get("version") if isinstance(agent_info, dict) else None
        if not isinstance(version, str) or version not in SUPPORTED_AGENT_VERSIONS:
            supported = ", ".join(sorted(SUPPORTED_AGENT_VERSIONS))
            # Fixed text: never echo the child's (arbitrary) version string.
            raise AcpError(None, f"unsupported ACP agent version; supported: {supported}")

    def _write(self, proc: subprocess.Popen[str], message: dict[str, Any]) -> None:
        if proc.stdin is None:
            raise AcpError(None, "ACP stdin closed")
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise AcpError(None, "ACP stdin closed") from exc

    def notify(self, method: str, params: dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no id, no reply). Safe from another thread."""
        if method in BILLABLE_METHODS:
            raise PermissionError("billable")
        proc = self.proc
        if proc is None or self._closed:
            raise RuntimeError("ACP client is not running")
        self._write(proc, {"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        """Send one request and return its object result."""
        if method in BILLABLE_METHODS and not self.allow_prompt:
            raise PermissionError("billable")
        proc = self.proc
        if proc is None or self._closed or proc.stdin is None:
            raise RuntimeError("ACP client is not running")

        self._next_id += 1
        request_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        self._write(proc, payload)

        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise AcpTimeout(None, f"timed out waiting for {method}")
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty:
                self.close()
                raise AcpTimeout(None, f"timed out waiting for {method}") from None

            if message is _EOF:
                raise AcpError(None, "ACP stdout closed")
            if isinstance(message, AcpError):
                raise message
            if not isinstance(message, dict):
                raise AcpError(None, "ACP sent a non-object message")

            server_method = message.get("method")
            if isinstance(server_method, str) and "id" in message:
                self._answer_server_request(message)
                continue
            if isinstance(server_method, str):
                self.notifications.append(message)
                self.notification_times.append(time.monotonic())
                hook = self.on_notification
                if hook is not None:
                    try:
                        hook(message)
                    except Exception:  # a display consumer must never break the turn
                        pass
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                if not isinstance(error, dict):
                    raise AcpError(None, "malformed ACP error response", error)
                code = error.get("code")
                if isinstance(code, bool) or not isinstance(code, int):
                    code = None
                error_message = error.get("message")
                if not isinstance(error_message, str):
                    error_message = "ACP request failed"
                raise AcpError(code, error_message, error.get("data"))
            result = message.get("result")
            if not isinstance(result, dict):
                raise AcpError(None, "ACP result was not an object", result)
            return result

    def new_session(self, cwd: str, mcp_servers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return self.request("session/new", {"cwd": cwd, "mcpServers": mcp_servers or []})

    def set_config(self, session_id: str, config_id: str, value: object) -> dict[str, Any]:
        return self.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
        )

    def close_session(self, session_id: str) -> dict[str, Any]:
        return self.request("session/close", {"sessionId": session_id})

    def identity(self, session_id: str) -> dict[str, Any]:
        return self.request("_identity/read", {"sessionId": session_id})

    def account(self, session_id: str) -> dict[str, Any]:
        return self.request("_account/read", {"sessionId": session_id})

    def auth_status(self) -> dict[str, Any]:
        return self.request("_auth/status", {})

    def enable_prompt(self) -> None:
        """Allow `session/prompt` (billable) from now on; callers gate this."""
        self.allow_prompt = True

    def stderr_tail(self) -> list[str]:
        with self._stderr_lock:
            return list(self._stderr)

    def close(self) -> None:
        proc = self.proc
        if proc is None or self._closed:
            return
        self._closed = True
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        kill_group(proc)

    def __enter__(self) -> AcpClient:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                if not line.strip():
                    continue
                try:
                    self._messages.put(json.loads(line))
                except json.JSONDecodeError:
                    self._messages.put(AcpError(-32700, "invalid JSON from ACP server"))
        finally:
            self._messages.put(_EOF)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for line in self.proc.stderr:
            with self._stderr_lock:
                self._stderr.append(line.rstrip("\r\n"))

    def _answer_server_request(self, message: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        method = message.get("method")
        params = message.get("params")
        self.server_requests.append(
            {"method": method, "params": self._sanitize_params(params if isinstance(params, dict) else {})}
        )
        if method == "session/request_permission":
            self.permission_requests += 1
            outcome: dict[str, Any] = {"outcome": "cancelled"}
            options = params.get("options", []) if isinstance(params, dict) else []
            # Structured hook is authoritative when present: a returned
            # optionId present in `options` wins; None (refusal, incl. policy
            # error) is a definitive cancel and never falls through to the
            # legacy wholesale policy.
            if self.permission_hook is not None and isinstance(options, list):
                chosen = self.permission_hook(params if isinstance(params, dict) else {}, options)
                if isinstance(chosen, str) and any(
                    isinstance(item, dict) and item.get("optionId") == chosen for item in options
                ):
                    outcome = {"outcome": "selected", "optionId": chosen}
            elif (
                self.permission_policy == "allow-once"
                and isinstance(options, list)
            ):
                choice = next(
                    (item for item in options if isinstance(item, dict) and item.get("kind") == "allow_once"),
                    None,
                )
                if choice is not None and isinstance(choice.get("optionId"), str):
                    outcome = {"outcome": "selected", "optionId": choice["optionId"]}
            response = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
        elif method == "fs/read_text_file" and self._capability_enabled("fs", "readTextFile"):
            response = self._filesystem_response(message, method, params)
        elif method == "fs/write_text_file" and self._capability_enabled("fs", "writeTextFile"):
            response = self._filesystem_response(message, method, params)
        elif (
            isinstance(method, str)
            and method.startswith("terminal/")
            and self._capability_enabled("terminal")
        ):
            response = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32000, "message": "denied by client"},
            }
        else:
            response = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": "Method not found"},
            }
        self._write(self.proc, response)

    def _capability_enabled(self, capability: str, feature: str | None = None) -> bool:
        capabilities = self.client_capabilities or {}
        value = capabilities.get(capability, False)
        return bool(value.get(feature, False)) if feature and isinstance(value, dict) else bool(value)

    def _safe_path(self, value: object) -> Path:
        target = self._resolved_path(value)
        assert self.fs_root is not None
        if target == self.fs_root or self.fs_root not in target.parents:
            raise PermissionError("path outside client filesystem root")
        return target

    def _resolved_path(self, value: object) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError("path must be a non-empty string")
        if self.fs_root is None:
            raise ValueError("filesystem capability has no root")
        path = Path(value)
        try:
            return (path if path.is_absolute() else self.fs_root / path).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError("invalid filesystem path") from exc

    def _filesystem_response(self, message: dict[str, Any], method: str, params: object) -> dict[str, Any]:
        try:
            if not isinstance(params, dict):
                raise ValueError("params must be an object")
            path = self._safe_path(params.get("path"))
            if method == "fs/read_text_file":
                lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
                line = params.get("line")
                limit = params.get("limit")
                if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
                    raise ValueError("line must be a positive integer")
                if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
                    raise ValueError("limit must be a non-negative integer")
                if line is not None:
                    lines = lines[line - 1 :]
                if limit is not None:
                    lines = lines[:limit]
                result = {"content": "".join(lines)}
            else:
                content = params.get("content")
                if not isinstance(content, str):
                    raise ValueError("content must be a string")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                result = {}
        except PermissionError as exc:
            error = {"code": -32602, "message": str(exc)}
        except (OSError, UnicodeError) as exc:
            error = {"code": -32000, "message": str(exc)}
        except ValueError as exc:
            error = {"code": -32602, "message": str(exc)}
        else:
            return {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return {"jsonrpc": "2.0", "id": message["id"], "error": error}

    def _sanitize_params(self, params: dict[str, Any]) -> dict[str, Any]:
        def clean(value: Any, key: str = "") -> Any:
            if key.lower() in {"content", "file_content", "filecontents"}:
                return "<redacted>"
            if key.lower() in {"path", "cwd", "directory", "workingdirectory"}:
                try:
                    target = self._resolved_path(value)
                except (PermissionError, ValueError):
                    return "<outside-root>"
                assert self.fs_root is not None
                try:
                    return target.relative_to(self.fs_root).as_posix() or "."
                except ValueError:
                    return "<outside-root>"
            if isinstance(value, dict):
                return {str(child_key): clean(child, str(child_key)) for child_key, child in value.items()}
            if isinstance(value, list):
                return [clean(child) for child in value]
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            return str(value)

        return clean(params)
