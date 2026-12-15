"""Persistent sessions + pool against the real fake_acp subprocess (offline, tmp VIBE_HOME only)."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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


def test_pool_full_waits_for_a_busy_conversation_then_gives_up(make_spec):
    pool = SessionPool(max_sessions=1, spare=False, reap_interval_s=3600, full_wait_s=0.2)
    try:
        with pool.conversation("a"):
            began = time.monotonic()
            with pytest.raises(PoolFull):
                with pool.conversation("b"):
                    pass
            assert time.monotonic() - began >= 0.2
        pool.full_wait_s = 5.0
        holding, release = threading.Event(), threading.Event()

        def hold():
            with pool.conversation("a"):
                holding.set()
                release.wait(5)

        worker = threading.Thread(target=hold)
        worker.start()
        assert holding.wait(5)
        threading.Timer(0.3, release.set).start()
        began = time.monotonic()
        with pool.conversation("b"):  # gets the slot as soon as "a" is released (and evicted)
            waited = time.monotonic() - began
        worker.join(5)
        assert 0.2 <= waited < 5.0 and pool.stats()["conversations"] == 1
    finally:
        pool.shutdown()


def test_open_waits_for_the_spare_being_built_instead_of_a_cold_start(make_spec):
    built = []

    def slow_factory(spec):
        time.sleep(0.5)
        built.append(spec)
        return PersistentSession(spec)

    pool = SessionPool(reap_interval_s=3600, factory=slow_factory)
    spec = make_spec()
    try:
        pool.prewarm(spec)  # build in flight
        with pool.conversation("a") as conv:
            assert pool.open_session(conv, spec) == "spare"
            assert len(built) == 1  # no second process was started for this turn
    finally:
        pool.shutdown()


def test_borrow_lends_the_spare_and_takes_it_back_with_a_fresh_session(make_spec, tmp_path):
    events = []
    pool = SessionPool(reap_interval_s=3600, on_event=lambda **e: events.append(e))
    spec = make_spec()
    try:
        pool.prewarm(spec)
        assert _wait(lambda: pool.stats()["spare"] == 1)
        pid = pool._spare.transport.proc.pid
        with pool.borrow(spec) as (session, mode):
            assert mode == "spare" and pool.stats()["spare"] == 0
            with session.lock:
                assert session.prompt("User:\nsummarize this").text == "OK"
        with pool.borrow(spec) as (again, mode):  # right away: waits for the renew, not a cold start
            assert mode == "spare" and again is session
        assert _wait(lambda: pool.stats()["spare"] == 1)
        assert pool._spare is session and session.transport.proc.pid == pid  # same process
        methods = _methods(tmp_path)
        assert methods.count("initialize") == 1  # no new process was started
        assert methods.count("session/close") == 2 and methods.count("session/new") == 3
        assert [e["event"] for e in events].count("spare_renewed") == 2
        with pytest.raises(RuntimeError):
            with pool.borrow(spec) as (failed, _):
                raise RuntimeError("summary failed")
        assert not failed.alive  # a failed call never goes back as the spare
        assert _wait(lambda: pool.stats()["spare"] == 1)
    finally:
        pool.shutdown()


def test_account_snapshot_uses_the_gate_cache_then_refreshes_an_idle_session(make_spec, tmp_path):
    pool = SessionPool(reap_interval_s=3600)
    spec = make_spec()
    try:
        assert pool.account_snapshot(300) is None  # no session: never starts one
        pool.prewarm(spec)
        assert _wait(lambda: pool.stats()["spare"] == 1)
        before = len(_methods(tmp_path))
        identity, account = pool.account_snapshot(300)
        assert identity["id"] == "user-fake-1" and account["budget"]["usagePercentage"] == 20.0
        assert len(_methods(tmp_path)) == before  # served from the cache, no ACP call
        pool.account_snapshot(-1)  # too old: re-read on the idle spare
        assert _methods(tmp_path)[before:] == ["_identity/read", "_account/read"]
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


def test_context_window_is_taken_from_vibe_usage_updates():
    import vibe_core.session_pool as sp

    def update(**fields):
        return {"method": "session/update", "params": {"update": {"sessionUpdate": "usage_update", **fields}}}

    sp._CONTEXT_WINDOWS.pop("model-x", None)
    assert sp.context_window("model-x") is None
    sp._note_context_window("model-x", [update(used=0), update(size=True), {"bogus": 1}])
    assert sp.context_window("model-x") is None  # no size, or not a real number
    sp._note_context_window("model-x", [update(used=0, size=400000)])
    assert sp.context_window("model-x") == 400000
    sp._CONTEXT_WINDOWS.pop("model-x", None)


def test_cancel_ends_the_running_prompt_and_the_session_stays_usable(make_spec, tmp_path):
    long_turn = {
        "kind": "respond",
        "method": "session/prompt",
        "times": 1,
        "notify": [_chunk("partial")],
        "until_cancel": True,
        "result": {"stopReason": "cancelled"},
    }
    entries = _entries()
    session = PersistentSession(make_spec(entries[:-1] + [long_turn, entries[-1]]))
    try:
        assert session.cancel() is True  # nothing running: Vibe ignores it, nothing breaks
        replies = []
        worker = threading.Thread(target=lambda: replies.append(session.prompt("User:\nlong")))
        with session.lock:
            worker.start()
            assert _wait(lambda: "session/prompt" in _methods(tmp_path), 10)
            assert session.cancel() is True
            worker.join(10)
            assert replies and replies[0].stop_reason == "cancelled" and replies[0].text == "partial"
            assert session.alive and session.prompt("User:\nnext").text == "OK"
    finally:
        session.close()
    assert session.cancel() is False
    assert "session/cancel" in _methods(tmp_path)


def test_on_update_sees_each_notification_of_the_turn(make_spec):
    session = PersistentSession(make_spec())
    seen = []
    try:
        with session.lock:
            reply = session.prompt("User:\nhi", on_update=seen.append)
            session.prompt("User:\nagain")  # the hook is per turn
    finally:
        session.close()
    kinds = [((n.get("params") or {}).get("update") or {}).get("sessionUpdate") for n in seen]
    assert kinds == ["agent_message_chunk"] and reply.text == "OK"
    assert session.transport.client.on_notification is None


def test_tool_timeline_keeps_metadata_only():
    from vibe_core.session_pool import _tool_timeline

    def update(**fields):
        return {"method": "session/update", "params": {"update": fields}}

    updates = [
        update(sessionUpdate="tool_call", toolCallId="t1", kind="other", title="hmv_bridge_memory",
               rawInput={"content": "private note"}, status="pending"),
        update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "x"}),
        update(sessionUpdate="tool_call_update", toolCallId="t1", status="completed",
               content=[{"type": "content", "content": {"type": "text", "text": "secret output"}}]),
        update(sessionUpdate="tool_call", toolCallId="t2", kind="read",
               title="Reading /home/someone/notes.txt"),
    ]
    timeline = _tool_timeline(updates, [10.0, 10.5, 11.25, 12.0])
    assert timeline == [
        {"kind": "other", "name": "hmv_bridge_memory", "status": "completed", "duration_s": 1.25},
        {"kind": "read", "duration_s": 0.0},  # a free-text title is never kept
    ]
    assert "private" not in json.dumps(timeline) and "secret" not in json.dumps(timeline)


def test_renew_with_resume_id_reattaches_a_saved_session(make_spec, tmp_path):
    options = _entries()[1]["result"]["configOptions"]
    resume = {"kind": "respond", "method": "session/resume", "result": {"configOptions": options}}
    session = PersistentSession(make_spec(_entries() + [resume]))
    try:
        with session.lock:
            session.renew(resume_id="saved-7")
            assert session.session_id == "saved-7"
            assert session.prompt("User:\nnext").text == "OK"
    finally:
        session.close()
    methods = _methods(tmp_path)
    assert methods.count("session/resume") == 1 and methods.count("session/new") == 1
    # the resumed session gets the same explicit config echoes as a new one (gate: cached decision)
    assert methods[methods.index("session/resume") + 1] == "session/set_config_option"


def _usage_update(amount, session_id="fake-1"):
    update = {"sessionUpdate": "usage_update", "used": 1, "size": 400000}
    if amount is not None:
        update["cost"] = {"amount": amount, "currency": "USD"}
    params = {"sessionId": session_id, "update": update}
    return {"jsonrpc": "2.0", "method": "session/update", "params": params}


def test_turn_cost_is_the_rise_of_vibes_session_charge():
    session = SimpleNamespace(session_id="fake-1", _cost_seen=None)
    turn_cost = PersistentSession._turn_cost
    opened = [_usage_update(0.5), _usage_update(9.0, "other-session")]  # a resumed session's past spend
    assert turn_cost(session, opened, [_usage_update(0.75)]) == 0.25
    assert turn_cost(session, [], [_usage_update(None)]) == 0.0  # no new reading
    assert turn_cost(SimpleNamespace(session_id="fake-1", _cost_seen=None), [], [_usage_update(None)]) is None
    assert turn_cost(session, [_usage_update(0.9)], [_usage_update(1.0)]) == 0.25  # 0.9 arrived after a reply
    assert turn_cost(session, [], []) == 0.0  # nothing new: no charge
    assert turn_cost(session, [], [_usage_update(0.1)]) == 0.1  # a meter that restarted
    fresh = SimpleNamespace(session_id="fake-1", _cost_seen=None)
    assert turn_cost(fresh, [], [_usage_update(0.2), _usage_update(0.3)]) == 0.3
