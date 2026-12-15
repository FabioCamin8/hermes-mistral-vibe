"""Long-lived ACP sessions: one ``vibe-acp`` process + one gated session per conversation.

``TurnClient`` pays a full process start, ``session/new``, config echoes and the
account gate on every turn (~4-15 s). Here those costs are paid once per
conversation, or ahead of time by a pre-warmed spare, and each turn sends only
the new text: history, compaction and prompt cache stay inside Vibe.

Guarantees kept from ``TurnClient``:
- the same open sequence (profile, auth, session/new with the bridge, agent/mode/
  model/thinking echoes, gate AFTER the echoes, fingerprint first-bind) and the
  same bridge permission policy;
- nothing is prompted unless the gate allows: the decision is re-checked before
  every prompt (cached at most ``GateConfig.cache_ttl_s``; the reaper refreshes
  idle sessions so a turn rarely waits for it);
- the per-home in-process concurrency slot (G13, cap 2).

Not here: anything Hermes-specific (conversation ids, message deltas). Callers
own a ``SessionPool`` and serialize work per conversation through
``SessionPool.conversation``.
"""

from __future__ import annotations

import logging
import re
import shlex
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .acp import AcpError
from .client import (
    AcpTransport,
    TurnError,
    TurnPolicy,
    _collect_prompt_updates,
    _config_value,
    _slots_for,
    _tool_call_id_of,
    _validate_prompt_text,
)
from .failures import classify_failure
from .gate import AccountGate, GateDecision, load_fingerprint, save_fingerprint
from .profiles import HOOK_SCRIPT, write_profile

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionSpec:
    """Everything that makes two sessions interchangeable (a spare must match exactly)."""

    vibe_home: Path
    model: str
    agent: str = "hermes"
    thinking: str = "low"
    persona: str | None = ""
    bridge_server: tuple[tuple[str, Any], ...] | None = None  # frozen mcpServers entry, see freeze_bridge
    command: tuple[str, ...] = ("vibe-acp",)
    timeout: float = 900.0


def freeze_bridge(entry: dict[str, Any] | None) -> tuple[tuple[str, Any], ...] | None:
    """Hashable form of one ``mcpServers`` entry (dict with name/command/args/env list)."""
    if entry is None:
        return None
    frozen: list[tuple[str, Any]] = []
    for key in sorted(entry):
        value = entry[key]
        if key == "env":
            value = tuple((str(e["name"]), str(e["value"])) for e in value)
        elif isinstance(value, list):
            value = tuple(value)
        frozen.append((key, value))
    return tuple(frozen)


def _thaw_bridge(frozen: tuple[tuple[str, Any], ...] | None) -> dict[str, Any] | None:
    if frozen is None:
        return None
    entry: dict[str, Any] = {}
    for key, value in frozen:
        if key == "env":
            entry[key] = [{"name": n, "value": v} for n, v in value]
        elif isinstance(value, tuple):
            entry[key] = list(value)
        else:
            entry[key] = value
    return entry


# Context window per model as Vibe reports it (``usage_update.size``, sent before the first prompt
# and with every turn). Hermes' own catalogue can disagree with the window Vibe actually serves.
_CONTEXT_WINDOWS: dict[str, int] = {}


def context_window(model: str) -> int | None:
    """The context window Vibe reported for *model* in this process, or None if not seen yet."""
    return _CONTEXT_WINDOWS.get(model)


def _note_context_window(model: str, notifications: list[dict[str, Any]]) -> None:
    for notification in notifications:
        params = notification.get("params") if isinstance(notification, dict) else None
        update = (params.get("update") if isinstance(params, dict) else None) or {}
        size = update.get("size") if update.get("sessionUpdate") == "usage_update" else None
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            _CONTEXT_WINDOWS[model] = size


@dataclass
class SessionReply:
    text: str
    usage: dict[str, Any]
    tool_calls: list[dict[str, Any]]
    stop_reason: str | None
    prompt_s: float
    ttft_s: float | None
    gate: GateDecision
    tools: list[dict[str, Any]] = field(default_factory=list)
    cost_usd: float | None = None  # this turn's share of Vibe's own session charge (list price, USD)


