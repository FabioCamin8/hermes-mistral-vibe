"""Offline stdio fake for the Vibe ACP 3.2.1 wire contract."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any


def load_scenario(path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValueError(f"cannot read scenario: {exc}") from exc
    if not lines:
        raise ValueError("scenario is empty")
    for line_number, line in enumerate(lines, start=1):
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {line_number}: invalid JSON: {exc.msg}") from exc
        if not isinstance(item, dict):
            raise ValueError(f"line {line_number}: expected an object")
        kind = item.get("kind")
        if line_number == 1:
            if (
                kind != "meta"
                or not isinstance(item.get("name"), str)
                or not isinstance(item.get("description"), str)
            ):
                raise ValueError("line 1: expected meta with name and description")
            entries.append(item)
            continue
        if kind not in {"respond", "hang", "crash"}:
            raise ValueError(f"line {line_number}: unknown kind {kind!r}")
        if not isinstance(item.get("method"), str) or not item["method"]:
            raise ValueError(f"line {line_number}: method must be a non-empty string")
        if kind == "respond":
            if ("result" in item) == ("error" in item):
                raise ValueError(f"line {line_number}: respond needs exactly one of result or error")
            if "error" in item and (
                not isinstance(item["error"], dict)
                or isinstance(item["error"].get("code"), bool)
                or not isinstance(item["error"].get("code"), int)
                or not isinstance(item["error"].get("message"), str)
            ):
                raise ValueError(f"line {line_number}: error needs integer code and string message")
            notify = item.get("notify", [])
            if not isinstance(notify, list) or not all(isinstance(value, dict) for value in notify):
                raise ValueError(f"line {line_number}: notify must be a list of objects")
            wait_for = item.get("wait_for", [])
            if not isinstance(wait_for, list) or not all(
                isinstance(value, (str, int)) and not isinstance(value, bool) for value in wait_for
            ):
                raise ValueError(f"line {line_number}: wait_for must be a list of request ids")
        if kind == "crash" and (
            isinstance(item.get("exit_code", 1), bool) or not isinstance(item.get("exit_code", 1), int)
        ):
            raise ValueError(f"line {line_number}: exit_code must be an integer")
        times = item.get("times")
        if times is not None and (isinstance(times, bool) or not isinstance(times, int) or times < 1):
            raise ValueError(f"line {line_number}: times must be a positive integer")
        delay = item.get("delay_s", 0)
        invalid_delay = isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0
        if not invalid_delay:
            try:
                invalid_delay = not math.isfinite(float(delay))
            except OverflowError:
                invalid_delay = True
        if invalid_delay:
            raise ValueError(f"line {line_number}: delay_s must be a finite non-negative number")
        entries.append(item)
    return entries


def _default(method: str, params: dict[str, Any]) -> tuple[bool, Any]:
    if method == "initialize":
        return True, {
            "protocolVersion": 1,
            "agentInfo": {
                "name": "@mistralai/mistral-vibe",
                "title": "Mistral Vibe",
                "version": "3.2.1",
            },
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
                "sessionCapabilities": {"list": True, "delete": True, "fork": True, "close": True},
            },
            "authMethods": [{"id": "browser-auth", "name": "Browser authentication"}],
        }
    if method == "session/new":
        return True, {
            "sessionId": "fake-1",
            "configOptions": [
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": "mistral-small-latest",
                    "options": [
                        {"value": "mistral-small-latest", "name": "Mistral Small"},
                        {"value": "mistral-large-latest", "name": "Mistral Large"},
                    ],
                }
            ],
        }
    if method == "session/close":
        return True, {}
    if method == "session/set_config_option":
        return True, {"configOptions": [{"id": params.get("configId"), "currentValue": params.get("value")}]}
    if method == "session/prompt":
        return False, {"code": -32000, "message": "fake_acp: prompts not scripted"}
    return False, {"code": -32601, "message": f"Method not found: {method}"}


def _response(request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is None:
        response["result"] = result
    else:
        response["error"] = error
    return response


def _write(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log_response(request: dict[str, Any]) -> None:
    path = os.environ.get("FAKE_ACP_RESPONSES_LOG")
    if not path:
        return
    record = {"id": request.get("id")}
    if "result" in request:
        record["result"] = request["result"]
    if "error" in request:
        record["error"] = request["error"]
    with open(path, "a", encoding="utf-8") as log:
        log.write(json.dumps(record, separators=(",", ":")) + "\n")


def run(entries: list[dict[str, Any]]) -> None:
    used: dict[int, int] = {}
    lines = iter(sys.stdin)
    for line in lines:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            _write(_response(None, error={"code": -32700, "message": "Parse error"}))
            continue
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            request_id = request.get("id") if isinstance(request, dict) else None
            _write(_response(request_id, error={"code": -32600, "message": "Invalid Request"}))
            continue
        if not isinstance(request.get("method"), str):
            if "method" not in request and "id" in request:
                # A response to a server-initiated request we emitted (e.g. a
                # permission answer): record it and keep serving.
                _log_response(request)
                continue
            _write(_response(request.get("id"), error={"code": -32600, "message": "Invalid Request"}))
            continue
        request_id = request.get("id")
        if "id" not in request:
            continue
        method = request["method"]
        log_path = os.environ.get("FAKE_ACP_LOG")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as log:
                log.write(method + "\n")
        params_log = os.environ.get("FAKE_ACP_PARAMS_LOG")
        if params_log:
            with open(params_log, "a", encoding="utf-8") as log:
                log.write(json.dumps({"method": method, "params": request.get("params", {})}) + "\n")
        selected: tuple[int, dict[str, Any]] | None = None
        for index in range(1, len(entries)):
            entry = entries[index]
            if entry["method"] != method:
                continue
            times = entry.get("times")
            if times is None or used.get(index, 0) < times:
                selected = (index, entry)
                break
        if selected is None:
            params = request.get("params", {})
            ok, value = _default(method, params if isinstance(params, dict) else {})
            _write(_response(request_id, result=value) if ok else _response(request_id, error=value))
            continue

        index, entry = selected
        used[index] = used.get(index, 0) + 1
        time.sleep(entry.get("delay_s", 0))
        if entry["kind"] == "hang":
            continue
        if entry["kind"] == "crash":
            os._exit(entry.get("exit_code", 1))
        for notification in entry.get("notify", []):
            _write(notification)
        # Optionally wait for the client to ANSWER server-initiated requests
        # emitted above (e.g. session/request_permission) before responding:
        # consumes response lines from the same stdin iterator and records
        # them to FAKE_ACP_RESPONSES_LOG for assertions.
        for wanted_id in entry.get("wait_for", []):
            for extra in lines:
                try:
                    extra_request = json.loads(extra)
                except json.JSONDecodeError:
                    continue
                if isinstance(extra_request, dict) and extra_request.get("id") == wanted_id:
                    _log_response(extra_request)
                    break
        if entry.get("until_cancel"):
            # A long turn: answer only once the client sends the session/cancel notification.
            for extra in lines:
                try:
                    extra_request = json.loads(extra)
                except json.JSONDecodeError:
                    continue
                if isinstance(extra_request, dict) and extra_request.get("method") == "session/cancel":
                    if log_path:
                        with open(log_path, "a", encoding="utf-8") as log:
                            log.write("session/cancel\n")
                    break
        if "error" in entry:
            _write(_response(request_id, error=entry["error"]))
        else:
            _write(_response(request_id, result=entry.get("result")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", required=True, type=Path)
    args = parser.parse_args()
    try:
        entries = load_scenario(args.scenario)
    except ValueError as exc:
        print(f"fake_acp: {exc}", file=sys.stderr)
        return 2
    run(entries)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
