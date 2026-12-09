import contextlib
import dataclasses
import importlib.util
import math
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_MISSING = object()
_PLUGIN_PATH = Path(__file__).parents[1] / "hermes_plugin" / "mistral_vibe_min" / "__init__.py"
_MODEL = "deepseek-v4-1-flash-1017"


def _ok_identity() -> dict[str, Any]:
    return {"id": "stub-user", "organization": {"id": "stub-org"}}


def _ok_account() -> dict[str, Any]:
    return {
        "status": "ready",
        "plan": {"kind": "chat", "title": "Student"},
        "apiKey": {"scope": "vibe"},
        "budget": {
            "usagePercentage": 20.0,
            "paygEnabled": False,
            "resetAt": "2027-01-01T00:00:00Z",
        },
    }


@pytest.fixture
def plugin(tmp_path: Any, monkeypatch: Any) -> Any:
    # Isolate the profile Vibe home + fingerprint file into tmp_path.
    monkeypatch.setenv("HMV_VIBE_HOME", str(tmp_path / "vibe-home"))
    names = (
        "agent",
        "agent.acp_client",
        "agent.account_usage",
        "providers",
        "providers.base",
        "vibe_core",
        "vibe_core.client",
        "_hmv_mistral_vibe_test",
    )
    saved = {name: sys.modules.get(name, _MISSING) for name in names}
    registered: list[Any] = []
    child_env = {
        "PATH": "/usr/bin",
        "MISTRAL_API_KEY": "dummy-mistral-value",
        "MISTRAL_TOKEN": "dummy-mistral-token",
        "MISTRAL_BASE_URL": "https://api.example.invalid/v1",
        "OPENAI_API_KEY": "dummy-openai-value",
        "OTHER_API_KEY": "dummy-other-value",
        "GITHUB_TOKEN": "dummy-github-value",
    }

    agent = ModuleType("agent")
    agent.__path__ = []
    acp = ModuleType("agent.acp_client")
    acp.subprocess = subprocess

    def acp_supported(command: str, args: list[str]) -> bool:
        return True

    def build_subprocess_env() -> dict[str, str]:
        return dict(child_env)

    acp._acp_supported = acp_supported
    acp._build_subprocess_env = build_subprocess_env

    def model_selection_request(
        session: dict[str, Any],
        requested_model: str,
        *,
        placeholder: str = "",
        disabled: Any,
    ) -> tuple[str, dict[str, str]] | None:
        option = next(
            (item for item in session.get("configOptions", []) if item.get("id") == "model"),
            None,
        )
        models = [item.get("value") for item in (option or {}).get("options", []) if not disabled(item)]
        if not session.get("sessionId") or requested_model == placeholder or requested_model not in models:
            return None
        return "session/set_config_option", {
            "sessionId": session["sessionId"],
            "configId": "model",
            "value": requested_model,
        }

    acp._model_selection_request = model_selection_request

    class ACPClient:
        placeholder_model = "acp"
        label = "ACP"
        unsupported_transport_hint = "unsupported"

        def __init__(self, *, api_key: str | None = None, base_url: str | None = None, **kwargs: Any) -> None:
            self.api_key = api_key or self.placeholder_model
            self.base_url = base_url or "acp://agent"
            self._acp_command = "vibe-acp"
            self._acp_args: list[str] = []
            self._acp_cwd = "/tmp"
            self._active_processes: set[Any] = set()
            self._active_process_lock = threading.Lock()
            self.is_closed = False
            self.session = {
                "sessionId": "stub-session",
                "configOptions": [
                    {"id": "model", "options": [{"value": _MODEL}]},
                ],
            }
            self.selection_result: Any = {"configOptions": [{"id": "model", "currentValue": _MODEL}]}
            self.identity_result: Any = _ok_identity()
            self.account_result: Any = _ok_account()
            self.methods: list[str] = []

        def model_entry_disabled(self, entry: dict[str, Any]) -> bool:
            return False

        @contextlib.contextmanager
        def _session(self, timeout_seconds: float, *, allow_file_requests: bool = True):
            def request(method: str, params: dict[str, Any], **kwargs: Any) -> Any:
                self.methods.append(method)
                if method == "_identity/read":
                    return self.identity_result
                if method == "_account/read":
                    return self.account_result
                if method == "session/prompt":
                    if "text_parts" in kwargs:
                        kwargs["text_parts"].append("stub answer")
                    return {"stopReason": "end_turn"}
                return self.selection_result

            yield self.session, request

    acp.ACPClient = ACPClient
    agent.acp_client = acp

    @dataclasses.dataclass(frozen=True)
    class _AccountUsageWindow:
        label: str
        used_percent: float | None = None
        reset_at: Any = None
        detail: str | None = None
        scope: str = "account"

    @dataclasses.dataclass(frozen=True)
    class _AccountUsageSnapshot:
        provider: str
        source: str
        fetched_at: Any
        title: str = "Account limits"
        plan: str | None = None
        windows: tuple[Any, ...] = ()
        details: tuple[str, ...] = ()
        unavailable_reason: str | None = None
        identity: Any = None
        raw: Any = None

    account_usage = ModuleType("agent.account_usage")
    account_usage.AccountUsageWindow = _AccountUsageWindow  # type: ignore[attr-defined]
    account_usage.AccountUsageSnapshot = _AccountUsageSnapshot  # type: ignore[attr-defined]
    agent.account_usage = account_usage  # type: ignore[attr-defined]

    providers = ModuleType("providers")
    providers.__path__ = []
    providers.register_provider = registered.append
    base = ModuleType("providers.base")

    class ProviderProfile:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    base.ProviderProfile = ProviderProfile
    providers.base = base
    sys.modules.update(
        {
            "agent": agent,
            "agent.acp_client": acp,
            "agent.account_usage": account_usage,
            "providers": providers,
            "providers.base": base,
        }
    )

    module_name = "_hmv_mistral_vibe_test"
    spec = importlib.util.spec_from_file_location(module_name, _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        module._real_assert_supported_agent_version = module._assert_supported_agent_version  # type: ignore[attr-defined]
        module._assert_supported_agent_version = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        # Default: vibe_core unimportable -> legacy Hermes-session path.
        # The TurnClient test below installs a fake vibe_core.client.
        sys.modules["vibe_core.client"] = None  # type: ignore[assignment]
        yield module, registered, child_env
    finally:
        for name, previous in saved.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def test_provider_registration_and_client(plugin: Any) -> None:
    module, registered, _ = plugin
    assert len(registered) == 1
    profile = registered[0]
    assert profile.name == "mistral-vibe"
    assert profile.display_name == "Mistral Vibe (ACP)"
    assert profile.auth_type == "external_process"
    assert profile.process_command == "vibe-acp"
    assert profile.process_command_env_vars == ("HMV_VIBE_ACP",)
    assert profile.base_url == "acp://mistral-vibe"
    assert profile.supports_model_listing is False
    assert profile.fallback_models == (_MODEL,)
    client = profile.create_client(api_key="placeholder", future_core_option=True)
    assert isinstance(client, module.VibeACPClient)


def test_child_environment_filters_keys_and_sets_git_path(plugin: Any) -> None:
    _, registered, child_env = plugin
    client = registered[0].create_client()
    env = client._build_child_env()
    assert "MISTRAL_API_KEY" not in env
    assert "MISTRAL_TOKEN" not in env
    assert "MISTRAL_BASE_URL" not in env
    assert "OPENAI_API_KEY" not in env
    assert "OTHER_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"] == "/usr/bin"
    assert env["VIBE_ENABLE_TELEMETRY"] == "false"
    assert env["GIT_PYTHON_GIT_EXECUTABLE"] == "/usr/bin/git"

    child_env["GIT_PYTHON_GIT_EXECUTABLE"] = "/custom/git"
    assert client._build_child_env()["GIT_PYTHON_GIT_EXECUTABLE"] == "/custom/git"


