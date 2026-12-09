import os
import sys

import pytest

from vibe_core.acp import AcpClient, AcpError, AcpTimeout

_STUB = r"""import json, sys, time
mode = sys.argv[1]
def send(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if mode == "hang" and method == "test/hang":
        time.sleep(120)
        continue
    if mode == "crash" and method == "test/crash":
        sys.exit(23)
    if method == "initialize":
        if mode == "no_agent_info":
            result = {"clientCapabilities": request["params"]["clientCapabilities"]}
        elif mode == "no_version":
            result = {
                "agentInfo": {"name": "stub"},
                "clientCapabilities": request["params"]["clientCapabilities"],
            }
        elif mode == "bad_version":
            result = {
                "agentInfo": {"name": "stub", "version": "0.0.0"},
                "clientCapabilities": request["params"]["clientCapabilities"],
            }
        else:
            result = {
                "agentInfo": {"name": "stub", "version": "3.2.1"},
                "clientCapabilities": request["params"]["clientCapabilities"],
            }
    elif method == "_auth/status":
        result = {"authState": "authenticated"}
    elif method == "session/new":
        result = {"sessionId": "stub-session"}
    elif method == "_identity/read":
        result = {"id": "private-id", "email": "person@example.invalid"}
    elif method == "_account/read":
        result = {"status": "ready"}
    elif method in ("session/set_config_option", "session/close"):
        result = {}
    elif method == "test/error":
        send(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32017, "message": "stub error", "data": {"hint": "test"}},
            }
        )
        continue
    elif method == "test/notification":
        if mode == "notification":
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {"sessionId": "stub-session"},
                }
            )
        result = {"ok": True}
    elif method == "test/server_request":
        if mode == "server_request":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": "server-1",
                    "method": "fs/readTextFile",
                    "params": {},
                }
            )
            reply = json.loads(sys.stdin.readline())
            result = {"serverReply": reply}
        else:
            result = {}
    elif method in ("test/fs_read", "test/fs_write", "test/fs_escape", "test/fs_symlink", "test/terminal"):
        request_method = {
            "test/fs_read": "fs/read_text_file",
            "test/fs_write": "fs/write_text_file",
            "test/fs_escape": "fs/read_text_file",
            "test/fs_symlink": "fs/read_text_file",
            "test/terminal": "terminal/create",
        }[method]
        params = {"path": "notes.txt"}
        if method == "test/fs_write":
            params["path"] = "new/result.txt"
            params["content"] = "secret file contents"
        elif method == "test/fs_escape":
            params["path"] = "../outside.txt"
        elif method == "test/fs_symlink":
            params["path"] = "escape/secret.txt"
        send({"jsonrpc": "2.0", "id": "server-fs", "method": request_method, "params": params})
        result = {"serverReply": json.loads(sys.stdin.readline())}
    elif method == "test/permission":
        send({"jsonrpc": "2.0", "id": "permission-1", "method": "session/request_permission", "params": {
            "options": [
                {"optionId": "always", "kind": "allow_always"},
                {"optionId": "once", "kind": "allow_once"},
            ]
        }})
        reply = json.loads(sys.stdin.readline())
        result = {"permissionReply": reply}
    else:
        result = {}
    send({"jsonrpc": "2.0", "id": request["id"], "result": result})
"""


def _client(tmp_path, mode="normal", timeout=2.0, **kwargs):
    stub = tmp_path / "stub_acp.py"
    stub.write_text(_STUB, encoding="utf-8")
    return AcpClient(
        [sys.executable, str(stub), mode],
        env={"PATH": os.environ.get("PATH", "")},
        cwd=str(tmp_path),
        timeout=timeout,
        **kwargs,
    )


def test_supported_agent_version_starts(tmp_path):
    with _client(tmp_path) as client:
        assert client.proc is not None
        # `start()` via __enter__ already validated the stub's 3.2.1 agentInfo.
        assert client.auth_status()["authState"] == "authenticated"


@pytest.mark.parametrize("mode", ["bad_version", "no_agent_info", "no_version"])
def test_unsupported_or_missing_agent_version_refused_at_start(tmp_path, mode):
    client = _client(tmp_path, mode)
    with pytest.raises(AcpError, match="unsupported ACP agent version"):
        client.start()
    # Refusal happens before any further call, and the child is torn down.
    assert client.proc is not None
    assert client.proc.poll() is not None


