import dataclasses
import importlib.util
import json
import os
import stat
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
        "plan": {"kind": "chat", "title": "Pro"},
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
        "agent.acp_openai_bridge",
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
    bridge = ModuleType("agent.acp_openai_bridge")
    bridge.completion_to_stream_chunks = lambda completion: ["chunk", completion]  # type: ignore[attr-defined]
    bridge.extract_tool_calls_from_text = lambda text: ([], text)  # type: ignore[attr-defined]
    bridge.render_tool_bridge_sections = lambda tools, tool_choice: []  # type: ignore[attr-defined]
    agent.acp_openai_bridge = bridge  # type: ignore[attr-defined]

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
            "agent.acp_openai_bridge": bridge,
            "agent.account_usage": account_usage,
            "providers": providers,
            "providers.base": base,
        }
    )

    module_name = "_hmv_mistral_vibe_test"
    # The plugin imports its own vibe_core as <package>.vibe_core: point that at the modules these
    # tests import and patch as vibe_core.
    import vibe_core
    core = {f"{module_name}.vibe_core": vibe_core}
    subs = ("acp", "bridge", "client", "failures", "gate", "profiles", "runtime", "session_pool", "usage")
    for sub in subs:
        core[f"{module_name}.vibe_core.{sub}"] = importlib.import_module(f"vibe_core.{sub}")
    for name in core:
        saved.setdefault(name, sys.modules.get(name, _MISSING))
    sys.modules.update(core)
    spec = importlib.util.spec_from_file_location(module_name, _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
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
    assert profile.name == "mistral-vibe-acp"
    assert profile.display_name == "Mistral Vibe ACP"
    assert profile.auth_type == "external_process"
    assert profile.process_command == "vibe-acp"
    assert profile.process_command_env_vars == ("HMV_VIBE_ACP",)
    assert profile.base_url == "acp://mistral-vibe"
    assert profile.supports_model_listing is False
    assert profile.fallback_models == (_MODEL,)
    client = profile.create_client(api_key="placeholder", future_core_option=True)
    assert isinstance(client, module.VibeClient)
    assert client.HERMES_SKIP_TRANSPORT_WRAP and client.HERMES_SKIP_ASYNC_WRAP
    assert (client.api_key, client.base_url, client.is_closed) == ("placeholder", "acp://mistral-vibe", False)
    assert callable(client.chat.completions.create) and callable(client.cancel)


def test_child_environment_filters_keys_and_sets_git_path(plugin: Any) -> None:
    module, _, child_env = plugin
    env = module._allowed_child_env(child_env)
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
    assert module._allowed_child_env(child_env)["GIT_PYTHON_GIT_EXECUTABLE"] == "/custom/git"


def test_child_environment_is_a_closed_allowlist(plugin: Any) -> None:
    module, _, child_env = plugin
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
    env = module._allowed_child_env(child_env)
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


def _account_with(**changes: Any) -> dict[str, Any]:
    account = _ok_account()
    account.update(changes)
    return account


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
    assert snapshot.provider == "mistral-vibe-acp"
    assert snapshot.source == "vibe_acp_account_read"
    assert snapshot.title == "Vibe subscription"
    assert snapshot.plan == "Pro"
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
        assert snapshot.plan == "Pro"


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


def test_check_agent_version_rows(plugin: Any) -> None:
    module, _, _ = plugin
    module._check_agent_version({"agentInfo": {"version": "3.2.1"}})  # must not raise
    for bad in ({"agentInfo": {"version": "9.9.9"}}, {"agentInfo": {}}, {}, None, "junk"):
        with pytest.raises(RuntimeError, match="unsupported ACP agent version"):
            module._check_agent_version(bad)


def test_resolver_override_invalid_never_falls_back(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    monkeypatch.setenv("HMV_VIBE_ACP", "/nonexistent/vibe-acp-bin")

    def _which(candidate: str) -> str | None:
        return "/usr/bin/vibe-acp" if candidate == "vibe-acp" else None

    monkeypatch.setattr(module.shutil, "which", _which)
    assert module._resolved_vibe_acp_command(registered[0]) is None
    assert registered[0].setup_status()["available"] is False


def test_profile_vibe_home_comes_from_plugin_settings_never_env_files(
    plugin: Any, monkeypatch: Any, tmp_path: Any
) -> None:
    module, _, _ = plugin
    monkeypatch.delenv("HMV_VIBE_HOME", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    settings: dict[str, Any] = {}
    monkeypatch.setattr(module, "_plugin_settings", lambda: settings)
    (tmp_path / ".env").write_text("HMV_VIBE_HOME=/from/env/file/.vibe\n", encoding="utf-8")
    assert module._profile_vibe_home() == tmp_path / "vibe-home"  # .env files are never read
    monkeypatch.setenv("HMV_VIBE_HOME", "/process/env/.vibe")
    assert str(module._profile_vibe_home()) == "/process/env/.vibe"
    settings["vibe_home"] = "/profile/setting/.vibe"  # the served profile's setting wins
    assert str(module._profile_vibe_home()) == "/profile/setting/.vibe"
    settings["vibe_home"] = "relative/.vibe"  # not absolute: ignored, like the env var
    monkeypatch.delenv("HMV_VIBE_HOME")
    assert module._profile_vibe_home() == tmp_path / "vibe-home"


def test_plugin_settings_read_the_served_profile_config(plugin: Any, monkeypatch: Any) -> None:
    module, _, _ = plugin
    settings = {"persist": True, "persist_idle_s": 90}
    config = {"plugins": {"entries": {"mistral-vibe-acp": {"settings": settings}}}}
    fake = SimpleNamespace(load_config_readonly=lambda: config)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", fake)
    monkeypatch.setitem(sys.modules, "hermes_cli", SimpleNamespace(config=fake))
    assert module._setting("persist") == "1"
    assert module._persist_settings() == {"max_sessions": 3, "idle_s": 90.0}
    config["plugins"] = {"entries": {"other": {}}}
    monkeypatch.delenv("HMV_PERSIST", raising=False)
    assert module._persist_settings() is None


def test_fetch_usage_identity_mismatch_never_mislabels(plugin: Any, monkeypatch: Any) -> None:
    module, registered, _ = plugin
    _patch_binary_found(module, monkeypatch)
    path = module._fingerprint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("0" * 16 + "\n", encoding="utf-8")
    path.chmod(0o600)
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


def test_session_spec_carries_the_bridge_and_explicit_model(plugin: Any, monkeypatch: Any) -> None:
    module, _, _ = plugin
    monkeypatch.delitem(sys.modules, "vibe_core.client", raising=False)
    spec = module._session_spec(_MODEL)
    assert spec.model == _MODEL and spec.persona == "" and spec.agent == "hermes"
    bridge = module._bridge_entry()
    assert bridge["name"] == "hmv_bridge"
    assert bridge["args"][0].endswith("bridge_server.py")
    assert {e["name"] for e in bridge["env"]} == {"PATH", "HERMES_HOME", "PYTHONPATH"}


# --- persistent sessions (setting persist) ---------------------------------------------------------


class _FakeSession:
    opened = 0
    resume_fails = False

    def __init__(self, spec: Any) -> None:
        type(self).opened += 1
        self.spec = spec
        self.session_id = f"vibe-session-{type(self).opened}"
        self.resumed: list[str] = []
        self.lock = threading.Lock()
        self.prompts: list[str] = []
        self.closed = False
        self.fail = False
        self.block: threading.Event | None = None
        self.cancels = 0
        self.script: list[tuple[str, str]] = []
        self.opened_at = time.monotonic()
        self.gate_age = 0.0

    @property
    def alive(self) -> bool:
        return not self.closed

    def prompt(self, text: str, *, timeout: Any = None, on_update: Any = None) -> Any:
        if self.fail:
            self.closed = True
            raise RuntimeError("transport failure (crash)")
        self.prompts.append(text)
        reply = self.script or [("agent_message_chunk", f"reply {len(self.prompts)}")]
        for kind, piece in reply:
            if on_update is not None:
                on_update({"method": "session/update", "params": {"update": {
                    "sessionUpdate": kind, "content": {"type": "text", "text": piece}}}})
        stop = "end_turn"
        if self.block is not None:  # a long turn: ends when cancel() arrives
            self.block.wait(5)
            stop = "cancelled" if self.cancels else "end_turn"
        gate = SimpleNamespace(allow=True, reason="ok", payg_state="unverified")
        text = "".join(piece for kind, piece in reply if kind == "agent_message_chunk")
        return SimpleNamespace(text=text, gate=gate, prompt_s=0.1, ttft_s=0.05,
                               usage={"inputTokens": 100, "outputTokens": 3, "cachedReadTokens": 90},
                               stop_reason=stop)

    def cancel(self) -> bool:
        self.cancels += 1
        if self.block is not None:
            self.block.set()
        return True

    def renew(self, resume_id: str | None = None) -> None:
        if resume_id is not None and self.resume_fails:
            self.closed = True
            raise RuntimeError("transport failure (session not found)")
        self.prompts = []
        if resume_id is not None:
            self.resumed.append(resume_id)
            self.session_id = resume_id

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def persist(plugin: Any, monkeypatch: Any, tmp_path: Any) -> Any:
    module, registered, _ = plugin
    import vibe_core.session_pool as pool_mod

    home = tmp_path / "profile"
    home.mkdir()
    settings = {"persist": True}
    monkeypatch.setattr(module, "_plugin_settings", lambda: settings)
    monkeypatch.setattr(module, "_hermes_home", lambda: home)
    monkeypatch.setattr(module, "_conversation_id", lambda: "session-1")
    monkeypatch.setattr(module, "_in_auxiliary_call", lambda: False)
    monkeypatch.setattr(module, "_format_messages_as_prompt", lambda messages, **_: "FULL:" + "|".join(
        str(m["content"]) for m in messages))
    pools: list[Any] = []

    def make_pool(settings: Any) -> Any:
        if not pools:
            pools.append(pool_mod.SessionPool(spare=False, reap_interval_s=3600, factory=_FakeSession))
        return pools[0]

    monkeypatch.setattr(module, "_persist_pool", make_pool)
    _FakeSession.opened = 0
    yield module, registered[0].create_client(), pools, home
    for pool in pools:
        pool.shutdown()


def _turns(*pairs: tuple[str, str]) -> list[dict[str, Any]]:
    return [{"role": role, "content": content} for role, content in pairs]


def _session_of(pools: list[Any]) -> Any:
    return next(iter(pools[0]._conversations.values())).session


def test_persist_sends_full_prompt_once_then_only_the_delta(persist: Any) -> None:
    module, client, pools, home = persist
    history = _turns(("system", "sys"), ("user", "hi"))
    first = client._create_chat_completion(model=_MODEL, messages=history)
    assert first.choices[0].message.content == "reply 1"
    assert first.usage.prompt_tokens == 100 and first.usage.prompt_tokens_details.cached_tokens == 90
    history += _turns(("assistant", "reply 1"), ("user", "again"))
    client._create_chat_completion(model=_MODEL, messages=history)
    history += [{"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
                {"role": "tool", "content": "result", "tool_call_id": "c1"}]
    chunks = list(client._create_chat_completion(model=_MODEL, messages=history, stream=True))
    assert chunks[0].choices[0].delta.content == "reply 3" and chunks[1] == "chunk"
    assert chunks[2].choices[0].message.content == ""  # already streamed, not repeated at the end
    session = _session_of(pools)
    assert session.prompts == ["FULL:sys|hi", "User:\nagain", "Tool:\nresult"]
    assert _FakeSession.opened == 1 and client.last_gate_allow is True
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert [e["mode"] for e in log] == ["cold", "reuse", "reuse"]
    assert all("again" not in json.dumps(e) and "result" not in json.dumps(e) for e in log)  # metadata only


def test_persist_edited_history_or_new_tools_reopen_with_full_prompt(persist: Any) -> None:
    module, client, pools, _ = persist
    history = _turns(("user", "hi"))
    client._create_chat_completion(model=_MODEL, messages=history)
    first = _session_of(pools)
    edited = _turns(("user", "hi, edited"), ("assistant", "reply 1"), ("user", "next"))
    client._create_chat_completion(model=_MODEL, messages=edited)
    second = _session_of(pools)
    assert first.closed and second is not first and second.prompts == ["FULL:hi, edited|reply 1|next"]
    edited += _turns(("assistant", "reply 1"), ("user", "more"))
    client._create_chat_completion(model=_MODEL, messages=edited, tools=[{"name": "new_tool"}])
    assert second.closed and _FakeSession.opened == 3


def test_persist_failed_turn_discards_the_session(persist: Any) -> None:
    module, client, pools, _ = persist
    history = _turns(("user", "hi"))
    client._create_chat_completion(model=_MODEL, messages=history)
    _session_of(pools).fail = True
    history += _turns(("assistant", "reply 1"), ("user", "again"))
    with pytest.raises(RuntimeError):
        client._create_chat_completion(model=_MODEL, messages=history)
    assert _session_of(pools) is None
    # Hermes' retry: a fresh session with the full prompt
    client._create_chat_completion(model=_MODEL, messages=history)
    assert _session_of(pools).prompts == ["FULL:hi|reply 1|again"]


def test_persist_cancel_stops_the_running_prompt_and_keeps_the_process(persist: Any) -> None:
    module, client, pools, home = persist
    history = _turns(("user", "hi"))
    client._create_chat_completion(model=_MODEL, messages=history)
    session = _session_of(pools)
    session.block = threading.Event()
    history += _turns(("assistant", "reply 1"), ("user", "long one"))
    worker = threading.Thread(target=client._create_chat_completion,
                              kwargs={"model": _MODEL, "messages": history})
    worker.start()
    deadline = time.monotonic() + 5
    while client.__dict__.get("_persist_inflight") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    client.cancel()
    worker.join(5)
    assert not worker.is_alive() and session.cancels == 1 and not session.closed
    client.close()  # the owner's cleanup after the cancel must not kill the pooled process
    assert not session.closed
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert log[-1]["event"] == "cancelled"
    # Vibe holds a half turn: the next turn reopens with the full prompt
    client._cancel_event().clear()  # stands in for the new client Hermes makes after an interrupt
    history += _turns(("user", "after"))
    client._create_chat_completion(model=_MODEL, messages=history)
    assert _session_of(pools) is not session and _session_of(pools).prompts == [
        "FULL:hi|reply 1|long one|after"]


def test_persist_cancel_before_the_prompt_sends_nothing(persist: Any) -> None:
    module, client, pools, _ = persist
    client.cancel()
    with pytest.raises(InterruptedError):
        client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    assert _FakeSession.opened == 1 and _session_of(pools) is None


def test_stream_yields_deltas_as_vibe_sends_them_and_hides_tool_call_text(persist: Any) -> None:
    module, client, pools, _ = persist
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    session = _session_of(pools)
    session.script = [("agent_thought_chunk", "thinking"), ("agent_message_chunk", "Let me look. <too"),
                      ("agent_message_chunk", "l_call>{\"name\": \"memory\"}</tool_call>"),
                      ("agent_message_chunk", " trailing")]
    history = _turns(("user", "hi"), ("assistant", "reply 1"), ("user", "look"))
    chunks = list(client._create_chat_completion(model=_MODEL, messages=history, stream=True))
    deltas = [c.choices[0].delta for c in chunks[:-2]]
    assert [(d.reasoning_content, d.content) for d in deltas] == [("thinking", None), (None, "Let me look. ")]
    assert all("tool_call" not in (d.content or "") for d in deltas)


def test_completion_log_carries_tool_metadata(persist: Any, monkeypatch: Any) -> None:
    module, client, pools, home = persist
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    session = _session_of(pools)
    original = session.prompt

    def prompt(text: str, **kwargs: Any) -> Any:
        reply = original(text, **kwargs)
        reply.tools = [{"kind": "other", "name": "hmv_bridge_memory", "status": "completed",
                        "duration_s": 0.4}]
        return reply

    session.prompt = prompt
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi"), ("assistant", "reply 1"),
                                                                 ("user", "remember")))
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert "tools" not in log[0] and log[-1]["tools"][0]["name"] == "hmv_bridge_memory"


def _restart(pools: list[Any]) -> None:
    """What a gateway restart leaves behind: no pool, only the profile's files."""
    for pool in pools:
        pool.shutdown()
    pools.clear()


def test_restart_resumes_the_vibe_session_and_sends_only_the_delta(persist: Any, monkeypatch: Any) -> None:
    module, client, pools, home = persist
    history = _turns(("user", "hi"))
    client._create_chat_completion(model=_MODEL, messages=history)
    first_id = _session_of(pools).session_id
    _restart(pools)
    entry = module._bridge_entry()  # Hermes runs the plugin from a new copy after each restart
    moved = {**entry, "args": ["/runtime/owned-x/mistral-vibe-acp/" + Path(entry["args"][0]).name]}
    monkeypatch.setattr(module, "_bridge_entry", lambda: moved)
    history += _turns(("assistant", "reply 1"), ("user", "after the restart"))
    client._create_chat_completion(model=_MODEL, messages=history)
    session = _session_of(pools)
    assert session.resumed == [first_id] and session.prompts == ["User:\nafter the restart"]
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert (log[-1]["mode"], log[-1]["reason"]) == ("cold+resume", "resumed")
    stored = json.loads((home / "cache" / "hmv-sessions.json").read_text())
    (key, record), = stored.items()
    assert len(key) == 32 and set(key) <= set("0123456789abcdef")  # the conversation id is hashed
    assert set(record) == {"session_id", "spec", "tools", "digests", "ts"}
    assert "restart" not in json.dumps(stored)  # never message text
    assert stat.S_IMODE((home / "cache" / "hmv-sessions.json").stat().st_mode) == 0o600


def test_restart_with_changed_history_or_failed_resume_sends_the_full_prompt(
    persist: Any, monkeypatch: Any
) -> None:
    module, client, pools, home = persist
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    _restart(pools)
    edited = _turns(("user", "hi, edited"), ("assistant", "reply 1"), ("user", "next"))
    client._create_chat_completion(model=_MODEL, messages=edited)
    assert _session_of(pools).resumed == [] and _session_of(pools).prompts == ["FULL:hi, edited|reply 1|next"]
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert log[-1]["resume_miss"] == "history@0"  # the edited first message
    _restart(pools)
    monkeypatch.setattr(_FakeSession, "resume_fails", True)
    edited += _turns(("assistant", "reply 1"), ("user", "more"))
    client._create_chat_completion(model=_MODEL, messages=edited)
    assert _session_of(pools).prompts == ["FULL:hi, edited|reply 1|next|reply 1|more"]
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert [e["event"] for e in log[-2:]] == ["resume_failed", "completion"]
    assert log[-2]["cause"] == "not_found" and "full history" in log[-2]["detail"]
    assert log[-1]["reason"] == "resume_failed"


def test_resume_failure_names_a_session_open_elsewhere_without_vibes_text(plugin: Any) -> None:
    module, _, _ = plugin
    from vibe_core.acp import AcpError
    from vibe_core.client import TurnError

    def wrapped(inner: Exception) -> TurnError:
        try:
            raise TurnError("transport failure (protocol)", category="protocol") from inner
        except TurnError as exc:
            return exc

    busy = AcpError(-32009, "Session is already open: sess-123", {"harnessCode": "session_busy"})
    cause, detail = module._resume_failure(wrapped(busy))
    assert cause == "busy" and "another vibe-acp process" in detail and "sess-123" not in detail
    text_323 = "This session is open in another Vibe window. Close it there, then try again."
    vibe_323 = AcpError(-31011, text_323, {"session_id": "sess-123"})
    assert module._resume_failure(wrapped(vibe_323))[0] == "busy"
    assert module._resume_failure(wrapped(AcpError(-32602, "Session not found: x")))[0] == "not_found"
    assert module._resume_failure(wrapped(AcpError(-32603, "boom")))[0] == "other"


def test_marker_prefix_len_holds_back_only_a_possible_tag_start(plugin: Any) -> None:
    module, _, _ = plugin
    assert module._marker_prefix_len("abc <tool_") == len("<tool_")
    assert module._marker_prefix_len("a < b") == 0 and module._marker_prefix_len("x<") == 1
    assert module._marker_prefix_len("") == 0


def test_stream_closed_early_cancels_the_turn(persist: Any) -> None:
    module, client, pools, _ = persist
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    session = _session_of(pools)
    session.block = threading.Event()
    session.script = [("agent_message_chunk", "first words")]
    history = _turns(("user", "hi"), ("assistant", "reply 1"), ("user", "long"))
    stream = client._create_chat_completion(model=_MODEL, messages=history, stream=True)
    assert next(stream).choices[0].delta.content == "first words"
    stream.close()
    assert session.cancels == 1 and not session.closed


def test_persist_off_or_no_session_id_use_a_one_shot_session(persist: Any, monkeypatch: Any) -> None:
    module, client, pools, home = persist
    import vibe_core.session_pool as pool_mod

    one_shot: list[Any] = []

    def make(spec: Any) -> Any:
        one_shot.append(_FakeSession(spec))
        return one_shot[-1]

    monkeypatch.setattr(pool_mod, "PersistentSession", make)
    with pytest.raises(RuntimeError, match="explicit model"):
        client._create_chat_completion(model="acp", messages=[])
    monkeypatch.setattr(module, "_conversation_id", lambda: "")
    reply = client._create_chat_completion(model=_MODEL, messages=_turns(("user", "x")))
    assert reply.choices[0].message.content == "reply 1"
    monkeypatch.setattr(module, "_plugin_settings", lambda: {"persist": False})
    monkeypatch.setattr(module, "_conversation_id", lambda: "session-1")
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "y")))
    assert [s.prompts for s in one_shot] == [["FULL:x"], ["FULL:y"]]
    assert all(s.closed for s in one_shot) and not pools  # never pooled, always closed
    assert client.last_gate_allow is True and client.last_gate_payg_state == "unverified"