def test_child_environment_is_a_closed_allowlist(plugin: Any) -> None:
    _, registered, child_env = plugin
    child_env.update(
        {
            "HOME": "/home/stub-user",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "C",
            "LC_MESSAGES": "en_US.UTF-8",
            "TZ": "UTC",
            "TMPDIR": "/tmp/stub-tmp",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "SSL_CERT_FILE": "/etc/ssl/stub-cert.pem",
            "SSL_CERT_DIR": "/etc/ssl/stub-certs",
            "REQUESTS_CA_BUNDLE": "/etc/ssl/stub-cert.pem",
            "HTTPS_PROXY": "http://proxy.invalid:3128",
            "no_proxy": "localhost",
            "VIBE_TOKEN_STORE": "memory",
            "VIBE_ENABLE_TELEMETRY": "true",
            "VIBE_HOME": "/stub/vibe-home",
            "RANDOM_TOKEN": "stub-random",
            "HERMES_HOME": "/stub/hermes-home",
        }
    )
    env = registered[0].create_client()._build_child_env()
    for kept in (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TZ",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTPS_PROXY",
        "no_proxy",
    ):
        assert env[kept] == child_env[kept], kept
    assert env["VIBE_ENABLE_TELEMETRY"] == "false"  # forced, never inherited-true
    assert env["VIBE_TOKEN_STORE"] == "file"  # forced: never the shared OS keyring
    # VIBE_HOME is never inherited: it is set explicitly to the profile home.
    assert env["VIBE_HOME"] == os.environ["HMV_VIBE_HOME"]
    for dropped in ("LC_MESSAGES", "RANDOM_TOKEN", "HERMES_HOME"):
        assert dropped not in env, dropped


