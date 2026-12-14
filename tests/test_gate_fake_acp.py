from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
from acp_helper import ACPClient

from vibe_core.gate import AccountGate, GateConfig, GateRefused, evaluate, identity_fingerprint

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "tests" / "fixtures" / "scenarios"
SCENARIO_REASONS = {
    "identity_missing": "identity_missing",
    "status_unauthorized": "account_unauthorized",
    "status_missing_key": "account_missing_key",
    "status_unavailable": "account_unavailable",
    "plan_api": "plan_api",
    "plan_mistral_code": "plan_mistral_code",
    "team_plan": "team_unsupported",
    "key_scope_workspace": "key_scope_workspace",
    "budget_absent": "budget_unreadable",
    "budget_malformed": "budget_malformed",
    "payg_true": "payg_enabled",
    "payg_false": "ok",
    "reserve_reached": "reserve_reached",
    "schema_drift_extra_fields": "ok",
    "ok_chat_vibe": "ok",
}


def _result(client: ACPClient, method: str, params: dict | None = None) -> dict:
    response = client.request(method, params)
    assert "error" not in response, response
    return response["result"]


@pytest.mark.parametrize(("scenario", "reason"), SCENARIO_REASONS.items())
def test_scenario_runs_through_fake_acp(scenario, reason):
    with ACPClient(SCENARIOS / f"{scenario}.jsonl") as client:
        _result(
            client,
            "initialize",
            {"protocolVersion": 1, "clientInfo": {"name": "hermes-mistral-vibe", "version": "0.0.1"}},
        )
        session = _result(client, "session/new", {"cwd": "/tmp", "mcpServers": []})
        identity = _result(client, "_identity/read", {"sessionId": session["sessionId"]})
        account = _result(client, "_account/read", {"sessionId": session["sessionId"]})
        decision = evaluate(identity, account, stored_fingerprint=None)
        assert decision.reason == reason
        assert decision.allow is (reason == "ok")


def test_account_changed_uses_alternate_identity_scenario():
    with ACPClient(SCENARIOS / "ok_chat_vibe_other_identity.jsonl") as client:
        _result(client, "initialize")
        session = _result(client, "session/new", {"cwd": "/tmp", "mcpServers": []})
        identity = _result(client, "_identity/read", {"sessionId": session["sessionId"]})
        account = _result(client, "_account/read", {"sessionId": session["sessionId"]})
    first = {"id": "user-fake-1", "organization": {"id": "org-fake-1"}}
    decision = evaluate(identity, account, stored_fingerprint=identity_fingerprint(first))
    assert decision.reason == "account_changed"


def test_handshake_defaults_match_vibe_321_shape():
    with ACPClient(SCENARIOS / "handshake.jsonl") as client:
        result = _result(client, "initialize")
        session = _result(client, "session/new", {"cwd": "/tmp", "mcpServers": []})
    assert result["agentInfo"] == {
        "name": "@mistralai/mistral-vibe",
        "title": "Mistral Vibe",
        "version": "3.2.1",
    }
    capabilities = result["agentCapabilities"]
    assert capabilities["loadSession"] is True
    assert capabilities["promptCapabilities"] == {"image": True, "audio": False, "embeddedContext": True}
    assert capabilities["mcpCapabilities"] == {"http": True, "sse": False}
    assert capabilities["sessionCapabilities"] == {"list": True, "delete": True, "fork": True, "close": True}
    assert result["authMethods"][0]["id"] == "browser-auth"
    assert session["sessionId"] == "fake-1"
    assert session["configOptions"][0]["options"]


def test_auth_required_session_new_error():
    with ACPClient(SCENARIOS / "auth_required.jsonl") as client:
        _result(client, "initialize")
        response = client.request("session/new", {"cwd": "/tmp", "mcpServers": []})
    assert response["error"] == {"code": -32000, "message": "Missing API key for mistral provider."}


def test_default_prompt_is_not_scripted():
    with ACPClient(SCENARIOS / "handshake.jsonl") as client:
        response = client.request("session/prompt", {"sessionId": "fake-1", "prompt": []})
        missing = client.request("not/a/method")
    assert response["error"] == {"code": -32000, "message": "fake_acp: prompts not scripted"}
    assert missing["error"]["code"] == -32601