def test_prompt_refused_without_allow_prompt(tmp_path):
    client = _client(tmp_path)
    with pytest.raises(PermissionError, match="billable"):
        client.request("session/prompt", {})


def test_notification_server_requests_and_helpers(tmp_path):
    with _client(tmp_path) as client:
        assert client.notifications == []
        assert client.auth_status()["authState"] == "authenticated"
        session = client.new_session(str(tmp_path))
        assert session["sessionId"] == "stub-session"
        client.set_config("stub-session", "model", "test-model")
        assert client.identity("stub-session")["email"] == "person@example.invalid"
        assert client.account("stub-session")["status"] == "ready"
        permission_reply = client.request("test/permission", {})["permissionReply"]
        assert permission_reply["result"]["outcome"]["outcome"] == "cancelled"
        assert client.permission_requests == 1
        client.close_session("stub-session")

    with _client(tmp_path, "notification") as client:
        assert client.request("test/notification", {}) == {"ok": True}
        assert client.notifications[0]["method"] == "session/update"

    with _client(tmp_path, "server_request") as client:
        server_reply = client.request("test/server_request", {})["serverReply"]
        assert server_reply["error"]["code"] == -32601
        assert client.server_requests[0]["method"] == "fs/readTextFile"


def test_client_fs_capabilities_confine_and_redact(tmp_path):
    (tmp_path / "notes.txt").write_text("hello\nworld\n", encoding="utf-8")
    capabilities = {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": False}
    client = _client(tmp_path, "fs_read", client_capabilities=capabilities, fs_root=tmp_path)
    initialize = client.start()
    assert initialize["clientCapabilities"] == capabilities
    try:
        assert client.request("test/fs_read", {})["serverReply"]["result"]["content"] == "hello\nworld\n"
        assert client.request("test/fs_write", {})["serverReply"]["result"] == {}
        assert (tmp_path / "new" / "result.txt").read_text(encoding="utf-8") == "secret file contents"
        assert client.server_requests[0] == {"method": "fs/read_text_file", "params": {"path": "notes.txt"}}
        assert client.server_requests[1]["params"] == {"path": "new/result.txt", "content": "<redacted>"}
        escaped = client.request("test/fs_escape", {})["serverReply"]
        assert escaped["error"]["code"] == -32602
        assert escaped["error"]["message"] == "path outside client filesystem root"
        assert client.server_requests[2]["params"]["path"] == "<outside-root>"
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside", encoding="utf-8")
        (tmp_path / "escape").symlink_to(outside, target_is_directory=True)
        symlink_escape = client.request("test/fs_symlink", {})["serverReply"]
        assert symlink_escape["error"]["code"] == -32602
        assert client.server_requests[3]["params"]["path"] == "<outside-root>"
    finally:
        client.close()


def test_terminal_capability_is_denied_and_allow_once_selects_only_once(tmp_path):
    terminal = _client(
        tmp_path,
        "normal",
        client_capabilities={"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": True},
        fs_root=tmp_path,
    )
    with terminal:
        reply = terminal.request("test/terminal", {})["serverReply"]
        assert reply["error"] == {"code": -32000, "message": "denied by client"}
        assert terminal.server_requests == [{"method": "terminal/create", "params": {"path": "notes.txt"}}]

    with _client(tmp_path, permission_policy="allow-once") as client:
        reply = client.request("test/permission", {})["permissionReply"]
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "once"}
        assert client.permission_requests == 1


def test_json_rpc_error_mapping(tmp_path):
    with _client(tmp_path) as client:
        with pytest.raises(AcpError) as raised:
            client.request("test/error", {})
        assert raised.value.code == -32017
        assert raised.value.message == "stub error"
        assert raised.value.data == {"hint": "test"}


def test_crash_is_acp_error(tmp_path):
    with _client(tmp_path, "crash") as client:
        with pytest.raises(AcpError):
            client.request("test/crash", {})


def test_timeout_kills_child_group_without_killing_test(tmp_path):
    with _client(tmp_path, "hang", timeout=0.1) as client:
        assert client.proc is not None
        child_pid = client.proc.pid
        with pytest.raises(AcpTimeout):
            client.request("test/hang", {})
        assert os.getpid() != child_pid
        with pytest.raises(ProcessLookupError):
            os.killpg(child_pid, 0)