def test_persist_auxiliary_call_borrows_a_session_and_never_touches_conversations(
    persist: Any, monkeypatch: Any
) -> None:
    module, client, pools, home = persist
    monkeypatch.setattr(module, "_in_auxiliary_call", lambda: True)
    monkeypatch.setattr(module, "_conversation_id", lambda: "")  # titles/summaries may have none
    messages = _turns(("system", "Title it"), ("user", "hi"))
    reply = client._create_chat_completion(model=_MODEL, messages=messages)
    assert reply.choices[0].message.content == "reply 1"
    assert pools[0].stats()["conversations"] == 0 and _FakeSession.opened == 1
    log = [json.loads(line) for line in (home / "logs" / "hmv-persist.log").read_text().splitlines()]
    assert log[-1]["event"] == "aux_completion" and log[-1]["mode"] == "cold"
    assert "Title it" not in json.dumps(log)


def test_persist_usage_is_read_from_the_live_pool(persist: Any, monkeypatch: Any) -> None:
    module, client, pools, home = persist
    account = {"plan": {"title": "Pro"}, "budget": {"usagePercentage": 42.0, "paygEnabled": False}}
    monkeypatch.setattr(module, "_PERSIST_GENERATION", 7)
    pool = SimpleNamespace(closed=False, account_snapshot=lambda max_age: ({"id": "u"}, account))
    monkeypatch.setitem(module._PERSIST_REGISTRY.pools, str(home), (7, pool))
    assert module._persist_account_snapshot() == ({"id": "u"}, account)
    monkeypatch.setitem(module._PERSIST_REGISTRY.pools, str(home), (6, pool))  # older version's pool
    assert module._persist_account_snapshot() is None