def _cost_reading(notifications: Any, session_id: str | None) -> float | None:
    """The last cumulative session charge Vibe reported (``usage_update.cost``, USD), or None."""
    reading = None
    for message in notifications:
        params = message.get("params") or {}
        update = params.get("update") or {}
        cost = update.get("cost") if update.get("sessionUpdate") == "usage_update" else None
        usd = isinstance(cost, dict) and cost.get("currency", "USD") == "USD"
        amount = cost.get("amount") if usd else None
        if params.get("sessionId") == session_id and isinstance(amount, (int, float)) and amount >= 0:
            reading = float(amount)
    return reading


_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _tool_timeline(updates: list[dict[str, Any]], times: list[float]) -> list[dict[str, Any]]:
    """Metadata of this turn's tool calls: kind, bare tool name, last status, seconds from first
    to last update. Never arguments, output or free-text titles."""
    calls: dict[str, dict[str, Any]] = {}
    for notification, at in zip(updates, times, strict=False):
        update = (notification.get("params") or {}).get("update") or {}
        if update.get("sessionUpdate") not in ("tool_call", "tool_call_update"):
            continue
        call_id = _tool_call_id_of(update)
        if call_id is None:
            continue
        call = calls.setdefault(call_id, {"first": at, "last": at})
        call["last"] = at
        for key in ("kind", "status"):
            if isinstance(update.get(key), str):
                call[key] = update[key]
        title = update.get("title")
        if isinstance(title, str) and _TOOL_NAME.fullmatch(title):
            call["name"] = title
    return [
        {**{k: v for k, v in c.items() if k in ("kind", "name", "status")},
         "duration_s": round(c["last"] - c["first"], 2)}
        for c in calls.values()
    ]