def test_child_runs_in_its_own_process_group(plugin: Any, monkeypatch) -> None:
    """REVIEW §11 CRITICAL: the child must not share Hermes' process group."""
    module, registered, _ = plugin
    captured: dict[str, Any] = {}

    class _FakeProc:
        pid = 0
        stdin = stdout = stderr = object()

        def kill(self) -> None:
            pass

    def _popen(_argv: list[str], **kwargs: Any) -> _FakeProc:
        captured.update(kwargs)
        return _FakeProc()

    compat = ModuleType("hermes_cli._subprocess_compat")
    compat.windows_hide_flags = lambda: 0
    hermes_cli = ModuleType("hermes_cli")
    hermes_cli.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli._subprocess_compat", compat)
    monkeypatch.setattr(module.subprocess, "Popen", _popen)

    client = registered[0].create_client()
    created = client._spawn()

    assert captured["start_new_session"] is True
    assert isinstance(created, _FakeProc)


def test_stop_owned_group_never_signals_the_process_group_we_are_in(plugin: Any, monkeypatch) -> None:
    """The MorezMartin failure, inverted: the guard refuses our own group."""
    module, _registered, _ = plugin
    terminated: list[bool] = []

    class _SharesOurGroup:
        pid = 4242

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            terminated.append(True)

    monkeypatch.setattr(module.os, "getpgid", lambda _pid: module.os.getpgrp())
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(module.os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))

    module._stop_owned_group(_SharesOurGroup())

    assert signalled == []
    assert terminated == [True]


def test_stop_owned_group_signals_the_child_group(plugin: Any, monkeypatch) -> None:
    module, _registered, _ = plugin
    signalled: list[tuple[int, int]] = []

    class _OwnGroup:
        pid = 4242

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _killpg(pgid: int, sig: int) -> None:
        signalled.append((pgid, sig))
        if sig == 0:
            raise ProcessLookupError  # group gone after SIGTERM (fake)

    monkeypatch.setattr(module.os, "getpgid", lambda _pid: 4242)
    monkeypatch.setattr(module.os, "killpg", _killpg)
    monkeypatch.setattr(module, "_OWNED", set())

    module._stop_owned_group(_OwnGroup())

    # SIGTERM, then a group-liveness probe (sig 0) that reports the group gone.
    assert signalled == [(4242, module.signal.SIGTERM), (4242, 0)]


