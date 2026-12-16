"""Dev driver kept under tests/drivers/ (moved from phase0/ at repo cleanup)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hermes_plugin" / "mistral_vibe_min"))

from vibe_core.acp import AcpClient, AcpError, AcpTimeout  # noqa: E402
from vibe_core.gate import AccountGate, GateRefused, load_fingerprint, save_fingerprint  # noqa: E402
from vibe_core.runtime import scrub_env  # noqa: E402


def _config_value(result: dict[str, Any], config_id: str) -> Any:
    options = result.get("configOptions")
    if isinstance(options, list):
        for option in options:
            if isinstance(option, dict) and option.get("id") == config_id:
                return option.get("currentValue")
    return None


def _gate_json(decision: Any) -> dict[str, Any]:
    return {
        "allow": decision.allow,
        "reason": decision.reason,
        "payg_state": decision.payg_state,
        "usage_percentage": decision.usage_percentage,
    }


def _prompt_updates(
    notifications: list[dict[str, Any]],
) -> tuple[str, int, dict[str, Any] | None, list[dict[str, Any]]]:
    text: list[str] = []
    tool_calls = 0
    usage_update = None
    tool_names = []
    for notification in notifications:
        params = notification.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            continue
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            chunk = content.get("text") if isinstance(content, dict) else update.get("text")
            if isinstance(chunk, str):
                text.append(chunk)
        elif kind == "tool_call":
            tool_calls += 1
            names = {key: update[key] for key in ("title", "kind") if isinstance(update.get(key), str)}
            raw_input = update.get("rawInput")
            if isinstance(raw_input, dict) and isinstance(raw_input.get("name"), str):
                names["name"] = raw_input["name"]
            tool_names.append(names)
        elif kind == "usage_update":
            usage_update = {key: update[key] for key in ("used", "size", "cost", "_meta") if key in update}
    return "".join(text), tool_calls, usage_update, tool_names


def _mcp_server(value: str) -> dict[str, Any]:
    server = json.loads(value)
    if (
        not isinstance(server, dict)
        or not isinstance(server.get("name"), str)
        or not isinstance(server.get("command"), str)
        or not isinstance(server.get("args"), list)
        or not all(isinstance(item, str) for item in server["args"])
        or not isinstance(server.get("env"), list)
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("value"), str)
            for item in server["env"]
        )
    ):
        raise ValueError("MCP server must have name, command, string args, and name/value env entries")
    return server


def _emit(value: dict[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--acp-cmd", required=True, help="ACP command and arguments")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--model", default="deepseek-v4-1-flash-1017")
    parser.add_argument("--thinking", default="low")
    parser.add_argument("--agent")
    parser.add_argument("--client-fs", action="store_true")
    parser.add_argument("--client-terminal", action="store_true")
    parser.add_argument("--permission", choices=("cancel", "allow-once"), default="cancel")
    parser.add_argument("--mcp-server", action="append", default=[], metavar="JSON")
    parser.add_argument("--billable", action="store_true")
    parser.add_argument(
        "--fingerprint-file",
        help="Persist the account fingerprint here (0600) and refuse on change; "
        "without it the binding is in-memory only for this run",
    )
    parser.add_argument(
        "--vibe-home",
        help="Explicit VIBE_HOME for the child (default: ambient ~/.vibe, "
        "Phase 0 behaviour; shipped profiles must pass a private home)",
    )
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args(argv)

    if args.prompt.startswith("/") or re.search(r"\$[A-Za-z]", args.prompt):
        _emit({"error": "invalid_prompt"})
        return 2
    if args.billable and os.environ.get("HMV_OK_BILLABLE") != "yes":
        _emit({"error": "billable_latch_required"})
        return 3

    try:
        mcp_servers = [_mcp_server(value) for value in args.mcp_server]
    except (json.JSONDecodeError, ValueError):
        _emit({"error": "invalid_mcp_server"})
        return 2

    stored_fingerprint: str | None = None
    if args.fingerprint_file:
        try:
            stored_fingerprint = load_fingerprint(args.fingerprint_file)
        except ValueError:
            _emit({"error": "fingerprint_file_invalid"})
            return 2
        except OSError:
            _emit({"error": "fingerprint_file_unreadable"})
            return 1

    try:
        command = shlex.split(args.acp_cmd)
        if not command:
            _emit({"error": "empty_acp_command"})
            return 1
        # vibe 3.2.1 sets then pops this var around its GitPython import: pre-set it to avoid a KeyError race.
        git_exe = os.environ.get("GIT_PYTHON_GIT_EXECUTABLE", "/usr/bin/git")
        env = scrub_env(
            os.environ, vibe_home=args.vibe_home, extra={"GIT_PYTHON_GIT_EXECUTABLE": git_exe}
        )
        client_args = {
            "env": env,
            "cwd": str(Path(__file__).resolve().parents[2]),
            "timeout": args.timeout,
            "client_capabilities": {
                "fs": {"readTextFile": args.client_fs, "writeTextFile": args.client_fs},
                "terminal": args.client_terminal,
            },
            "fs_root": args.workdir if args.client_fs else None,
            "permission_policy": args.permission,
        }
        if args.billable:
            client = AcpClient(command, allow_prompt=True, **client_args)
        else:
            client = AcpClient(command, **client_args)
    except (OSError, ValueError) as exc:
        _emit({"error": f"{type(exc).__name__}: None"})
        return 1

    started = time.monotonic()
    session_id = None
    failure: Exception | None = None
    exit_code = 0
    output: dict[str, Any] = {}
    try:
        client.start()
        created = client.new_session(args.workdir, mcp_servers)
        session_id = created.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpError(None, "session/new returned no session id")

        model_echo = client.set_config(session_id, "model", args.model)
        thinking_echo = client.set_config(session_id, "thinking", args.thinking)
        agent_echo = client.set_config(session_id, "agent", args.agent) if args.agent else None
        if (
            _config_value(model_echo, "model") != args.model
            or _config_value(thinking_echo, "thinking") != args.thinking
            or (args.agent and _config_value(agent_echo, "agent") != args.agent)
        ):
            exit_code = 6
            output = {"error": "config_echo_mismatch", "model": args.model, "thinking": args.thinking}
            if args.agent:
                output["agent"] = args.agent
        else:
            read_failures: list[Exception] = []

            def reader() -> tuple[dict[str, Any], dict[str, Any]]:
                try:
                    return client.identity(session_id), client.account(session_id)
                except Exception as exc:
                    read_failures.append(exc)
                    raise

            gate = AccountGate(reader, stored_fingerprint=stored_fingerprint)
            decision = gate.check()
            if read_failures:
                # AccountGate turns a reader failure into a "stale" refusal; this driver
                # keeps its pre-gate transport failures (timeout -> 124, AcpError -> 1).
                raise read_failures[0]
            prompt_params = {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": args.prompt}],
            }
            output = {
                "model": args.model,
                "thinking": args.thinking,
                "mode": "ask",
                "gate": _gate_json(decision),
                "fingerprint_persistence": "enabled" if args.fingerprint_file else "disabled",
                "stop_reason": None,
                "usage": None,
                "usage_update": None,
                "text": "",
                "tool_calls": 0,
                "tool_names": [],
                "permission_requests": 0,
                "elapsed_s": 0,
                "first_update_s": None,
                "server_requests": client.server_requests,
            }
            if (
                decision.allow
                and stored_fingerprint is None
                and decision.fingerprint is not None
                and args.fingerprint_file
            ):
                try:
                    save_fingerprint(args.fingerprint_file, decision.fingerprint)
                except (OSError, ValueError):
                    _emit({"error": "fingerprint_file_unwritable"})
                    return 1
            if not decision.allow:
                exit_code = 7
            else:
                mode_echo = client.set_config(session_id, "mode", "ask")
                if _config_value(mode_echo, "mode") != "ask":
                    exit_code = 6
                    output["error"] = "config_echo_mismatch"
                elif not args.billable:
                    output["would_send"] = {
                        "method": "session/prompt",
                        "params": {"prompt": prompt_params["prompt"]},
                    }
                    exit_code = 3
                else:
                    try:
                        with gate.turn():
                            notification_start = len(client.notifications)
                            prompt_started = time.monotonic()
                            result = client.request("session/prompt", prompt_params)
                            updates = client.notifications[notification_start:]
                            text, tool_calls, usage_update, tool_names = _prompt_updates(updates)
                            first_update = next(
                                (
                                    client.notification_times[index]
                                    for index, notification in enumerate(
                                        client.notifications[notification_start:],
                                        start=notification_start,
                                    )
                                    if notification.get("method") == "session/update"
                                ),
                                None,
                            )
                            usage = result.get("usage")
                            output.update(
                                stop_reason=result.get("stopReason"),
                                usage=usage if isinstance(usage, dict) else None,
                                usage_update=usage_update,
                                text=text,
                                tool_calls=tool_calls,
                                tool_names=tool_names,
                                permission_requests=client.permission_requests,
                                first_update_s=(
                                    round(first_update - prompt_started, 3) if first_update else None
                                ),
                                server_requests=client.server_requests,
                            )
                    except GateRefused as refused:
                        exit_code = 7
                        output["gate"] = _gate_json(refused.decision)
    except AcpTimeout as exc:
        failure = exc
    except AcpError as exc:
        failure = exc
    except (OSError, ValueError) as exc:
        failure = exc
    finally:
        if session_id and not client._closed:
            try:
                client.close_session(session_id)
            except Exception as exc:
                if failure is None:
                    failure = exc
        try:
            client.close()
        except Exception as exc:
            if failure is None:
                failure = exc

    if failure is not None:
        if isinstance(failure, AcpTimeout):
            _emit({"error": "timeout"})
            return 124
        if isinstance(failure, AcpError):
            _emit({"error": f"AcpError: {failure.code}"})
            return 1
        _emit({"error": f"{type(failure).__name__}: None"})
        return 1

    if output and "elapsed_s" in output:
        output["elapsed_s"] = round(time.monotonic() - started, 3)
    _emit(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
