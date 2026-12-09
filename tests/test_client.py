"""M3 turn client against the real fake_acp subprocess (offline, tmp VIBE_HOME only)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from vibe_core.client import TurnClient, TurnError, TurnPolicy, run_dev_turn

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = (
    f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.argv = ['fake_acp'] + sys.argv[1:]; "
    "from fake_acp.__main__ import main; raise SystemExit(main())"
)
MODEL = "deepseek-v4-1-flash-1017"


def _session_new(config_options=None):
    return {
        "kind": "respond",
        "method": "session/new",
        "result": {
            "sessionId": "fake-1",
            "configOptions": config_options
            or [
                {"id": "agent", "currentValue": "default"},
                {"id": "mode", "currentValue": "default"},
                {"id": "model", "currentValue": "some-old-model"},
                {"id": "thinking", "currentValue": "high"},
            ],
        },
    }


def _auth():
    return {
        "kind": "respond",
        "method": "_auth/status",
        "result": {"authenticated": True, "authState": "authenticated"},
    }


def _account_entries(*, payg=False, plan_title="Individual"):
    return [
        {
            "kind": "respond",
            "method": "_identity/read",
            "result": {"id": "user-fake-1", "organization": {"id": "org-fake-1"}},
        },
        {
            "kind": "respond",
            "method": "_account/read",
            "result": {
                "status": "ready",
                "plan": {"kind": "chat", "title": plan_title},
                "budget": {"usagePercentage": 20.0, "paygEnabled": payg},
            },
        },
    ]


def _prompt_entry(notify, usage=None, wait_for=None):
    entry = {
        "kind": "respond",
        "method": "session/prompt",
        "notify": notify,
        "result": {
            "stopReason": "end_turn",
            "usage": usage or {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        },
    }
    if wait_for is not None:
        entry["wait_for"] = wait_for
    return entry


def _message_chunk(text):
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "fake-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    }


def _tool_call(call_id, title, kind, name=None, meta=None, session_id="fake-1"):
    update = {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "kind": kind}
    if name is not None:
        update["rawInput"] = {"name": name}
    if meta is not None:
        update["_meta"] = {"tool_name": meta[0], "effect_kind": meta[1]}
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": update},
    }


def _permission_request(call_id, title, kind, name=None):
    return {
        "jsonrpc": "2.0",
        "id": 99,
        "method": "session/request_permission",
        "params": {
            "sessionId": "fake-1",
            "toolCall": {"toolCallId": call_id},
            "options": [
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
            ],
        },
    }


def _make_client(tmp_path, monkeypatch, entries, **kwargs):
    scenario = tmp_path / "scenario.jsonl"
    lines = [{"kind": "meta", "name": "client-test", "description": "scripted fake_acp case"}]
    lines.extend(entries)
    scenario.write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    log = tmp_path / "fake-acp.log"
    params_log = tmp_path / "fake-acp-params.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_PARAMS_LOG", str(params_log))
    monkeypatch.setenv("FAKE_ACP_RESPONSES_LOG", str(tmp_path / "fake-acp-responses.log"))
    command = [sys.executable, "-c", LAUNCHER, "--scenario", str(scenario)]
    kwargs.setdefault("allow_billable", True)
    client = TurnClient(
        vibe_home=tmp_path / "vibe-home", command=command, timeout=5.0, **kwargs
    )
    return client, log, params_log


def _methods(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _session_new_cwd(params_log: Path) -> str:
    for line in params_log.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry["method"] == "session/new":
            return entry["params"]["cwd"]
    raise AssertionError("no session/new in params log")


def _happy_entries():
    return [_auth(), _session_new(), *_account_entries()]


def test_happy_turn_text_usage_gate_and_echoes(tmp_path, monkeypatch):
    usage_update = {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "fake-1",
            "update": {"sessionUpdate": "usage_update", "used": 12, "size": 100, "cost": 0.01},
        },
    }
    entries = [
        *_happy_entries(),
        _prompt_entry([_message_chunk("DONE"), usage_update]),
    ]
    client, log, params_log = _make_client(tmp_path, monkeypatch, entries)

    result = client.run_turn("say done")

    assert result.text == "DONE"
    assert result.stop_reason == "end_turn"
    assert result.usage == {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    assert result.usage_update == {"used": 12, "size": 100, "cost": 0.01}
    assert result.gate_allow is True
    assert result.gate_reason == "ok"
    assert result.gate_payg_state == "unverified"
    assert result.gate_usage_percentage == 20.0
    assert result.echoes == {
        "agent": "hermes",
        "mode": "ask",
        "model": MODEL,
        "thinking": "low",
    }
    assert "session/prompt" in _methods(log)
    assert client.fingerprint_path.exists()
    assert not Path(_session_new_cwd(params_log)).exists()


def test_persona_writes_profile_before_turn(tmp_path, monkeypatch):
    entries = [*_happy_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, _log, _params = _make_client(
        tmp_path, monkeypatch, entries, persona="You are terse.", agent="hermes"
    )

    result = client.run_turn("hi")

    assert result.text == "DONE"
    hooks = (tmp_path / "vibe-home" / "hooks.toml").read_text(encoding="utf-8")
    assert "hmv_hook.py" in hooks
    assert MODEL in hooks
    assert "mcp_" in hooks


def test_payg_true_refused_no_prompt(tmp_path, monkeypatch):
    entries = [
        _auth(),
        _session_new(),
        *_account_entries(payg=True),
        _prompt_entry([_message_chunk("DONE")]),
    ]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(TurnError) as raised:
        client.run_turn("hi")

    assert raised.value.gate_reason == "payg_enabled"
    assert "session/prompt" not in _methods(log)
    assert not client.fingerprint_path.exists()


def test_team_plan_refused_no_prompt(tmp_path, monkeypatch):
    entries = [
        _auth(),
        _session_new(),
        *_account_entries(plan_title="Team"),
        _prompt_entry([_message_chunk("DONE")]),
    ]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(TurnError) as raised:
        client.run_turn("hi")

    assert raised.value.gate_reason == "team_unsupported"
    assert "session/prompt" not in _methods(log)


def test_model_echo_mismatch_refused_no_prompt(tmp_path, monkeypatch):
    mismatch = {
        "kind": "respond",
        "method": "session/set_config_option",
        "result": {
            "configOptions": [
                {"id": "agent", "currentValue": "hermes"},
                {"id": "mode", "currentValue": "ask"},
                {"id": "model", "currentValue": "mistral-large-latest"},
                {"id": "thinking", "currentValue": "low"},
            ]
        },
    }
    entries = [*_happy_entries(), mismatch, _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(TurnError) as raised:
        client.run_turn("hi")

    assert "model" in str(raised.value)
    assert "session/prompt" not in _methods(log)


def test_permission_allow_for_correlated_mcp_tool_call(tmp_path, monkeypatch):
    notify = [
        _tool_call(
            "c1",
            "mcp_hmv_bridge.memory",
            "other",
            name="memory",
            meta=("mcp_hmv_bridge.memory", "tool"),
        ),
        _permission_request("c1", "mcp_hmv_bridge.memory", "other"),
        _message_chunk("DONE"),
    ]
    entries = [*_happy_entries(), _prompt_entry(notify, wait_for=[99])]
    client, _log, _params = _make_client(
        tmp_path,
        monkeypatch,
        entries,
        bridge_server={"name": "hmv_bridge", "command": "python3", "args": [], "env": []},
    )

    result = client.run_turn("remember this")

    assert result.text == "DONE"
    # Wire-level: the fake waited for and recorded our permission answer.
    responses = [
        json.loads(line)
        for line in (tmp_path / "fake-acp-responses.log").read_text(encoding="utf-8").splitlines()
    ]
    assert responses == [
        {"id": 99, "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}}}
    ]
    assert result.tool_calls == [
        {
            "tool_call_id": "c1",
            "title": "mcp_hmv_bridge.memory",
            "kind": "other",
            "name": "memory",
        }
    ]
    assert len(client.diagnostics) == 1
    decision = client.diagnostics[0]
    assert decision["decision"] == "allow_once"
    assert decision["allow"] is True
    assert decision["optionId"] == "allow_once"
    assert decision["tool_call_id"] == "c1"
    assert result.diagnostics == client.diagnostics


def test_permission_deny_for_non_mcp_tool_call(tmp_path, monkeypatch):
    notify = [
        _tool_call("c1", "bash", "execute", name="bash"),
        _permission_request("c1", "bash", "execute"),
        _message_chunk("DONE"),
    ]
    entries = [*_happy_entries(), _prompt_entry(notify, wait_for=[99])]
    client, _log, _params = _make_client(
        tmp_path,
        monkeypatch,
        entries,
        bridge_server={"name": "hmv_bridge", "command": "python3", "args": [], "env": []},
    )

    result = client.run_turn("run something")

    assert result.text == "DONE"
    responses = [
        json.loads(line)
        for line in (tmp_path / "fake-acp-responses.log").read_text(encoding="utf-8").splitlines()
    ]
    assert responses == [
        {"id": 99, "result": {"outcome": {"outcome": "cancelled"}}}
    ]
    assert len(client.diagnostics) == 1
    decision = client.diagnostics[0]
    assert decision["decision"] == "deny"
    assert decision["allow"] is False
    assert decision["outcome"] == "cancelled"
    assert decision["title"] == "bash"
    assert decision["kind"] == "execute"


def test_child_dies_during_prompt_turn_error_and_no_residue(tmp_path, monkeypatch):
    crash = {"kind": "crash", "method": "session/prompt", "exit_code": 3}
    entries = [*_happy_entries(), crash]
    client, _log, params_log = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(TurnError):
        client.run_turn("hi")

    transport = client.last_transport
    assert transport is not None
    assert transport.proc is not None
    assert transport.proc.poll() is not None
    assert not Path(_session_new_cwd(params_log)).exists()


def test_unauthenticated_is_credential_bootstrap(tmp_path, monkeypatch):
    unauth = {
        "kind": "respond",
        "method": "_auth/status",
        "result": {"authenticated": False, "authState": "unauthenticated"},
    }
    entries = [unauth, _session_new(), *_account_entries()]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(TurnError) as raised:
        client.run_turn("hi")

    assert raised.value.category == "credential_bootstrap"
    assert "session/new" not in _methods(log)
    assert "session/prompt" not in _methods(log)


def test_slash_prompt_refused_before_spawn(tmp_path, monkeypatch):
    entries = [*_happy_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)

    with pytest.raises(ValueError, match="/"):
        client.run_turn("/help")

    assert not log.exists()


def test_policy_correlation_id_spellings_and_no_correlation_denies():
    notifications = [
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "tool_call",
                    "tool_call_id": "c2",
                    "title": "mcp_hmv_bridge.todo_list",
                    "kind": "other",
                    "rawInput": {},
                    "_meta": {"tool_name": "mcp_hmv_bridge.todo_list", "effect_kind": "tool"},
                }
            },
        }
    ]
    policy = TurnPolicy(
        notifications_provider=lambda: notifications, bridge_server_name="hmv_bridge"
    )
    options = [{"optionId": "allow_once", "kind": "allow_once"}]

    assert policy({"tool_call": {"tool_call_id": "c2"}}, options) == "allow_once"
    assert policy({"toolCallId": "missing"}, options) is None
    assert [d["decision"] for d in policy.diagnostics] == ["allow_once", "deny"]


def test_run_turn_busy_slot_refuses_before_spawn(tmp_path):
    client = TurnClient(
        vibe_home=tmp_path / "vibe-home",
        command=[sys.executable, "-c", "raise SystemExit(9)"],
        busy_timeout_s=0.1,
        allow_billable=True,
    )
    assert client._slots.acquire()
    assert client._slots.acquire()
    try:
        with pytest.raises(TurnError) as caught:
            client.run_turn("hello")
        assert caught.value.gate_reason == "busy"
    finally:
        client._slots.release()
        client._slots.release()


def test_client_inert_without_billable_opt_in(tmp_path, monkeypatch):
    entries = [*_happy_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries, allow_billable=False)
    with pytest.raises(TurnError) as caught:
        client.run_turn("hello")
    assert caught.value.gate_reason == "billable_not_authorized"
    assert not log.exists()  # nothing spawned


def test_run_dev_turn_enforces_latches_label_and_model(tmp_path, monkeypatch):
    monkeypatch.delenv("HMV_OK_BILLABLE", raising=False)
    with pytest.raises(TurnError, match="HMV_OK_BILLABLE"):
        run_dev_turn("hi", label="x", vibe_home=tmp_path / "vibe-home")
    monkeypatch.setenv("HMV_OK_BILLABLE", "yes")
    with pytest.raises(TurnError, match="label"):
        run_dev_turn("hi", label=" ", vibe_home=tmp_path / "vibe-home")
    with pytest.raises(TurnError, match="pinned"):
        run_dev_turn("hi", label="x", vibe_home=tmp_path / "vibe-home", model="other-model")


def test_whitespace_slash_prompt_refused(tmp_path, monkeypatch):
    entries = [*_happy_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)
    with pytest.raises(ValueError, match="/"):
        client.run_turn("   /help")
    assert not log.exists()


def test_picker_absent_fails_closed(tmp_path, monkeypatch):
    no_agent = _session_new(
        config_options=[
            {"id": "mode", "currentValue": "default"},
            {"id": "model", "currentValue": "some-old-model"},
            {"id": "thinking", "currentValue": "high"},
        ]
    )
    entries = [_auth(), no_agent, *_account_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)
    with pytest.raises(TurnError) as caught:
        client.run_turn("hi")
    assert caught.value.gate_reason == "agent_unavailable"
    assert "session/prompt" not in _methods(log)


def test_account_unavailable_refuses_before_prompt(tmp_path, monkeypatch):
    bad_identity = {
        "kind": "respond",
        "method": "_identity/read",
        "error": {"code": -32000, "message": "identity boom"},
    }
    entries = [_auth(), _session_new(), bad_identity, _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)
    with pytest.raises(TurnError):
        client.run_turn("hi")
    assert "session/prompt" not in _methods(log)


def test_fingerprint_save_failure_refuses_before_prompt(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("file, not a dir\n", encoding="utf-8")
    entries = [*_happy_entries(), _prompt_entry([_message_chunk("DONE")])]
    client, log, _params = _make_client(
        tmp_path, monkeypatch, entries, fingerprint_path=blocker / "fp"
    )
    with pytest.raises(TurnError):
        client.run_turn("hi")
    assert "session/prompt" not in _methods(log)


def test_policy_cross_session_and_foreign_server_deny():
    options = [{"optionId": "allow_once", "kind": "allow_once"}]
    foreign = [
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "other-session",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "c9",
                    "title": "mcp_hmv_bridge.memory",
                    "kind": "other",
                    "rawInput": {},
                    "_meta": {"tool_name": "mcp_hmv_bridge.memory", "effect_kind": "tool"},
                },
            },
        }
    ]
    policy = TurnPolicy(
        notifications_provider=lambda: foreign,
        bridge_server_name="hmv_bridge",
        session_id="fake-1",
    )
    assert policy({"toolCallId": "c9"}, options) is None  # other session's call

    foreign_server = [
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "fake-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "c9",
                    "title": "mcp_evil.memory",
                    "kind": "other",
                    "rawInput": {},
                    "_meta": {"tool_name": "mcp_evil.memory", "effect_kind": "tool"},
                },
            },
        }
    ]
    policy2 = TurnPolicy(
        notifications_provider=lambda: foreign_server,
        bridge_server_name="hmv_bridge",
        session_id="fake-1",
    )
    assert policy2({"toolCallId": "c9"}, options) is None  # foreign MCP namespace


def _repair_entries(second_notify):
    first = _prompt_entry([_message_chunk('<tool_call>{"name": "memory"}</tool_call>')])
    first["times"] = 1
    second = _prompt_entry(second_notify)
    return [*_happy_entries(), first, second]


def test_text_toolcall_repaired_once_in_same_session(tmp_path, monkeypatch):
    entries = _repair_entries(
        [
            _tool_call(
                "c1",
                "mcp_hmv_bridge.memory",
                "other",
                name="memory",
                meta=("mcp_hmv_bridge.memory", "tool"),
            ),
            _message_chunk("DONE"),
        ]
    )
    client, log, _params = _make_client(
        tmp_path,
        monkeypatch,
        entries,
        bridge_server={"name": "hmv_bridge", "command": "python3", "args": [], "env": []},
    )
    result = client.run_turn("remember this")
    assert result.text == "DONE"
    assert result.tool_calls[-1]["title"] == "mcp_hmv_bridge.memory"
    assert _methods(log).count("session/prompt") == 2


def test_text_toolcall_no_repair_when_tool_executed(tmp_path, monkeypatch):
    entries = [
        *_happy_entries(),
        _prompt_entry(
            [
                _tool_call("c1", "mcp_hmv_bridge.memory", "other", name="memory"),
                _message_chunk("<tool_call>already executed</tool_call>"),
            ]
        ),
    ]
    client, log, _params = _make_client(
        tmp_path,
        monkeypatch,
        entries,
        bridge_server={"name": "hmv_bridge", "command": "python3", "args": [], "env": []},
    )
    result = client.run_turn("remember this")
    assert result.tool_calls
    assert _methods(log).count("session/prompt") == 1


def test_text_toolcall_repair_only_once(tmp_path, monkeypatch):
    entries = _repair_entries([_message_chunk("<tool_call>still text</tool_call>")])
    client, log, _params = _make_client(tmp_path, monkeypatch, entries)
    result = client.run_turn("remember this")
    assert "still text" in result.text
    assert _methods(log).count("session/prompt") == 2