def test_model_selection_mismatch_stops_before_prompt(plugin: Any) -> None:
    _, registered, _ = plugin
    client = registered[0].create_client()
    client.selection_result = {"configOptions": [{"id": "model", "currentValue": "wrong-model"}]}
    with pytest.raises(RuntimeError, match="did not confirm requested model"):
        client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    # Gate reads run first (stub defaults allow), then the model mismatch stops the turn.
    assert client.methods == ["_identity/read", "_account/read", "session/set_config_option"]


def _account_with(**changes: Any) -> dict[str, Any]:
    account = _ok_account()
    account.update(changes)
    return account


def test_gate_allows_ok_fixture_and_marks_payg_unverified(plugin: Any) -> None:
    _, registered, _ = plugin
    client = registered[0].create_client()
    text, _reasoning = client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert text == "stub answer"
    assert client.methods[:2] == ["_identity/read", "_account/read"]
    assert client.methods[-1] == "session/prompt"
    assert client.last_gate_allow is True
    assert client.last_gate_reason == "ok"
    assert client.last_gate_payg_state == "unverified"


@pytest.mark.parametrize(
    ("identity", "account", "reason"),
    [
        pytest.param(
            _ok_identity(),
            _account_with(budget={"usagePercentage": 20.0, "paygEnabled": True}),
            "payg_enabled",
            id="payg_true",
        ),
        pytest.param(
            _ok_identity(),
            _account_with(plan={"kind": "chat", "title": "Team"}),
            "team_unsupported",
            id="plan_team",
        ),
        pytest.param(
            _ok_identity(),
            _account_with(apiKey={"scope": "workspace"}),
            "key_scope_workspace",
            id="scope_workspace",
        ),
        pytest.param(
            _ok_identity(),
            {key: value for key, value in _ok_account().items() if key != "budget"},
            "budget_unreadable",
            id="budget_absent",
        ),
        pytest.param(
            {"organization": {"id": "stub-org"}}, _ok_account(), "identity_missing", id="identity_no_id"
        ),
    ],
)
def test_gate_refuses_before_prompt(plugin: Any, identity: Any, account: Any, reason: str) -> None:
    _, registered, _ = plugin
    client = registered[0].create_client()
    client.identity_result = identity
    client.account_result = account
    with pytest.raises(RuntimeError, match=reason):
        client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert "session/prompt" not in client.methods
    assert "session/set_config_option" not in client.methods
    assert client.last_gate_allow is False
    assert client.last_gate_reason == reason


def test_gate_read_failure_fails_closed(plugin: Any) -> None:
    _, registered, _ = plugin
    client = registered[0].create_client()
    client.session = {"configOptions": client.session["configOptions"]}  # no sessionId
    with pytest.raises(RuntimeError, match="account_unavailable"):
        client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert client.last_gate_allow is False
    assert client.last_gate_reason == "account_unavailable"
    assert "session/prompt" not in client.methods