def test_profile_context_length_comes_from_the_window_vibe_reported(persist: Any) -> None:
    module, _, _, _ = persist
    import vibe_core.session_pool as pool_mod

    profile = module.VibeProviderProfile(name="t", auth_type="external_process")
    old = dict(pool_mod._CONTEXT_WINDOWS)
    pool_mod._CONTEXT_WINDOWS["deepseek-x"] = 400000
    try:
        assert profile.get_model_context_length("deepseek-x") == 400000
        assert profile.get_model_context_length("never-seen") is None  # Hermes' own lookup applies
        pool_mod._CONTEXT_WINDOWS.clear()  # a restarted process: no session open yet
        assert profile.get_model_context_length("deepseek-x") == 400000
    finally:
        pool_mod._CONTEXT_WINDOWS.clear()
        pool_mod._CONTEXT_WINDOWS.update(old)


def test_child_env_carries_the_private_bytecode_cache(plugin: Any, monkeypatch: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    monkeypatch.setenv("HMV_PYCACHE_DIR", str(tmp_path / "pyc"))
    env = module._allowed_child_env({"PATH": "/usr/bin"}, vibe_home=tmp_path / "vibe")
    assert env["PYTHONPYCACHEPREFIX"] == str(tmp_path / "pyc")


def test_persist_close_interrupts_a_prompt_in_flight(persist: Any) -> None:
    module, client, pools, _ = persist
    client._create_chat_completion(model=_MODEL, messages=_turns(("user", "hi")))
    session = _session_of(pools)
    client._persist_inflight = session
    client.close()
    assert session.closed
    client._persist_inflight = None
    client.close()  # nothing in flight: pooled sessions are untouched


def test_persist_registry_newer_plugin_version_wins(plugin: Any, monkeypatch: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    monkeypatch.delitem(sys.modules, "vibe_core.client", raising=False)
    monkeypatch.setattr(module, "_hermes_home", lambda: tmp_path)
    registry = module._PERSIST_REGISTRY
    monkeypatch.setattr(registry, "pools", {})
    settings = {"max_sessions": 1, "idle_s": 60}
    mine = module._persist_pool(settings)
    assert module._persist_pool(settings) is mine
    monkeypatch.setattr(module, "_PERSIST_GENERATION", module._PERSIST_GENERATION + 1)  # a reloaded copy
    newer = module._persist_pool(settings)
    assert newer is not mine and mine.closed
    monkeypatch.setattr(module, "_PERSIST_GENERATION", module._PERSIST_GENERATION - 2)  # a stale copy
    assert module._persist_pool(settings) is None and not newer.closed
    newer.shutdown()


def test_bridge_python_prefers_the_environment_venv(plugin: Any, monkeypatch: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    venv = tmp_path / "env" / "venv"
    site = venv / "lib" / version / "site-packages"
    site.mkdir(parents=True)
    (venv / "bin").mkdir()
    (venv / "bin" / "python").write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "_plugin_settings", lambda: {})
    monkeypatch.delenv("HMV_BRIDGE_PYTHON", raising=False)
    monkeypatch.setattr(sys, "path", ["/nowhere", str(site)])
    assert module._bridge_python() == sys.executable  # no pyvenv.cfg: not a venv
    (venv / "pyvenv.cfg").write_text("home = /x\n", encoding="utf-8")
    assert module._bridge_python() == str(venv / "bin" / "python")
    monkeypatch.setattr(module, "_plugin_settings", lambda: {"bridge_python": "/opt/py/bin/python3"})
    assert module._bridge_python() == "/opt/py/bin/python3"


def test_persist_events_log_to_the_creating_profile(plugin: Any, monkeypatch: Any, tmp_path: Any) -> None:
    module, _, _ = plugin
    monkeypatch.delitem(sys.modules, "vibe_core.client", raising=False)
    profile, other = tmp_path / "profile", tmp_path / "main"
    monkeypatch.setattr(module, "_hermes_home", lambda: profile)
    monkeypatch.setattr(module._PERSIST_REGISTRY, "pools", {})
    pool = module._persist_pool({"max_sessions": 1, "idle_s": 60})
    monkeypatch.setattr(module, "_hermes_home", lambda: other)  # a worker thread sees no profile context
    pool._on_event(event="spare_ready", setup_s=1.0)
    pool.shutdown()
    assert "spare_ready" in (profile / "logs" / "hmv-persist.log").read_text(encoding="utf-8")
    assert not (other / "logs").exists()


def _launcher(tmp_path: Path, interpreter_body: str) -> tuple[str, ...]:
    tmp_path.mkdir()
    """A fake ``vibe-acp`` whose shebang names a fake interpreter running *interpreter_body*."""
    interpreter = tmp_path / "python3"
    interpreter.write_text("#!/bin/sh\n" + interpreter_body)
    interpreter.chmod(0o755)
    launcher = tmp_path / "vibe-acp"
    launcher.write_text(f"#!{interpreter}\nprint('vibe')\n")
    launcher.chmod(0o755)
    return (str(launcher),)


def test_vibe_mcp_probe_names_only_a_missing_cryptography(plugin: Any, tmp_path: Path) -> None:
    module, _, _ = plugin
    missing = "echo \"ModuleNotFoundError: No module named 'cryptography'\" >&2; exit 1\n"
    assert module._vibe_mcp_missing(_launcher(tmp_path / "a", missing)) is True
    assert module._vibe_mcp_missing(_launcher(tmp_path / "b", "exit 0\n")) is False
    crash = "echo 'Segmentation fault' >&2; exit 139\n"
    assert module._vibe_mcp_missing(_launcher(tmp_path / "c", crash)) is False
    assert module._vibe_mcp_missing(_launcher(tmp_path / "d", "sleep 5\n"), timeout=0.2) is False
    assert module._vibe_mcp_missing((str(tmp_path / "absent"),)) is False


def test_vibe_cost_reaches_hermes_as_included_with_the_list_price(plugin: Any, monkeypatch: Any) -> None:
    module, _, _ = plugin
    pricing = ModuleType("agent.usage_pricing")

    @dataclasses.dataclass(frozen=True)
    class CostResult:
        amount_usd: Any
        status: str
        source: str
        label: str
        notes: tuple[str, ...] = ()

    pricing.CostResult = CostResult  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent.usage_pricing", pricing)
    reply = SimpleNamespace(cost_usd=0.0123, gate=SimpleNamespace(payg_state="unverified"))
    usage = module._completion_from_reply("OK", {"inputTokens": 10, "outputTokens": 1}, _MODEL, reply).usage
    raw = usage.model_dump()  # what Hermes keeps as CanonicalUsage.raw_usage
    assert raw["prompt_tokens"] == 10 and raw["prompt_tokens_details"] == {"cached_tokens": 0}
    profile = module._PROFILE
    included = profile.get_usage_cost(_MODEL, SimpleNamespace(raw_usage=raw))
    assert (included.status, included.amount_usd, included.notes) == (
        "included", 0, ("Vibe list price 0.0123 USD",))
    payg = profile.get_usage_cost(_MODEL, SimpleNamespace(raw_usage={**raw, "vibe_payg": "enabled"}))
    assert (payg.status, str(payg.amount_usd)) == ("estimated", "0.0123")
    unpriced = profile.get_usage_cost(_MODEL, SimpleNamespace(raw_usage={**raw, "vibe_cost_usd": None}))
    assert (unpriced.status, unpriced.notes) == ("included", ())
    assert profile.get_usage_cost(_MODEL, SimpleNamespace(raw_usage={"prompt_tokens": 1})) is None