class PersistentSession:
    """One ``vibe-acp`` process holding one configured, gated ACP session.

    Not thread-safe by itself: ``SessionPool`` serializes callers via ``lock``.
    """

    def __init__(self, spec: SessionSpec, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.spec = spec
        self.lock = threading.Lock()
        self._clock = clock
        self.opened_at = clock()
        self.last_used = self.opened_at
        self.closed = False
        self.session_id: str | None = None
        self._cost_seen: float | None = None  # Vibe's cumulative charge at the end of the last turn
        self.echoes: dict[str, Any] = {}
        self.gate: AccountGate | None = None
        self.fingerprint_path = spec.vibe_home.parent / ".hmv-identity-fingerprint"
        self._tmp = tempfile.TemporaryDirectory(prefix="hmv-session-")
        bridge = _thaw_bridge(spec.bridge_server)
        bridge_name = bridge.get("name") if bridge else None
        self.transport = AcpTransport(
            list(spec.command),
            vibe_home=spec.vibe_home,
            cwd=self._tmp.name,
            timeout=spec.timeout,
            policy=TurnPolicy(bridge_server_name=bridge_name if isinstance(bridge_name, str) else None),
        )
        try:
            self._open(bridge)
        except BaseException:
            self.close()
            raise

    # -- open ---------------------------------------------------------------------------------
    def _open(self, bridge: dict[str, Any] | None) -> None:
        spec, transport = self.spec, self.transport
        try:
            if spec.persona is not None:
                write_profile(
                    spec.vibe_home,
                    spec.persona,
                    profile_hook_command(spec.vibe_home, spec.model),
                    HOOK_SCRIPT,
                )
            transport.start()
            auth = transport.auth_status()
            if not isinstance(auth, dict) or auth.get("authenticated") is not True:
                raise TurnError("not signed in: _auth/status did not report authenticated")
        except TurnError:
            raise
        except (AcpError, OSError, RuntimeError, ValueError) as exc:
            category = classify_failure(str(exc))
            raise TurnError(f"transport failure ({category})", category=category) from exc
        self._new_session(bridge)

    def _new_session(self, bridge: dict[str, Any] | None, resume_id: str | None = None) -> None:
        """session/new (or session/resume of *resume_id*), echoes, gate, prompt enabled: the
        per-session half of the open sequence."""
        spec, transport = self.spec, self.transport
        try:
            servers = [bridge] if bridge is not None else []
            if resume_id is None:
                created = transport.new_session(self._tmp.name, servers)
                session_id = created.get("sessionId") if isinstance(created, dict) else None
            else:
                created = transport.resume_session(resume_id, self._tmp.name, servers)
                session_id = resume_id
            if not isinstance(session_id, str) or not session_id:
                raise TurnError("session/new returned no session id")
            created = created if isinstance(created, dict) else {}
            self.session_id, self._cost_seen = session_id, None
            transport.policy.set_expected_session(session_id)
            options = created.get("configOptions") if isinstance(created, dict) else None
            available = (
                {o.get("id") for o in options if isinstance(o, dict)} if isinstance(options, list) else set()
            )
            if "agent" not in available:
                raise TurnError(
                    f"agent config option unavailable for agent {spec.agent!r}",
                    gate_reason="agent_unavailable",
                )
            # Echoes FIRST, gate SECOND (same order and reason as TurnClient).
            for config_id, expected in (
                ("agent", spec.agent),
                ("mode", "ask"),
                ("model", spec.model),
                ("thinking", spec.thinking),
            ):
                echoed = _config_value(transport.set_config(session_id, config_id, expected), config_id)
                self.echoes[config_id] = echoed
                if echoed != expected:
                    raise TurnError(
                        f"config echo mismatch for {config_id}: expected {expected!r}",
                        gate_reason="config_echo_mismatch",
                    )
            if getattr(self, "gate", None) is None:
                try:
                    self._stored_fingerprint = load_fingerprint(self.fingerprint_path)
                except (ValueError, OSError) as exc:
                    raise TurnError(
                        "stored account fingerprint invalid", gate_reason="account_changed"
                    ) from exc
                self.gate = AccountGate(
                    self._read_account, stored_fingerprint=self._stored_fingerprint, clock=self._clock
                )
            self.decision = self._require_gate()
            _note_context_window(spec.model, transport.client.notifications)
            transport.enable_prompt()
        except TurnError:
            raise
        except (AcpError, OSError, RuntimeError, ValueError) as exc:
            category = classify_failure(str(exc))
            raise TurnError(f"transport failure ({category})", category=category) from exc

    def _read_account(self) -> tuple[dict[str, Any], dict[str, Any]]:
        assert self.session_id is not None
        return self.transport.identity(self.session_id), self.transport.account(self.session_id)

    def _require_gate(self) -> GateDecision:
        decision = self.gate.check()
        if not decision.allow:
            raise TurnError(f"account gate refused: {decision.reason}", gate_reason=decision.reason)
        if self._stored_fingerprint is None and decision.fingerprint is not None:
            try:
                save_fingerprint(self.fingerprint_path, decision.fingerprint)
            except (ValueError, OSError) as exc:
                raise TurnError(
                    "failed to persist account fingerprint; turn not started", gate_reason=decision.reason
                ) from exc
            self._stored_fingerprint = decision.fingerprint
        return decision

    # -- use ----------------------------------------------------------------------------------
    @property
    def alive(self) -> bool:
        proc = self.transport.proc
        return not self.closed and proc is not None and proc.poll() is None

    def renew(self, resume_id: str | None = None) -> None:
        """Swap in a fresh ACP session in the same process: no spawn, same checks as an open.

        Used to hand a one-shot session (an auxiliary call) back as the spare; with *resume_id*,
        to reattach a session Vibe saved before a restart (``session/resume``). Caller holds
        ``lock``. Any failure closes the process."""
        if not self.alive:
            raise TurnError("session process is not running", category="crash")
        old, self.session_id = self.session_id, None
        try:
            if old is not None:
                self.transport.close_session(old)
            self.echoes = {}
            self._new_session(_thaw_bridge(self.spec.bridge_server), resume_id)
        except BaseException:
            self.close()
            raise
        self.opened_at = self.last_used = self._clock()

    def cached_account(self) -> tuple[dict[str, Any], dict[str, Any], float] | None:
        """The gate's last identity/account reads and their age in seconds (no ACP call)."""
        gate = self.gate
        return None if gate is None else gate.cached()

    @property
    def gate_age(self) -> float:
        last = getattr(self.gate, "_last_success", None)
        return float("inf") if last is None else self._clock() - last

    def refresh_gate(self) -> GateDecision:
        """Re-read identity + account now (non-billable). Caller holds ``lock``."""
        self.gate._last_success = None  # noqa: SLF001 -- force a fresh read through the cache
        self.decision = self.gate.check()
        return self.decision

    def prompt(
        self, text: str, *, timeout: float | None = None, busy_timeout_s: float = 30.0,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> SessionReply:
        """One billable ``session/prompt`` with only *text*. Caller holds ``lock``.

        *on_update* sees each ACP notification of this turn as it arrives (streaming).

        Any failure after the prompt was sent leaves the session unusable (``closed``):
        the caller discards it, never retries on it.
        """
        _validate_prompt_text(text)
        if not self.alive:
            raise TurnError("session process is not running", category="crash")
        decision = self._require_gate()
        slots = _slots_for(str(self.spec.vibe_home.resolve()))
        if not slots.acquire(timeout=busy_timeout_s):
            raise TurnError("account gate refused: busy (concurrent turn limit)", gate_reason="busy")
        client = self.transport.client
        try:
            start = len(client.notifications)
            began = self._clock()
            client.on_notification = on_update
            try:
                result = self.transport.prompt(self.session_id, text, timeout=timeout or self.spec.timeout)
            except BaseException as exc:
                client.on_notification = None
                self.close()
                if isinstance(exc, (AcpError, OSError, RuntimeError)):
                    category = classify_failure(str(exc))
                    raise TurnError(f"transport failure ({category})", category=category) from exc
                raise
            client.on_notification = None
            ended = self._clock()
            updates = client.notifications[start:]
            times = client.notification_times[start:]
            ttft = next(
                (
                    t - began
                    for n, t in zip(updates, times, strict=False)
                    if ((n.get("params") or {}).get("update") or {}).get("sessionUpdate")
                    == "agent_message_chunk"
                ),
                None,
            )
            reply_text, usage_update, tool_calls = _collect_prompt_updates(updates)
            cost = self._turn_cost(client.notifications[:start], updates)
            tools = _tool_timeline(updates, times)
            _note_context_window(self.spec.model, updates)
            # A long-lived session must not grow without bound; the policy only needs this turn's.
            del client.notifications[:], client.notification_times[:]
        finally:
            slots.release()
        self.last_used = self._clock()
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else (usage_update or {})
        stop = result.get("stopReason") if isinstance(result.get("stopReason"), str) else None
        return SessionReply(reply_text, usage, tool_calls, stop, ended - began, ttft, decision, tools, cost)

    def _turn_cost(self, before: list[dict[str, Any]], updates: list[dict[str, Any]]) -> float | None:
        """The rise of Vibe's cumulative charge since the last turn; a lower reading is a meter that
        restarted. Vibe sends its last reading of a turn after the reply, so that part is counted with
        the next turn: per-turn figures can shift by one turn, the session total does not."""
        reading = _cost_reading([*before, *updates], self.session_id)
        if reading is None:  # no new reading: no charge, or none ever (no price published)
            return None if self._cost_seen is None else 0.0
        seen = self._cost_seen
        if seen is None:  # first turn: what Vibe reported at open (a resumed session's past) is not ours
            seen = _cost_reading(before, self.session_id) or 0.0
        self._cost_seen = reading
        return round(reading - seen if reading >= seen else reading, 6)

    def cancel(self) -> bool:
        """Ask Vibe to stop the running prompt. Called WITHOUT ``lock`` (from another thread).

        Returns False if there was nothing to send to. The prompt call then returns with
        stopReason ``cancelled``; the caller decides what to keep."""
        session_id = self.session_id
        if session_id is None or not self.alive:
            return False
        try:
            self.transport.cancel(session_id)
        except (AcpError, OSError, RuntimeError):
            return False
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.session_id is not None:
            try:
                self.transport.close_session(self.session_id)
            except Exception:
                pass
        try:
            self.transport.close()  # kills the process group and reaps the child
        except Exception:
            pass
        self._tmp.cleanup()


def profile_hook_command(vibe_home: Path, model: str) -> str:
    """The hook command line TurnClient writes into the generated profile."""
    return shlex.join(
        ["python3", str(vibe_home / "hooks" / "hmv_hook.py"), str(vibe_home / "hooks.log"), model, "mcp_"]
    )


class PoolFull(Exception):
    """Every slot holds a busy conversation: the caller should use the per-turn path."""


@dataclass
class Conversation:
    key: str
    session: PersistentSession | None = None
    state: dict[str, Any] = field(default_factory=dict)  # owned by the caller (e.g. message digests)
    busy: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_used: float = 0.0


class SessionPool:
    """Conversations -> persistent sessions, plus one pre-warmed spare.

    At most ``max_sessions`` conversation processes plus one spare exist; a new
    conversation waits up to ``full_wait_s`` for a slot when all are busy. A session
    that needs a spare waits for one being built instead of starting a second cold
    process. ``borrow`` lends the spare for a one-shot call (Hermes' auxiliary
    calls) and takes it back with a fresh ACP session. A reaper thread closes
    conversations idle for ``idle_s``, refreshes the gate of idle sessions older
    than ``gate_refresh_s``, recycles a spare older than ``spare_max_age_s`` and
    rebuilds the spare. ``shutdown`` closes everything (busy sessions as soon as
    their turn ends).
    """

    def __init__(
        self,
        *,
        max_sessions: int = 3,
        spare: bool = True,
        idle_s: float = 600.0,
        full_wait_s: float = 30.0,
        spare_max_age_s: float = 3600.0,
        gate_refresh_s: float = 240.0,
        reap_interval_s: float = 15.0,
        factory: Callable[[SessionSpec], PersistentSession] = PersistentSession,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable[..., None] | None = None,
    ) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self.spare_enabled = spare
        self.idle_s, self.spare_max_age_s, self.full_wait_s = idle_s, spare_max_age_s, full_wait_s
        self.gate_refresh_s, self.reap_interval_s = gate_refresh_s, reap_interval_s
        self._factory, self._clock = factory, clock
        self._on_event = on_event or (lambda **_: None)
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)  # spare ready/failed, conversation released
        self._conversations: dict[str, Conversation] = {}
        self._spare: PersistentSession | None = None
        self._spare_spec: SessionSpec | None = None
        self._spare_building = False
        self._building_spec: SessionSpec | None = None
        self._spare_lent = 0  # spares out on an auxiliary call: they come back renewed
        self._spare_renewing = 0  # of those, the ones whose call is done and are being renewed
        self._closed = False
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None

    # -- lifecycle ----------------------------------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        with self._lock:
            if self._reaper is None and not self._closed:
                self._reaper = threading.Thread(
                    target=self._reap_loop, name="hmv-session-reaper", daemon=True
                )
                self._reaper.start()

    def prewarm(self, spec: SessionSpec) -> None:
        """Remember *spec* as the spare's shape and build the spare in the background."""
        with self._lock:
            if self._spare_spec != spec and self._spare is not None:
                stale, self._spare = self._spare, None
                threading.Thread(target=stale.close, daemon=True).start()
            self._spare_spec = spec
        self.start()
        self._ensure_spare()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            self._changed.notify_all()
            spare, self._spare = self._spare, None
            idle = [c for c in self._conversations.values() if not c.busy]
            for conv in idle:
                self._conversations.pop(conv.key, None)
        for session in ([spare] if spare else []) + [c.session for c in idle if c.session]:
            session.close()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "conversations": len(self._conversations),
                "busy": sum(c.busy for c in self._conversations.values()),
                "spare": int(self._spare is not None),
            }

    # -- conversations ------------------------------------------------------------------------
    @contextmanager
    def conversation(self, key: str) -> Iterator[Conversation]:
        """Hold *key*'s conversation exclusively (same-conversation calls queue here).

        Raises ``PoolFull`` when a new conversation would exceed ``max_sessions`` and
        every existing one is busy.
        """
        evicted: PersistentSession | None = None
        deadline = time.monotonic() + self.full_wait_s
        with self._lock:
            while True:
                if self._closed:
                    raise PoolFull("pool is shut down")
                conv = self._conversations.get(key)
                if conv is not None or len(self._conversations) < self.max_sessions:
                    break
                idle = [c for c in self._conversations.values() if not c.busy]
                if idle:
                    oldest = min(idle, key=lambda c: c.last_used)
                    self._conversations.pop(oldest.key)
                    evicted = oldest.session
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolFull("all sessions busy")
                self._changed.wait(remaining)  # a busy conversation finishing frees a slot
            if conv is None:
                conv = Conversation(key, last_used=self._clock())
                self._conversations[key] = conv
            conv.busy = True
        if evicted is not None:
            self._on_event(event="evicted")
            evicted.close()
        conv.lock.acquire()
        try:
            yield conv
        finally:
            conv.last_used = self._clock()
            conv.lock.release()
            with self._lock:
                conv.busy = False
                drop = self._closed or self._conversations.get(key) is not conv
                if self._closed:
                    self._conversations.pop(key, None)
                self._changed.notify_all()
            if drop and conv.session is not None:
                conv.session.close()
                conv.session = None

    def open_session(self, conv: Conversation, spec: SessionSpec) -> str:
        """Give *conv* a fresh session (spare if it matches, else a cold open). Returns the mode."""
        if conv.session is not None:
            conv.session.close()
            conv.session = None
        session = self._take_spare(spec, wait_s=spec.timeout)
        mode = "spare"
        if session is None:
            mode = "cold"
            session = self._factory(spec)
        conv.session = session
        self._ensure_spare()
        return mode

    @contextmanager
    def borrow(self, spec: SessionSpec) -> Iterator[tuple[PersistentSession, str]]:
        """Lend a session for ONE call (e.g. a summary): the spare if there is one, else cold.

        Afterwards the process goes back as the spare with a fresh ACP session (``renew``),
        so nothing of the call leaks into later use; a failed call closes it."""
        with self._lock:
            if self._closed:
                raise PoolFull("pool is shut down")
        session = self._take_spare(spec, wait_s=spec.timeout)
        mode = "spare"
        if session is None:
            mode = "cold"
            session = self._factory(spec)
        with self._lock:
            self._spare_lent += 1
        ok = False
        try:
            yield session, mode
            ok = True
        finally:
            if ok and session.alive:
                with self._lock:
                    self._spare_renewing += 1  # before the thread runs, so a taker right away waits
                threading.Thread(
                    target=self._take_back, args=(session,), name="hmv-session-renew", daemon=True
                ).start()
            else:
                session.close()
                with self._lock:
                    self._spare_lent -= 1
                self._ensure_spare()

    def account_snapshot(self, max_age_s: float) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Identity + account from a live session's gate (no process start), or None.

        Prefers a read at most *max_age_s* old; otherwise refreshes one idle session."""
        with self._lock:
            sessions = [self._spare] + [c.session for c in self._conversations.values()]
            idle = {id(c.session) for c in self._conversations.values() if not c.busy}
            idle.add(id(self._spare))
        live = [x for x in sessions if x is not None and x.alive]
        for session in live:
            cached = session.cached_account()
            if cached is not None and cached[2] <= max_age_s:
                return cached[0], cached[1]
        for session in live:
            if id(session) not in idle or not session.lock.acquire(blocking=False):
                continue
            try:
                session.refresh_gate()
                cached = session.cached_account()
            except Exception:
                cached = None
            finally:
                session.lock.release()
            if cached is not None:
                return cached[0], cached[1]
        return None

    def discard(self, conv: Conversation) -> None:
        """Close *conv*'s session (after a failure or a history mismatch)."""
        if conv.session is not None:
            conv.session.close()
            conv.session = None

    # -- spare / reaper -----------------------------------------------------------------------
    def _take_spare(self, spec: SessionSpec, *, wait_s: float) -> PersistentSession | None:
        """Hand out the spare if it matches *spec*; wait for one being built for *spec*."""
        deadline = time.monotonic() + wait_s
        stale: list[PersistentSession] = []
        taken: PersistentSession | None = None
        with self._lock:
            self._spare_spec = spec  # the shape the next spare is built for
            while not self._closed:
                spare = self._spare
                if spare is not None:
                    self._spare = None
                    if spare.spec == spec and spare.alive:
                        taken = spare
                        break
                    stale.append(spare)
                # a spare being built or renewed is seconds away: cheaper than a cold start
                if not ((self._spare_building and self._building_spec == spec) or self._spare_renewing):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)
        for session in stale:
            session.close()
        return taken

    def _ensure_spare(self) -> None:
        with self._lock:
            if (
                not self.spare_enabled
                or self._closed
                or self._spare is not None
                or self._spare_building
                or self._spare_lent
                or self._spare_spec is None
            ):
                return
            self._spare_building = True
            spec = self._building_spec = self._spare_spec
        threading.Thread(
            target=self._build_spare, args=(spec,), name="hmv-session-spare", daemon=True
        ).start()

    def _build_spare(self, spec: SessionSpec) -> None:
        began = self._clock()
        session: PersistentSession | None = None
        try:
            session = self._factory(spec)
        except Exception as exc:
            self._on_event(
                event="spare_failed",
                error=type(exc).__name__,
                reason=getattr(exc, "gate_reason", None) or getattr(exc, "category", None),
            )
        finally:
            with self._lock:
                self._spare_building = False
                self._building_spec = None
                keep = self._offer_spare_locked(session, spec)
        if session is not None and not keep:
            session.close()
        elif session is not None:
            self._on_event(event="spare_ready", setup_s=round(self._clock() - began, 2))

    def _offer_spare_locked(self, session: PersistentSession | None, spec: SessionSpec) -> bool:
        """Install *session* as the spare if the slot is free and the shape still wanted."""
        keep = (
            session is not None
            and not self._closed
            and self._spare is None
            and self._spare_spec == spec
        )
        if keep:
            self._spare = session
        self._changed.notify_all()
        return keep

    def _take_back(self, session: PersistentSession) -> None:
        """A lent session comes back as the spare with a fresh ACP session."""
        began = self._clock()
        keep = False
        try:
            with session.lock:
                session.renew()
        except Exception as exc:
            self._on_event(event="renew_failed", error=type(exc).__name__)
        else:
            with self._lock:
                keep = self._offer_spare_locked(session, session.spec)
        finally:
            with self._lock:
                self._spare_lent -= 1
                self._spare_renewing -= 1
                self._changed.notify_all()
        if keep:
            self._on_event(event="spare_renewed", setup_s=round(self._clock() - began, 2))
        else:
            session.close()
            self._ensure_spare()

    def _reap_loop(self) -> None:
        while not self._stop.wait(self.reap_interval_s):
            try:
                self.reap()
            except Exception:  # the reaper must survive anything a session throws
                logger.exception("hmv session reaper pass failed")

    def reap(self) -> None:
        """One reaper pass (public for tests)."""
        now = self._clock()
        to_close: list[PersistentSession] = []
        to_refresh: list[PersistentSession] = []
        with self._lock:
            for conv in list(self._conversations.values()):
                if conv.busy:
                    continue
                dead = conv.session is not None and not conv.session.alive
                if now - conv.last_used > self.idle_s or dead:
                    self._conversations.pop(conv.key)
                    if conv.session is not None:
                        to_close.append(conv.session)
                    self._on_event(event="reaped", reason="dead" if dead else "idle")
                elif conv.session is not None and conv.session.gate_age > self.gate_refresh_s:
                    to_refresh.append(conv.session)
            spare = self._spare
            if spare is not None and (not spare.alive or now - spare.opened_at > self.spare_max_age_s):
                self._spare = None
                to_close.append(spare)
                self._on_event(event="spare_recycled")
            elif spare is not None and spare.gate_age > self.gate_refresh_s:
                to_refresh.append(spare)
        for session in to_close:
            session.close()
        for session in to_refresh:
            if not session.lock.acquire(blocking=False):
                continue  # in use: its turn re-checks the gate anyway
            try:
                if not session.refresh_gate().allow:
                    session.close()
            except Exception:
                session.close()
            finally:
                session.lock.release()
        self._ensure_spare()