def test_notification_precedes_response_and_crash_uses_exit_code(tmp_path):
    scenario = tmp_path / "notify-crash.jsonl"
    scenario.write_text(
        '{"kind":"meta","name":"notify-crash","description":"notification and crash"}\n'
        '{"kind":"respond","method":"ping","delay_s":0.001,"notify":[{"jsonrpc":"2.0",'
        '"method":"session/update","params":{"sessionId":"fake-1"}}],"result":{"ok":true}}\n'
        '{"kind":"crash","method":"crash","exit_code":7}\n',
        encoding="utf-8",
    )
    with ACPClient(scenario) as client:
        response = client.request("ping")
        assert client.notifications == [
            {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fake-1"}}
        ]
        assert response["result"] == {"ok": True}
        with pytest.raises(EOFError):
            client.request("crash")
        client.process.wait(timeout=1)
    assert client.process.returncode == 7


def test_hang_account_times_out_to_stale_and_process_is_killed():
    with ACPClient(SCENARIOS / "hang_account.jsonl") as client:
        _result(client, "initialize")
        session = _result(client, "session/new", {"cwd": "/tmp", "mcpServers": []})
        identity = _result(client, "_identity/read", {"sessionId": session["sessionId"]})

        def reader() -> tuple[dict, dict]:
            client.request("_account/read", {"sessionId": session["sessionId"]}, timeout=0.03)
            return identity, {}

        decision = AccountGate(reader).check()
        assert decision.reason == "stale"
    assert client.process.poll() is not None


def test_g13_busy_with_identity_and_account_from_fake_acp():
    with ACPClient(SCENARIOS / "ok_chat_vibe.jsonl") as client:
        _result(client, "initialize")
        session = _result(client, "session/new", {"cwd": "/tmp", "mcpServers": []})
        identity = _result(client, "_identity/read", {"sessionId": session["sessionId"]})
        account = _result(client, "_account/read", {"sessionId": session["sessionId"]})
    gate = AccountGate(
        lambda: (identity, account),
        GateConfig(max_concurrent=1, max_concurrent_high_usage=1, busy_timeout_s=0.01),
    )
    with gate.turn():
        with pytest.raises(GateRefused) as refused:
            with gate.turn():
                pytest.fail("over-cap turn acquired a slot")
    assert refused.value.decision.reason == "busy"


def test_unknown_scenario_kind_exits_two(tmp_path):
    scenario = tmp_path / "bad.jsonl"
    scenario.write_text(
        '{"kind":"meta","name":"bad","description":"bad"}\n{"kind":"surprise","method":"x"}\n',
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "fake_acp", "--scenario", str(scenario)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    _, stderr = process.communicate(timeout=2)
    assert process.returncode == 2
    assert "unknown kind" in stderr


def test_finite_scenario_matches_are_consumed_in_file_order(tmp_path):
    scenario = tmp_path / "ordered.jsonl"
    scenario.write_text(
        '{"kind":"meta","name":"ordered","description":"finite responses"}\n'
        '{"kind":"respond","method":"session/close","times":1,"result":{"order":1}}\n'
        '{"kind":"respond","method":"session/close","times":1,"result":{"order":2}}\n',
        encoding="utf-8",
    )
    with ACPClient(scenario) as client:
        assert client.request("session/close")["result"] == {"order": 1}
        assert client.request("session/close")["result"] == {"order": 2}
        assert client.request("session/close")["result"] == {}


def test_every_gate_reason_code_is_covered_by_a_test():
    spec = (ROOT / "tests" / "fixtures" / "gate.md").read_text(encoding="utf-8")
    test_source = "\n".join(
        path.read_text(encoding="utf-8") for path in (ROOT / "tests").glob("test_gate*.py")
    )
    reasons = []
    for line in spec.splitlines():
        if line.startswith("| G"):
            result_column = line.split("|")[4]
            refused = re.search(r"REFUSE `([^`]+)`", result_column)
            if refused:
                reasons.append(refused.group(1))
    for reason in reasons:
        expression = re.escape(reason)
        expression = expression.replace(re.escape("<status>"), r"[a-z][a-z0-9_]*")
        expression = expression.replace(re.escape("<kind>"), r"[a-z][a-z0-9_]*")
        expression = expression.replace(re.escape("<scope>"), r"[a-z][a-z0-9_]*")
        assert re.search(rf"['\"]{expression}['\"]", test_source), reason
