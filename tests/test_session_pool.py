"""Persistent sessions + pool against the real fake_acp subprocess (offline, tmp VIBE_HOME only)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from vibe_core.client import TurnError
from vibe_core.session_pool import (
    PersistentSession,
    PoolFull,
    SessionPool,
    SessionSpec,
    freeze_bridge,
)

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = (
    f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.argv = ['fake_acp'] + sys.argv[1:]; "
    "from fake_acp.__main__ import main; raise SystemExit(main())"
)
MODEL = "deepseek-v4-1-flash-1017"
BRIDGE = {
    "name": "hmv_bridge",
    "command": "/usr/bin/python3",
    "args": ["/x/bridge_server.py"],
    "env": [{"name": "HERMES_HOME", "value": "/x"}],
}


def _chunk(text):
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "fake-1",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
        },
    }


def _entries(*, payg=False, prompt=None):
    return [
        {"kind": "respond", "method": "_auth/status", "result": {"authenticated": True}},
        {
            "kind": "respond",
            "method": "session/new",
            "result": {
                "sessionId": "fake-1",
                "configOptions": [
                    {"id": "agent", "currentValue": "default"},
                    {"id": "mode", "currentValue": "default"},
                    {"id": "model", "currentValue": "old"},
                    {"id": "thinking", "currentValue": "high"},
                ],
            },
        },
        {
            "kind": "respond",
            "method": "_identity/read",
            "result": {"id": "user-fake-1", "organization": {"id": "org-1"}},
        },
        {
            "kind": "respond",
            "method": "_account/read",
            "result": {
                "status": "ready",
                "plan": {"kind": "chat", "title": "Pro"},
                "budget": {"usagePercentage": 20.0, "paygEnabled": payg},
            },
        },
        prompt
        or {
            "kind": "respond",
            "method": "session/prompt",
            "notify": [_chunk("OK")],
            "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 1}},
        },
    ]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def make_spec(tmp_path, monkeypatch):
    def make(entries=None, model=MODEL):
        scenario = tmp_path / "scenario.jsonl"
        lines = [{"kind": "meta", "name": "pool-test", "description": "scripted"}] + (entries or _entries())
        scenario.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        monkeypatch.setenv("FAKE_ACP_LOG", str(tmp_path / "methods.log"))
        return SessionSpec(
            vibe_home=tmp_path / "vibe-home",
            model=model,
            bridge_server=freeze_bridge(BRIDGE),
            command=(sys.executable, "-c", LAUNCHER, "--scenario", str(scenario)),
            timeout=5.0,
        )

    return make


def _methods(tmp_path):
    log = tmp_path / "methods.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_one_open_many_prompts_gate_read_once(make_spec, tmp_path):
    session = PersistentSession(make_spec())
    try:
        with session.lock:
            replies = [session.prompt(f"User:\nturn {i}") for i in range(3)]
    finally:
        session.close()
    assert [r.text for r in replies] == ["OK"] * 3
    assert replies[0].usage == {"inputTokens": 10, "outputTokens": 1}
    assert replies[0].gate.allow and replies[0].ttft_s is not None
    methods = _methods(tmp_path)
    assert methods.count("initialize") == 1 and methods.count("session/new") == 1
    assert methods.count("session/prompt") == 3
    assert methods.count("_account/read") == 1  # gate cached, not re-read per turn
    assert methods.index("_account/read") > max(
        i for i, m in enumerate(methods) if m == "session/set_config_option"
    )
    assert session.echoes == {"agent": "hermes", "mode": "ask", "model": MODEL, "thinking": "low"}
    assert (tmp_path / "vibe-home" / "agents" / "hermes.toml").is_file()
    assert not session.alive and session.transport.client.notifications == []


def test_stale_gate_is_reread_before_the_prompt(make_spec, tmp_path):
    clock = Clock()
    session = PersistentSession(make_spec(), clock=clock)
    try:
        clock.now += 301  # past GateConfig.cache_ttl_s
        with session.lock:
            session.prompt("User:\nhi")
    finally:
        session.close()
    assert _methods(tmp_path).count("_account/read") == 2


def test_gate_refusal_at_open_sends_no_prompt(make_spec, tmp_path):
    with pytest.raises(TurnError) as info:
        PersistentSession(make_spec(_entries(payg=True)))
    assert info.value.gate_reason == "payg_enabled"
    assert "session/prompt" not in _methods(tmp_path)


def test_command_shaped_prompt_refused_before_sending(make_spec, tmp_path):
    session = PersistentSession(make_spec())
    try:
        with session.lock, pytest.raises(ValueError):
            session.prompt("/help")
    finally:
        session.close()
    assert "session/prompt" not in _methods(tmp_path)


def test_crash_mid_prompt_closes_the_session(make_spec):
    session = PersistentSession(make_spec(_entries(prompt={"kind": "crash", "method": "session/prompt"})))
    with session.lock, pytest.raises(TurnError):
        session.prompt("User:\nhi")
    assert session.closed and not session.alive


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_pool_reuses_a_conversation_and_uses_the_spare(make_spec):
    events = []
    pool = SessionPool(max_sessions=2, reap_interval_s=3600, on_event=lambda **e: events.append(e))
    spec = make_spec()
    try:
        pool.prewarm(spec)
        assert _wait(lambda: pool.stats()["spare"] == 1)
        with pool.conversation("a") as conv:
            assert pool.open_session(conv, spec) == "spare"
            first = conv.session
            with conv.session.lock:
                conv.session.prompt("User:\none")
        with pool.conversation("a") as conv:
            assert conv.session is first  # same process, same ACP session
        assert _wait(lambda: pool.stats()["spare"] == 1)  # rebuilt for the next conversation
        with pool.conversation("b") as conv:
            assert pool.open_session(conv, spec) == "spare"
        with pool.conversation("c") as conv:  # evicts the least recently used idle one
            assert pool.open_session(conv, spec) in ("spare", "cold")
        assert pool.stats()["conversations"] == 2
        assert any(e["event"] == "evicted" for e in events)
        assert not first.alive
    finally:
        pool.shutdown()


def test_pool_full_when_every_conversation_is_busy(make_spec):
    pool = SessionPool(max_sessions=1, spare=False, reap_interval_s=3600)
    try:
        with pool.conversation("a"):
            with pytest.raises(PoolFull):
                with pool.conversation("b"):
                    pass
    finally:
        pool.shutdown()


def test_reaper_closes_idle_and_shutdown_closes_busy_after_turn(make_spec):
    clock = Clock()
    pool = SessionPool(max_sessions=2, spare=False, idle_s=600, reap_interval_s=3600, clock=clock)
    spec = make_spec()
    with pool.conversation("idle") as conv:
        pool.open_session(conv, spec)
        idle_session = conv.session
    clock.now += 601
    pool.reap()
    assert pool.stats()["conversations"] == 0 and not idle_session.alive
    with pool.conversation("busy") as conv:
        pool.open_session(conv, spec)
        busy_session = conv.session
        pool.shutdown()
        assert busy_session.alive  # never killed mid-turn
    assert not busy_session.alive
    with pytest.raises(PoolFull):
        with pool.conversation("late"):
            pass


def test_spec_change_does_not_hand_out_a_mismatched_spare(make_spec):
    pool = SessionPool(max_sessions=2, reap_interval_s=3600)
    try:
        pool.prewarm(make_spec())
        assert _wait(lambda: pool.stats()["spare"] == 1)
        other = make_spec(model="other-model")
        with pool.conversation("a") as conv:
            assert pool.open_session(conv, other) == "cold"
            assert conv.session.spec.model == "other-model" and conv.session.echoes["model"] == "other-model"
    finally:
        pool.shutdown()
