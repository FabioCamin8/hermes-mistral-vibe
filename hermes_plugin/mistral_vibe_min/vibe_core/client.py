"""M3 turn client: one completion = one gated Vibe ACP turn (offline-testable).

Permission-request shape verified in the installed stock 3.2.1 package
(read-only, site-packages):

- ``vibe/acp/agent.py:1171-1181``: for a main-session callback the agent sends
  ``session/request_permission`` with ``toolCall=ToolCallUpdate(tool_call_id=...)``
  only (no title/kind); for a sub-agent callback it sends
  ``permission_tool_call(...)`` which does carry title/kind
  (``vibe/acp/session_updates.py:393-403``). The wire aliases are camelCase
  (``acp/schema.py:5194`` ``toolCallId``, ``acp/schema.py:5462-5467``
  ``params.toolCall`` / ``params.options``).
- Streamed ``session/update`` notifications carry
  ``sessionUpdate="tool_call"`` with ``toolCallId``/``title``/``kind``
  (``session_updates.py:378-390``); ``_TOOL_KINDS`` (:103) maps plain tool
  calls to kind ``"other"``, shell to ``"execute"``, file read to ``"read"``.
- Permission options are built in ``vibe/acp/utils.py:59`` from
  ``ToolOption`` values whose ids include ``"allow_once"`` (kind
  ``"allow_once"``) and ``"reject_once"``.

Policy consequence: a main-session permission request alone proves nothing
about the tool; the evidence must come from the already-streamed
``tool_call`` notification correlated by ``toolCallId`` **and** session, whose
``_meta`` carries structured ``tool_name``/``effect_kind``
(``session_updates._effect_meta``). ``TurnPolicy`` therefore allows
``allow_once`` only for a same-session correlated call whose structured tool
name is exactly one of the bridge tools on the configured bridge server
(effect kind ``tool``, rawInput present), falling back to the exact
``mcp_<server>.`` title prefix with kind ``other`` when no ``_meta`` exists.
Everything else -- no correlation, foreign server, any other kind -- is
denied (cancelled), and a hook refusal is definitive (never falls through
to a wholesale allow policy). Ids are also accepted from
``params.toolCallId`` / ``params.tool_call_id`` /
``params.toolCall.toolCallId`` (and snake_case ``toolCall`` spellings) for
robustness against fake/older shapes.

Billable discipline: ``TurnClient`` is inert unless ``allow_billable=True``
(product boundary opt-in). Development runs go through ``run_dev_turn``,
which enforces the D15 latches (``HMV_OK_BILLABLE=yes``), a per-run label,
and the DeepSeek-only model pin before anything is spawned. The account
gate runs AFTER agent/mode/model/thinking selection: in 3.2.1
``_account/read`` depends on the active configuration, so the gate must
judge the configuration that will actually execute the prompt.
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .acp import AcpClient, AcpError
from .failures import classify_failure
from .gate import AccountGate, GateRefused, load_fingerprint, save_fingerprint
from .profiles import BRIDGE_TOOL_NAMES, HOOK_SCRIPT, write_profile
from .runtime import bytecode_cache_dir, scrub_env

DEFAULT_MODEL = "deepseek-v4-1-flash-1017"
DEFAULT_TIMEOUT = 300.0


class TurnError(RuntimeError):
    """A refused/failed turn: carries a coarse failure category and gate reason."""

    def __init__(
        self,
        message: str,
        *,
        category: str | None = None,
        gate_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category or classify_failure(message)
        self.gate_reason = gate_reason
        self.reason = gate_reason


@dataclass(frozen=True)
class TurnResult:
    text: str
    stop_reason: str | None
    usage: dict[str, Any] | None
    usage_update: dict[str, Any] | None
    tool_calls: list[dict[str, Any]]
    gate_allow: bool
    gate_reason: str
    gate_payg_state: str
    gate_usage_percentage: float | None
    session_id: str
    model: str
    thinking: str
    agent: str
    mode: str
    echoes: dict[str, Any]
    diagnostics: list[dict[str, Any]]
    label: str | None = None

    @property
    def gate(self) -> dict[str, Any]:
        return {
            "allow": self.gate_allow,
            "reason": self.gate_reason,
            "payg_state": self.gate_payg_state,
            "usage_percentage": self.gate_usage_percentage,
        }

    @property
    def payg_state(self) -> str:
        return self.gate_payg_state


def _update_of(notification: object) -> dict[str, Any] | None:
    if not isinstance(notification, dict):
        return None
    params = notification.get("params")
    update = params.get("update") if isinstance(params, dict) else None
    return update if isinstance(update, dict) else None


def _tool_call_id_of(update: dict[str, Any]) -> str | None:
    for key in ("toolCallId", "tool_call_id"):
        value = update.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _seen_tool_calls(
    notifications: list[dict[str, Any]], session_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """toolCallId -> evidence merged from streamed tool_call updates.

    Only updates belonging to `session_id` count when it is known: a tool
    call streamed for another session must never authorize this session's
    permission request (review round 3). Evidence recorded per call: title,
    kind, structured `_meta` ({tool_name, effect_kind} from 3.2.1
    session_updates._effect_meta) and whether rawInput was a dict.
    """
    seen: dict[str, dict[str, Any]] = {}
    for notification in notifications:
        update = _update_of(notification)
        if update is None or update.get("sessionUpdate") not in {"tool_call", "tool_call_update"}:
            continue
        if session_id is not None:
            params = notification.get("params")
            owner = params.get("sessionId") if isinstance(params, dict) else None
            if isinstance(owner, str) and owner != session_id:
                continue
        call_id = _tool_call_id_of(update)
        if call_id is None:
            continue
        record = seen.setdefault(call_id, {"tool_call_id": call_id})
        for key in ("title", "kind", "name"):
            if isinstance(update.get(key), str):
                record[key] = update[key]
        raw_input = update.get("rawInput")
        if isinstance(raw_input, dict) and isinstance(raw_input.get("name"), str):
            record["name"] = raw_input["name"]
        record["has_raw_input"] = isinstance(raw_input, dict)
        meta = None
        for key in ("_meta", "fieldMeta", "field_meta"):
            if isinstance(update.get(key), dict):
                meta = update[key]
                break
        if meta is not None:
            if isinstance(meta.get("tool_name"), str):
                record["meta_tool_name"] = meta["tool_name"]
            if isinstance(meta.get("effect_kind"), str):
                record["meta_effect_kind"] = meta["effect_kind"]
    return seen


def _permission_tool_call_id(params: object) -> str | None:
    if not isinstance(params, dict):
        return None
    for key in ("toolCallId", "tool_call_id"):
        value = params.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("toolCall", "tool_call"):
        tool_call = params.get(key)
        if isinstance(tool_call, dict):
            call_id = _tool_call_id_of(tool_call)
            if call_id is not None:
                return call_id
    return None


def _allow_once_option_id(options: list[Any]) -> str | None:
    for option in options:
        if isinstance(option, dict) and option.get("kind") == "allow_once":
            option_id = option.get("optionId")
            return option_id if isinstance(option_id, str) and option_id else None
    for option in options:
        if isinstance(option, dict) and option.get("optionId") == "allow_once":
            return "allow_once"
    return None


class TurnPolicy:
    """Structured permission policy: allow-once only for correlated MCP bridge calls.

    Callable as the ``AcpClient`` permission hook ``(params, options)``.
    Every decision is appended to ``diagnostics`` (also read back via
    ``TurnClient.diagnostics``). Fail-closed: any doubt denies.
    """

    def __init__(
        self,
        notifications_provider: Callable[[], list[dict[str, Any]]] | list[dict[str, Any]] | None = None,
        *,
        bridge_server_name: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self._observed: list[dict[str, Any]] = []
        self._notifications_provider: Callable[[], list[dict[str, Any]]] | None = None
        if isinstance(notifications_provider, list):
            self._observed = list(notifications_provider)
        elif notifications_provider is not None:
            self._notifications_provider = notifications_provider
        self._bridge_server_name = bridge_server_name
        self._session_id = session_id
        self.diagnostics: list[dict[str, Any]] = []
        self._seen: dict[str, dict[str, Any]] = {}

    def set_expected_session(self, session_id: str | None) -> None:
        self._session_id = session_id

    def set_bridge_server_name(self, name: str | None) -> None:
        self._bridge_server_name = name

    def set_notifications_provider(
        self, provider: Callable[[], list[dict[str, Any]]] | None
    ) -> None:
        self._notifications_provider = provider

    def observe_notifications(self, notifications: list[dict[str, Any]]) -> None:
        if isinstance(notifications, list):
            self._observed = list(notifications)
            self._seen = _seen_tool_calls(self._observed, self._session_id)

    def _refresh_seen(self) -> None:
        notifications: object = self._observed
        if self._notifications_provider is not None:
            try:
                notifications = self._notifications_provider()
            except Exception:
                return
        if isinstance(notifications, list):
            self._seen = _seen_tool_calls(notifications, self._session_id)

    def __call__(self, params: dict[str, Any], options: list[Any]) -> str | None:
        try:
            return self._decide(params, options)
        except Exception:
            self.diagnostics.append(
                {
                    "tool_call_id": None,
                    "title": None,
                    "kind": None,
                    "source": None,
                    "decision": "deny",
                    "allow": False,
                    "optionId": None,
                    "outcome": "cancelled",
                    "reason": "policy_error",
                }
            )
            return None

    def decide(self, params: dict[str, Any], options: list[Any]) -> str | None:
        return self(params, options)

    def permission_hook(self, params: dict[str, Any], options: list[Any]) -> str | None:
        return self(params, options)

    def _decide(self, params: dict[str, Any], options: list[Any]) -> str | None:
        self._refresh_seen()
        params = params if isinstance(params, dict) else {}
        options = options if isinstance(options, list) else []
        call_id = _permission_tool_call_id(params)
        correlated = self._seen.get(call_id) if call_id is not None else None
        title = correlated.get("title") if correlated else None
        kind = correlated.get("kind") if correlated else None
        allow_option = _allow_once_option_id(options)
        # Evidence, strongest first: structured _meta from the streamed
        # update (exact bridge tool name + TOOL effect kind + rawInput dict),
        # then the legacy title/kind fallback (same exact server prefix).
        # A foreign MCP namespace, another session's update, or a missing
        # bridge server name can never authorize.
        server = (
            re.sub(r"[^A-Za-z0-9_$]", "_", self._bridge_server_name)
            if isinstance(self._bridge_server_name, str) and self._bridge_server_name
            else None
        )
        prefix = f"mcp_{server}." if server else None
        meta_name = correlated.get("meta_tool_name") if correlated else None
        meta_kind = correlated.get("meta_effect_kind") if correlated else None
        has_raw = bool(correlated and correlated.get("has_raw_input"))
        structured = (
            correlated is not None
            and prefix is not None
            and isinstance(meta_name, str)
            and any(meta_name == f"{prefix}{tool}" for tool in BRIDGE_TOOL_NAMES)
            and meta_kind == "tool"
            and has_raw
        )
        legacy_title = (
            correlated is not None
            and meta_name is None
            and prefix is not None
            and isinstance(title, str)
            and title.startswith(prefix)
            and kind == "other"
            and has_raw
        )
        allowed = bool(structured or legacy_title)
        chosen = allow_option if allowed else None
        if allowed and chosen is None:
            reason = "allow_once_not_offered"
        elif chosen is not None:
            reason = "mcp_bridge_tool_call"
        elif correlated is None:
            reason = "no_correlated_tool_call"
        elif prefix is None:
            reason = "no_bridge_server_configured"
        elif meta_name is not None and not structured:
            reason = "meta_not_bridge_tool"
        elif not (isinstance(title, str) and title.startswith(prefix)):
            reason = "tool_title_not_mcp_bridge"
        else:
            reason = "tool_kind_not_other"
        self.diagnostics.append(
            {
                "tool_call_id": call_id,
                "title": title,
                "kind": kind,
                "name": correlated.get("name") if correlated else None,
                "meta_tool_name": meta_name,
                "source": "notification" if correlated is not None else None,
                "decision": "allow_once" if chosen is not None else "deny",
                "allow": chosen is not None,
                "optionId": chosen,
                "outcome": "selected" if chosen is not None else "cancelled",
                "reason": reason,
            }
        )
        return chosen


class Transport(Protocol):
    notifications: list[dict[str, Any]]

    def start(self) -> dict[str, Any]: ...
    def initialize(self) -> dict[str, Any]: ...
    def auth_status(self) -> dict[str, Any]: ...
    def new_session(
        self, cwd: str, mcp_servers: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]: ...
    def set_config(self, session_id: str, config_id: str, value: object) -> dict[str, Any]: ...
    def identity(self, session_id: str) -> dict[str, Any]: ...
    def account(self, session_id: str) -> dict[str, Any]: ...
    def prompt(
        self, session_id: str, prompt_text: str, timeout: float | None = None
    ) -> dict[str, Any]: ...
    def close_session(self, session_id: str) -> dict[str, Any]: ...
    def close(self) -> None: ...
    def enable_prompt(self) -> None: ...


class AcpTransport:
    """Transport protocol over the real ``AcpClient`` (spawned in ``start``)."""

    def __init__(
        self,
        command: list[str] | str | None = None,
        *,
        vibe_home: str | Path,
        cwd: str | Path,
        timeout: float = DEFAULT_TIMEOUT,
        policy: Any = None,
    ) -> None:
        if command is None:
            argv: list[str] = ["vibe-acp"]
        elif isinstance(command, str):
            argv = [command]
        else:
            argv = list(command)
        if not argv:
            raise ValueError("command argv must not be empty")
        self.command = argv
        self.timeout = float(timeout)
        extra = {"GIT_PYTHON_GIT_EXECUTABLE": os.environ.get("GIT_PYTHON_GIT_EXECUTABLE", "/usr/bin/git")}
        pycache = bytecode_cache_dir()
        if pycache is not None:
            extra["PYTHONPYCACHEPREFIX"] = pycache
        env = scrub_env(os.environ, vibe_home=str(vibe_home), extra=extra)
        self.policy = policy if policy is not None else TurnPolicy()
        setter = getattr(self.policy, "set_notifications_provider", None)
        if callable(setter):
            setter(lambda: self._client.notifications if getattr(self, "_client", None) else [])
        self._client = AcpClient(
            argv,
            env=env,
            cwd=str(cwd),
            timeout=self.timeout,
            permission_policy="cancel",
            permission_hook=self.policy if callable(self.policy) else None,
        )

    @property
    def client(self) -> AcpClient:
        return self._client

    @property
    def acp_client(self) -> AcpClient:
        return self._client

    @property
    def proc(self) -> Any:
        return self._client.proc

    @property
    def notifications(self) -> list[dict[str, Any]]:
        return self._client.notifications

    @property
    def diagnostics(self) -> list[dict[str, Any]]:
        diagnostics = getattr(self.policy, "diagnostics", None)
        return diagnostics if isinstance(diagnostics, list) else []

    def _raise_if_dead(self) -> None:
        proc = self._client.proc
        if proc is not None and proc.poll() is not None:
            raise AcpError(None, "ACP stdout closed")

    def start(self) -> dict[str, Any]:
        return self._client.start()

    def initialize(self) -> dict[str, Any]:
        return self.start()

    def auth_status(self) -> dict[str, Any]:
        return self._client.auth_status()

    def new_session(
        self, cwd: str, mcp_servers: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        return self._client.new_session(cwd, mcp_servers)

    def set_config(self, session_id: str, config_id: str, value: object) -> dict[str, Any]:
        return self._client.set_config(session_id, config_id, value)

    def identity(self, session_id: str) -> dict[str, Any]:
        self._raise_if_dead()
        return self._client.identity(session_id)

    def account(self, session_id: str) -> dict[str, Any]:
        self._raise_if_dead()
        return self._client.account(session_id)

    def prompt(
        self,
        session_id: str | dict[str, Any],
        prompt_text: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if isinstance(session_id, dict):
            params = session_id
        else:
            params = {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": prompt_text}],
            }
        return self._client.request("session/prompt", params, timeout=timeout)

    def close_session(self, session_id: str) -> dict[str, Any]:
        self._raise_if_dead()
        return self._client.close_session(session_id)

    def resume_session(self, session_id: str, cwd: str, mcp_servers: list[dict[str, Any]]) -> dict[str, Any]:
        """ACP ``session/resume``: reattach a session Vibe saved, in this process (non-billable)."""
        self._raise_if_dead()
        return self._client.request(
            "session/resume", {"sessionId": session_id, "cwd": cwd, "mcpServers": mcp_servers}
        )

    def cancel(self, session_id: str) -> None:
        """ACP ``session/cancel`` (a notification): the running prompt ends with stopReason cancelled."""
        self._client.notify("session/cancel", {"sessionId": session_id})

    session_close = close_session

    def close(self) -> None:
        self._client.close()

    def enable_prompt(self) -> None:
        self._client.enable_prompt()


def _config_value(result: object, config_id: str) -> Any:
    if not isinstance(result, dict):
        return None
    options = result.get("configOptions")
    if isinstance(options, list):
        for option in options:
            if isinstance(option, dict) and option.get("id") == config_id:
                return option.get("currentValue")
    return None


def _collect_prompt_updates(
    notifications: list[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
    """Pattern of ``tests/drivers/acp_driver._prompt_updates``: text, usage_update, tool calls."""
    text: list[str] = []
    usage_update: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] = []
    for notification in notifications:
        update = _update_of(notification)
        if update is None:
            continue
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            chunk = content.get("text") if isinstance(content, dict) else update.get("text")
            if isinstance(chunk, str):
                text.append(chunk)
        elif kind == "tool_call":
            call: dict[str, Any] = {}
            call_id = _tool_call_id_of(update)
            if call_id is not None:
                call["tool_call_id"] = call_id
            for key in ("title", "kind"):
                if isinstance(update.get(key), str):
                    call[key] = update[key]
            if isinstance(update.get("name"), str):
                call["name"] = update["name"]
            raw_input = update.get("rawInput")
            if isinstance(raw_input, dict) and isinstance(raw_input.get("name"), str):
                call["name"] = raw_input["name"]
            tool_calls.append(call)
        elif kind == "usage_update":
            usage_update = {key: update[key] for key in ("used", "size", "cost", "_meta") if key in update}
    return "".join(text), usage_update, tool_calls


def _validate_prompt_text(prompt_text: object) -> str:
    """Refuse command/skill-shaped prompts on the NORMALIZED text.

    Vibe strips before recognizing a leading command, so the guard must see
    the stripped text: "  /help" is a command start, not a safe prompt.
    """
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        raise ValueError("prompt must be non-empty text")
    stripped = prompt_text.strip()
    if stripped.startswith("/"):
        raise ValueError("prompt must not start with '/' (Vibe command)")
    if stripped.startswith("$") and len(stripped) > 1 and (stripped[1].isalpha() or stripped[1] == "_"):
        raise ValueError("prompt must not start with a $skill invocation")
    return prompt_text


# G13 slots shared per Vibe home within this process: concurrent run_turn
# calls on DIFFERENT TurnClient instances for the same home still share the
# limit (cross-process remains a declared residual).
_SLOTS_LOCK = threading.Lock()
_SLOTS_BY_HOME: dict[str, threading.BoundedSemaphore] = {}


def _slots_for(home_key: str) -> threading.BoundedSemaphore:
    with _SLOTS_LOCK:
        return _SLOTS_BY_HOME.setdefault(home_key, threading.BoundedSemaphore(2))


@dataclass
class TurnClient:
    """One-turn client: profile (optional) -> spawn -> gate -> config echoes -> prompt.

    ``command`` defaults to ``["vibe-acp"]``; tests pass a ``fake_acp``
    launcher argv instead. The private empty session cwd is created here
    (0700, removed in ``finally``), never by the transport.
    """

    vibe_home: Path
    model: str = DEFAULT_MODEL
    thinking: str = "low"
    agent: str = "hermes"
    persona: str | None = None
    bridge_server: dict[str, Any] | None = None
    fingerprint_path: Path | None = None
    command: list[str] = field(default_factory=lambda: ["vibe-acp"])
    timeout: float = DEFAULT_TIMEOUT
    busy_timeout_s: float = 30.0
    # Inert by default: a turn is billable only when the caller (product
    # wiring or the dev entry point below) explicitly opts in. Dev entry
    # points must additionally enforce the D15 latches/label/model pin.
    allow_billable: bool = False
    label: str | None = None

    def __post_init__(self) -> None:
        self.vibe_home = Path(self.vibe_home)
        if not self.vibe_home.is_absolute():
            # A relative home would resolve against the child's temp cwd in
            # the subprocess, silently pointing at the wrong account home.
            raise ValueError("vibe_home must be an absolute path")
        if self.fingerprint_path is None:
            self.fingerprint_path = self.vibe_home.parent / ".hmv-identity-fingerprint"
        else:
            self.fingerprint_path = Path(self.fingerprint_path)
        if isinstance(self.command, str):
            self.command = [self.command]
        if not self.command:
            raise ValueError("command argv must not be empty")
        if self.bridge_server is not None and not isinstance(self.bridge_server, dict):
            raise ValueError("bridge_server must be a dict (one mcpServers entry) or None")
        self._last_transport: AcpTransport | None = None
        self._last_policy: Any = None
        # Instance-level G13 slot (cap 2, shared per home in-process): the
        # per-turn AccountGate cannot bound concurrent run_turn calls. The
        # >=80% usage reduction to 1 (tests/fixtures/gate.md G13) is not implemented
        # here; the cross-process limit remains open (SECURITY.md).
        self._slots = _slots_for(str(self.vibe_home.resolve()))

    @property
    def diagnostics(self) -> list[dict[str, Any]]:
        diagnostics = getattr(self._last_policy, "diagnostics", None)
        return list(diagnostics) if isinstance(diagnostics, list) else []

    @property
    def policy(self) -> Any:
        return self._last_policy

    @property
    def last_transport(self) -> AcpTransport | None:
        return self._last_transport

    # Alias spellings some callers may reach for.
    transport = last_transport

    def run_turn(self, prompt_text: str) -> TurnResult:
        _validate_prompt_text(prompt_text)
        if not self.allow_billable:
            raise TurnError(
                "billable not authorized: TurnClient.allow_billable is False",
                gate_reason="billable_not_authorized",
            )
        if not self._slots.acquire(timeout=self.busy_timeout_s):
            raise TurnError(
                "account gate refused: busy (concurrent turn limit)", gate_reason="busy"
            )
        try:
            return self._run_turn_inner(prompt_text)
        finally:
            self._slots.release()

    def _run_turn_inner(self, prompt_text: str) -> TurnResult:
        # Command injection (Vibe treats leading "/" prompts as commands):
        # refuse BEFORE writing any profile file or spawning anything.
        _validate_prompt_text(prompt_text)

        if self.persona is not None:
            hook_command = shlex.join(
                [
                    "python3",
                    str(self.vibe_home / "hooks" / "hmv_hook.py"),
                    str(self.vibe_home / "hooks.log"),
                    self.model,
                    "mcp_",
                ]
            )
            # Fail-closed: a foreign/symlinked profile file propagates, no prompt.
            write_profile(self.vibe_home, self.persona, hook_command, HOOK_SCRIPT)

        tmp_cwd = tempfile.TemporaryDirectory(prefix="hmv-turn-")
        cwd_path = Path(tmp_cwd.name)
        transport: AcpTransport | None = None
        session_id: str | None = None
        state = {"broken": False}

        def _set_and_verify(
            active: AcpTransport,
            config_id: str,
            expected: str,
            echoes: dict[str, Any],
            gate_reason: str,
        ) -> None:
            result = active.set_config(session_id, config_id, expected)  # type: ignore[arg-type]
            echoed = _config_value(result, config_id)
            echoes[config_id] = echoed
            if echoed != expected:
                raise TurnError(
                    f"config echo mismatch for {config_id}: expected {expected!r}",
                    gate_reason=gate_reason,
                )

        try:
            bridge_name = (
                self.bridge_server.get("name") if isinstance(self.bridge_server, dict) else None
            )
            transport = AcpTransport(
                list(self.command),
                vibe_home=self.vibe_home,
                cwd=str(cwd_path),
                timeout=self.timeout,
                policy=TurnPolicy(bridge_server_name=bridge_name if isinstance(bridge_name, str) else None),
            )
            self._last_transport = transport
            self._last_policy = transport.policy

            transport.start()
            auth = transport.auth_status()
            if not isinstance(auth, dict) or auth.get("authenticated") is not True:
                raise TurnError("not signed in: _auth/status did not report authenticated")

            created = transport.new_session(
                str(cwd_path), [self.bridge_server] if self.bridge_server is not None else []
            )
            candidate = created.get("sessionId") if isinstance(created, dict) else None
            if not isinstance(candidate, str) or not candidate:
                raise TurnError("session/new returned no session id")
            session_id = candidate
            setter = getattr(transport.policy, "set_expected_session", None)
            if callable(setter):
                setter(session_id)
            config_options = created.get("configOptions") if isinstance(created, dict) else None
            available_ids = {
                option.get("id")
                for option in config_options
                if isinstance(option, dict) and isinstance(option.get("id"), str)
            } if isinstance(config_options, list) else set()

            try:
                stored_fingerprint = load_fingerprint(self.fingerprint_path)  # type: ignore[arg-type]
            except (ValueError, OSError) as exc:
                raise TurnError(
                    "stored account fingerprint invalid", gate_reason="account_changed"
                ) from exc

            def reader() -> tuple[dict[str, Any], dict[str, Any]]:
                if state["broken"]:
                    raise AcpError(None, "ACP stdout closed")
                return transport.identity(session_id), transport.account(session_id)  # type: ignore[union-attr]

            gate = AccountGate(reader, stored_fingerprint=stored_fingerprint)
            # Config echoes FIRST, gate SECOND: in 3.2.1 `_account/read`
            # depends on the active configuration (app_server/_account.py),
            # so a gate read taken before selecting agent/model would judge
            # a different configuration than the one that runs the prompt.
            # (set_config is non-billable; its durable-config side effect is
            # contained by the per-profile VIBE_HOME.)
            echoes: dict[str, Any] = {}
            if "agent" in available_ids:
                _set_and_verify(transport, "agent", self.agent, echoes, "config_echo_mismatch")
            else:
                # Fail-closed: without the picker we cannot prove which agent
                # is active -- not even "default" (a single-agent home omits
                # the picker because that agent is active by construction,
                # but its identity is not evidenced on the wire here).
                raise TurnError(
                    f"agent config option unavailable for agent {self.agent!r}",
                    gate_reason="agent_unavailable",
                )
            _set_and_verify(transport, "mode", "ask", echoes, "config_echo_mismatch")
            _set_and_verify(transport, "model", self.model, echoes, "config_echo_mismatch")
            _set_and_verify(transport, "thinking", self.thinking, echoes, "config_echo_mismatch")

            try:
                with gate.turn() as decision:
                    if stored_fingerprint is None and decision.fingerprint is not None:
                        try:
                            save_fingerprint(self.fingerprint_path, decision.fingerprint)  # type: ignore[arg-type]
                        except (ValueError, OSError) as exc:
                            raise TurnError(
                                "failed to persist account fingerprint; turn not started",
                                gate_reason=decision.reason,
                            ) from exc

                    # Only now: gate allowed on the effective config and
                    # every echo verified.
                    transport.enable_prompt()

                    notification_start = len(transport.notifications)
                    try:
                        prompt_result = transport.prompt(
                            session_id, prompt_text, timeout=self.timeout
                        )
                    except BaseException:
                        state["broken"] = True
                        raise
                    updates = transport.notifications[notification_start:]
                    text, usage_update, tool_calls = _collect_prompt_updates(updates)
                    # Claimed-call repair (bounded, once): if the model wrote
                    # a tool call as TEXT markup instead of invoking the
                    # tool, re-ask once in the same session/gate context.
                    # Measured motivation: D3 corpus misses where the full
                    # correct JSON sits unexecuted in the reply text (M4).
                    if "<tool_call>" in text and not any(
                        str(call.get("title", "")).startswith("mcp_") for call in tool_calls
                    ):
                        try:
                            repair_result = transport.prompt(
                                session_id,
                                "You wrote a tool call as plain text instead of invoking it. "
                                "Call the required bridge tool now as a real tool invocation.",
                                timeout=self.timeout,
                            )
                        except BaseException:
                            state["broken"] = True
                            raise
                        repair_updates = transport.notifications[
                            notification_start + len(updates) :
                        ]
                        repair_text, repair_usage_update, repair_calls = _collect_prompt_updates(
                            repair_updates
                        )
                        if repair_calls:
                            tool_calls = tool_calls + repair_calls
                        if repair_text or repair_calls:
                            updates = updates + repair_updates
                            if repair_text:
                                text = repair_text
                            prompt_result = repair_result
                            if repair_usage_update is not None:
                                usage_update = repair_usage_update
                    result_usage = prompt_result.get("usage")
                    usage = result_usage if isinstance(result_usage, dict) else usage_update
                    return TurnResult(
                        text=text,
                        stop_reason=(
                            prompt_result.get("stopReason")
                            if isinstance(prompt_result.get("stopReason"), str)
                            else None
                        ),
                        usage=usage,
                        usage_update=usage_update,
                        tool_calls=tool_calls,
                        gate_allow=decision.allow,
                        gate_reason=decision.reason,
                        gate_payg_state=decision.payg_state,
                        gate_usage_percentage=decision.usage_percentage,
                        session_id=session_id,
                        model=self.model,
                        thinking=self.thinking,
                        agent=self.agent,
                        mode="ask",
                        echoes=dict(echoes),
                        diagnostics=list(transport.policy.diagnostics),
                        label=self.label,
                    )
            except GateRefused as exc:
                raise TurnError(
                    f"account gate refused: {exc.decision.reason}",
                    gate_reason=exc.decision.reason,
                ) from exc
        except TurnError:
            raise
        except (AcpError, OSError, RuntimeError) as exc:
            # Includes EOF/crash/timeout during prompt; teardown runs in
            # finally. Message stays generic: server error text is not
            # forwarded (it can embed paths/ids); category carries the class.
            category = classify_failure(str(exc))
            raise TurnError(f"transport failure ({category})", category=category) from exc
        finally:
            if session_id is not None and transport is not None:
                try:
                    transport.close_session(session_id)
                except Exception:
                    pass
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            try:
                tmp_cwd.cleanup()
            except Exception:
                pass


def run_dev_turn(prompt_text: str, *, label: str, **client_kwargs: Any) -> TurnResult:
    """Development entry point enforcing the D15 billable discipline.

    Latches (``HMV_OK_BILLABLE=yes``), a per-run ``label``, and the
    DeepSeek-only model pin are checked BEFORE any client is constructed or
    process spawned. The shipped product path must not use this helper; it
    opts in via ``TurnClient(allow_billable=True)`` at its own boundary.
    """
    if os.environ.get("HMV_OK_BILLABLE") != "yes":
        raise TurnError(
            "dev billable latch missing: set HMV_OK_BILLABLE=yes", gate_reason="billable_not_authorized"
        )
    if not isinstance(label, str) or not label.strip():
        raise TurnError("dev billable runs require a --label", gate_reason="billable_not_authorized")
    model = client_kwargs.get("model", DEFAULT_MODEL)
    if model != DEFAULT_MODEL:
        raise TurnError(
            f"dev billable runs are pinned to {DEFAULT_MODEL}", gate_reason="model_not_pinned"
        )
    client_kwargs["allow_billable"] = True
    client_kwargs["label"] = label.strip()
    return TurnClient(**client_kwargs).run_turn(prompt_text)