@pytest.mark.parametrize(
    ("identity", "account", "reason"),
    [
        pytest.param(
            _ok_identity(),
            _account_with(budget={"usagePercentage": 95.0, "paygEnabled": False}),
            "reserve_reached",
            id="reserve",
        ),
        pytest.param(
            _ok_identity(),
            _account_with(budget={"usagePercentage": True, "paygEnabled": False}),
            "budget_malformed",
            id="usage_bool",
        ),
        pytest.param(
            _ok_identity(),
            _account_with(budget={"usagePercentage": math.nan, "paygEnabled": False}),
            "budget_malformed",
            id="usage_nan",
        ),
        pytest.param(
            _ok_identity(),
            _account_with(budget={"usagePercentage": 20.0}),
            "budget_malformed",
            id="payg_absent",
        ),
        pytest.param(
            _ok_identity(), _account_with(plan={"kind": "chat"}), "team_unsupported", id="title_missing"
        ),
        pytest.param(
            _ok_identity(), _account_with(status="unauthorized"), "account_unauthorized", id="status"
        ),
        pytest.param(
            _ok_identity(), _account_with(plan={"kind": "api", "title": "API"}), "plan_api", id="plan_kind"
        ),
        pytest.param(
            _ok_identity(), _account_with(apiKey="stub-opaque"), "key_scope_unknown", id="scope_nondict"
        ),
    ],
)
def test_evaluate_gate_rows(plugin: Any, identity: Any, account: Any, reason: str) -> None:
    module, _, _ = plugin
    allow, got_reason, _fp, _usage = module._evaluate_gate(identity, account)
    assert (allow, got_reason) == (False, reason)


def _patch_binary_found(module: Any, monkeypatch: Any) -> None:
    monkeypatch.delenv("HMV_VIBE_ACP", raising=False)
    monkeypatch.setattr(module.shutil, "which", lambda _cmd: "/usr/bin/vibe-acp")


def test_setup_status_signed_in(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    seen: dict[str, Any] = {}

    def fake_probe(command: str, env: Any, cwd: str) -> bool:
        seen.update(command=command, env=dict(env), cwd=cwd)
        return True

    monkeypatch.setattr(module, "_probe_login", fake_probe)
    status = registered[0].setup_status()
    assert status["available"] is True
    assert status["logged_in"] is True
    assert status["plan"] is None  # _auth/status attests sign-in, not the plan kind
    assert status["login_command"][-2:] == ["vibe", "--setup"]
    assert status["login_command"][0] == "env"
    assert any(part.startswith("VIBE_HOME=") for part in status["login_command"])
    assert "VIBE_TOKEN_STORE=file" in status["login_command"]
    assert seen["command"] == "/usr/bin/vibe-acp"
    assert seen["env"]["VIBE_ENABLE_TELEMETRY"] == "false"
    assert "MISTRAL_API_KEY" not in seen["env"]


def test_setup_status_not_signed_in(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    monkeypatch.setattr(module, "_probe_login", lambda *_args: False)
    status = registered[0].setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert status["plan"] is None
    assert "vibe --setup" in status["detail"]


def test_setup_status_binary_absent_skips_probe(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    monkeypatch.delenv("HMV_VIBE_ACP", raising=False)
    monkeypatch.setattr(module.shutil, "which", lambda _cmd: None)

    def boom(*_args: Any) -> bool:
        raise AssertionError("probe must not run without a binary")

    monkeypatch.setattr(module, "_probe_login", boom)
    status = registered[0].setup_status()
    assert status["available"] is False
    assert status["logged_in"] is False
    assert status["plan"] is None
    assert "not found" in status["detail"]
    assert status["login_command"][-2:] == ["vibe", "--setup"]


def test_setup_status_probe_error_never_raises(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)

    def boom(*_args: Any) -> bool:
        raise RuntimeError("stub boom")

    monkeypatch.setattr(module, "_probe_login", boom)
    status = registered[0].setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert status["plan"] is None
    assert "RuntimeError" in status["detail"]
    assert "stub boom" not in status["detail"]


def test_models_from_config_options_session_new_shape(plugin: Any) -> None:
    module, _, _ = plugin
    config_options = [
        {"id": "mode", "options": [{"value": "ask", "name": "Ask", "description": "Requires approval"}]},
        {
            "id": "model",
            "options": [
                {
                    "value": _MODEL,
                    "name": "DeepSeek V4.1 Flash (Mistral Hosted)",
                    "description": "deepseek-v4-1-flash-1017",
                },
                {"value": "mistral-large-4-0", "name": "Mistral Large 4"},
                {"value": "no-name-model"},
                {"value": 123, "name": "Bad"},
                "junk",
                {"value": ""},
            ],
        },
        {"id": "thinking", "options": [{"value": "low", "name": "Low"}]},
    ]
    assert module.models_from_config_options(config_options) == [
        {"id": _MODEL, "label": "DeepSeek V4.1 Flash (Mistral Hosted)", "note": "deepseek-v4-1-flash-1017"},
        {"id": "mistral-large-4-0", "label": "Mistral Large 4", "note": ""},
        {"id": "no-name-model", "label": "no-name-model", "note": ""},
    ]
    assert module.models_from_config_options(None) == []
    assert module.models_from_config_options("junk") == []


def test_discover_models_uses_probe_session(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    seen: dict[str, Any] = {}

    def fake_probe(command: str, env: Any, cwd: str, **kwargs: Any) -> dict[str, Any]:
        seen.update(command=command, cwd=cwd, kwargs=kwargs)
        return {
            "session": {
                "sessionId": "stub-session",
                "configOptions": [
                    {"id": "model", "options": [{"value": _MODEL, "name": "DeepSeek V4.1 Flash"}]},
                ],
            }
        }

    monkeypatch.setattr(module, "_probe_session", fake_probe)
    models = registered[0].discover_models()
    assert models == [{"id": _MODEL, "label": "DeepSeek V4.1 Flash", "note": ""}]
    assert seen["command"] == "/usr/bin/vibe-acp"
    assert seen["kwargs"] == {"include_account": False}  # discovery is catalogue-only
    assert seen["cwd"]  # a throwaway temp cwd, never a real home


def test_discover_models_probe_failure_falls_back(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)

    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("stub boom")

    monkeypatch.setattr(module, "_probe_session", boom)
    assert registered[0].discover_models() is None  # Hermes then uses fallback_models


def test_fetch_account_usage_maps_budget(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    holder: dict[str, Any] = {"account": _ok_account()}
    monkeypatch.setattr(module, "_probe_session", lambda *_args, **_kwargs: {"account": holder["account"]})

    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.provider == "mistral-vibe"
    assert snapshot.source == "vibe_acp_account_read"
    assert snapshot.title == "Vibe subscription"
    assert snapshot.plan == "Student"
    assert snapshot.identity is None
    assert snapshot.raw is None
    assert snapshot.unavailable_reason is None
    assert snapshot.fetched_at.tzinfo is not None
    (window,) = snapshot.windows
    assert window.label == "Vibe subscription"
    assert window.used_percent == 20.0
    assert window.reset_at == datetime(2027, 1, 1, tzinfo=UTC)
    assert window.scope == "account"

    holder["account"] = _account_with(
        budget={"usagePercentage": 20.0, "paygEnabled": False, "resetAt": "not-a-date"}
    )
    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.windows[0].reset_at is None
    assert snapshot.windows[0].used_percent == 20.0


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("no_budget", "Vibe budget unavailable."),
        ("probe_raises", "Vibe account usage unavailable (RuntimeError)."),
    ],
)
def test_fetch_account_usage_unavailable(plugin: Any, monkeypatch: Any, mode: str, reason: str) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    if mode == "probe_raises":

        def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("stub boom")

        monkeypatch.setattr(module, "_probe_session", boom)
    elif mode == "no_budget":
        account = {key: value for key, value in _ok_account().items() if key != "budget"}
        monkeypatch.setattr(module, "_probe_session", lambda *_args, **_kwargs: {"account": account})

    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.windows == ()
    assert snapshot.unavailable_reason == reason
    assert snapshot.identity is None
    if mode != "probe_raises":
        assert snapshot.plan == "Student"


def test_fetch_account_usage_malformed_usage_keeps_window(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    account = _account_with(budget={"usagePercentage": "unknown", "paygEnabled": False})
    monkeypatch.setattr(module, "_probe_session", lambda *_args, **_kwargs: {"account": account})
    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.unavailable_reason is None
    assert snapshot.windows[0].used_percent is None  # mirror vibe_core.usage semantics


def test_fetch_account_usage_without_binary_is_unavailable(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    monkeypatch.delenv("HMV_VIBE_ACP", raising=False)
    monkeypatch.setattr(module.shutil, "which", lambda _cmd: None)

    def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("probe must not run without a binary")

    monkeypatch.setattr(module, "_probe_session", boom)
    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.windows == ()
    assert snapshot.unavailable_reason == "Vibe account usage unavailable (RuntimeError)."


def test_spawn_refuses_unsupported_agent_version(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin

    def refuse(*_args: Any) -> None:
        raise RuntimeError("unsupported vibe-acp version (supported: 3.2.1)")

    monkeypatch.setattr(module, "_assert_supported_agent_version", refuse)
    client = registered[0].create_client()
    with pytest.raises(RuntimeError, match="unsupported vibe-acp version"):
        client._spawn()


def test_check_agent_version_rows(plugin: Any) -> None:
    module, _, _ = plugin
    module._check_agent_version({"agentInfo": {"version": "3.2.1"}})  # must not raise
    for bad in ({"agentInfo": {"version": "9.9.9"}}, {"agentInfo": {}}, {}, None, "junk"):
        with pytest.raises(RuntimeError, match="unsupported ACP agent version"):
            module._check_agent_version(bad)


def test_gate_g2_binds_then_refuses_account_change(plugin: Any) -> None:
    module, registered, _ = plugin
    client = registered[0].create_client()
    text, _ = client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert text == "stub answer"
    fp_path = module._fingerprint_path()
    assert fp_path.exists()
    assert stat.S_IMODE(fp_path.stat().st_mode) == 0o600
    # Same account still allowed; a different identity is refused before prompt.
    client.identity_result = {"id": "a-different-user", "organization": {"id": "org-1"}}
    methods_before = list(client.methods)
    with pytest.raises(RuntimeError, match="account_changed"):
        client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert "session/prompt" not in client.methods[len(methods_before) :]


def test_gate_g2_malformed_organization_refuses(plugin: Any) -> None:
    module, registered, _ = plugin
    client = registered[0].create_client()
    client.identity_result = {"id": "stub-user", "organization": "not-a-dict"}
    with pytest.raises(RuntimeError, match="account_changed"):
        client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    assert "session/prompt" not in client.methods


def test_gate_g13_busy_refuses_before_prompt(plugin: Any) -> None:
    module, registered, _ = plugin
    client = registered[0].create_client()
    type(client)._in_flight = 2
    try:
        with pytest.raises(RuntimeError, match="busy"):
            client._run_prompt("prompt", timeout_seconds=1, model=_MODEL)
    finally:
        type(client)._in_flight = 0
    assert "session/prompt" not in client.methods


def test_resolver_override_invalid_never_falls_back(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    monkeypatch.setenv("HMV_VIBE_ACP", "/nonexistent/vibe-acp-bin")

    def _which(candidate: str) -> str | None:
        return "/usr/bin/vibe-acp" if candidate == "vibe-acp" else None

    monkeypatch.setattr(module.shutil, "which", _which)
    assert module._resolved_vibe_acp_command(registered[0]) is None
    assert registered[0].setup_status()["available"] is False


def test_profile_vibe_home_reads_profile_env_file(plugin: Any, monkeypatch: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    monkeypatch.delenv("HMV_VIBE_HOME", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / ".env").write_text(
        "# comment\nHMV_VIBE_HOME=/some/abs/home/.vibe\nOTHER_SECRET=nope\n", encoding="utf-8"
    )
    assert str(module._profile_vibe_home()) == "/some/abs/home/.vibe"
    # The served profile's .env wins over the process env: a gateway launched
    # under another profile must never inherit that profile's home (round-4 review).
    monkeypatch.setenv("HMV_VIBE_HOME", "/env/loses/.vibe")
    assert str(module._profile_vibe_home()) == "/some/abs/home/.vibe"
    # Without a file entry the process env is the fallback.
    (tmp_path / ".env").write_text("# no override here\n", encoding="utf-8")
    assert str(module._profile_vibe_home()) == "/env/loses/.vibe"


def test_assert_supported_agent_version_exact_token_and_rc0(plugin: Any, monkeypatch: Any) -> None:
    module, _, _ = plugin
    monkeypatch.setattr(
        module, "_assert_supported_agent_version", module._real_assert_supported_agent_version
    )

    def fake_run_factory(stdout: str, returncode: int):
        def fake_run(*_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)

        return fake_run

    monkeypatch.setattr(module.subprocess, "run", fake_run_factory("vibe 3.2.1\n", 0))
    module._assert_supported_agent_version("vibe-acp", {}, ".")  # must not raise
    for stdout, rc in (("vibe 3.2.1rc1\n", 0), ("vibe 3.2.1\n", 1), ("no version here\n", 0)):
        monkeypatch.setattr(module.subprocess, "run", fake_run_factory(stdout, rc))
        with pytest.raises(RuntimeError):
            module._assert_supported_agent_version("vibe-acp", {}, ".")


def test_fetch_usage_identity_mismatch_never_mislabels(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    _save_fp = module._save_fingerprint(module._fingerprint_path(), "0" * 16)
    account = _ok_account()
    monkeypatch.setattr(
        module,
        "_probe_session",
        lambda *_args, **_kwargs: {"account": account, "identity": _ok_identity()},
    )
    snapshot = registered[0].fetch_account_usage(base_url="acp://mistral-vibe", api_key="placeholder")
    assert snapshot.windows == ()
    assert "Account changed" in snapshot.unavailable_reason
    assert snapshot.identity == module._compute_fingerprint(_ok_identity())


def test_stop_owned_group_kills_grandchild_ignoring_sigterm(plugin: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, signal, sys, time\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "open(sys.argv[1], 'w').write(str(pid))\n"
        "time.sleep(60)\n"
    )
    with open(os.devnull, "w") as devnull:
        proc = module.subprocess.Popen(
            [sys.executable, "-c", script, str(pid_file)],
            stdin=devnull,
            stdout=devnull,
            stderr=devnull,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.05)
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(grandchild_pid, 0)
        module._stop_owned_group(proc, grace=1.0)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        pytest.fail(f"grandchild {grandchild_pid} survived _stop_owned_group")
    finally:
        module._stop_owned_group(proc, grace=0.2)


def test_run_prompt_uses_turnclient_when_available(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    fake_mod = ModuleType("vibe_core.client")
    calls: dict[str, Any] = {}

    class FakeTurnClient:
        def __init__(self, **kwargs: Any) -> None:
            calls["kwargs"] = kwargs

        def run_turn(self, prompt: str) -> Any:
            calls["prompt"] = prompt
            return SimpleNamespace(
                text="done", gate_allow=True, gate_reason="ok", gate_payg_state="unverified"
            )

    fake_mod.TurnClient = FakeTurnClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vibe_core.client", fake_mod)
    client = registered[0].create_client()
    text, reasoning = client._run_prompt("hi", timeout_seconds=5, model=_MODEL)
    assert (text, reasoning) == ("done", "")
    assert calls["prompt"] == "hi"
    assert calls["kwargs"]["allow_billable"] is True
    assert calls["kwargs"]["model"] == _MODEL
    assert calls["kwargs"]["persona"] == ""
    bridge = calls["kwargs"]["bridge_server"]
    assert bridge["name"] == "hmv_bridge"
    assert bridge["args"][0].endswith("bridge_server.py")
    assert {e["name"] for e in bridge["env"]} == {"PATH", "HERMES_HOME", "PYTHONPATH"}
    assert client.last_gate_allow is True
    assert client.last_gate_reason == "ok"
