"""WP-C/M2 acceptance: plugin probe surfaces against real-subprocess fake_acp.

The probe code (`_run_probe`/`_probe_login`/`_probe_session` and the
`setup_status`/`discover_models`/`fetch_account_usage` profile surfaces) is
never mocked here: it spawns the generated wrapper, which execs
`fake_acp.__main__.main` as a separate process over stdio JSON-RPC. No real
vibe-acp, no network, no billable call, and `HMV_VIBE_HOME` always points
into `tmp_path`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import itertools
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_PLUGIN_PATH = ROOT / "hermes_plugin" / "mistral_vibe_min" / "__init__.py"
_MODEL = "deepseek-v4-1-flash-1017"
_MISSING = object()


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Adapted stub-Hermes fixture from test_hermes_plugin.py.

    Only the plugin import surface is stubbed; `_assert_supported_agent_version`
    is stubbed exactly as there (it guards `spawn`, not the probe path).
    `_run_probe`/`_probe_*` and the profile surfaces stay real.
    """
    monkeypatch.setenv("HMV_VIBE_HOME", str(tmp_path / "vibe-home"))
    names = (
        "agent",
        "agent.acp_client",
        "agent.account_usage",
        "providers",
        "providers.base",
        "_hmv_mistral_vibe_probe_test",
    )
    saved = {name: sys.modules.get(name, _MISSING) for name in names}
    registered: list[Any] = []

    agent = ModuleType("agent")
    agent.__path__ = []
    acp = ModuleType("agent.acp_client")
    acp.ACPClient = object  # replaced below with a real stub class
    acp._acp_supported = lambda _command, _args: True  # noqa: E731
    acp._build_subprocess_env = lambda: dict(os.environ)  # noqa: E731

    class ACPClient:
        placeholder_model = "acp"
        label = "ACP"
        unsupported_transport_hint = "unsupported"

        def __init__(self, **_kwargs: Any) -> None:
            self._acp_command = "vibe-acp"
            self._acp_args: list[str] = []
            self._acp_cwd = "/tmp"

    acp.ACPClient = ACPClient  # type: ignore[attr-defined]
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

    base.ProviderProfile = ProviderProfile  # type: ignore[attr-defined]
    providers.base = base  # type: ignore[attr-defined]
    sys.modules.update(
        {
            "agent": agent,
            "agent.acp_client": acp,
            "agent.account_usage": account_usage,
            "providers": providers,
            "providers.base": base,
        }
    )

    module_name = "_hmv_mistral_vibe_probe_test"
    spec = importlib.util.spec_from_file_location(module_name, _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        module._assert_supported_agent_version = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        yield module, registered
    finally:
        for name, previous in saved.items():
            if previous is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def _methods(log_path: Path) -> list[str]:
    return log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []


def _assert_no_prompt(methods: list[str]) -> None:
    assert "session/prompt" not in methods


@pytest.fixture
def make_fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Factory: write a JSONL scenario + executable fake_acp wrapper.

    The wrapper is a single-command executable the probe can spawn: python
    shebang, repo ROOT on sys.path, default `--scenario` baked in (the probe
    passes no argv), then `fake_acp.__main__.main`. Each call repoints
    `HMV_VIBE_ACP`/`FAKE_ACP_LOG` at a fresh wrapper/log.
    """
    counter = itertools.count()

    def _make(entries: list[dict[str, Any]], *, name: str = "case") -> SimpleNamespace:
        index = next(counter)
        scenario = tmp_path / f"scenario-{index}.jsonl"
        lines = [
            {"kind": "meta", "name": name, "description": f"WP-C fake_acp scenario {name}"},
            *entries,
        ]
        scenario.write_text(
            "".join(json.dumps(entry) + "\n" for entry in lines), encoding="utf-8"
        )
        wrapper = tmp_path / f"fake-acp-{index}"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from fake_acp.__main__ import main\n"
            "if '--scenario' not in sys.argv:\n"
            f"    sys.argv += ['--scenario', {str(scenario)!r}]\n"
            "raise SystemExit(main())\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        log = tmp_path / f"fake-methods-{index}.log"
        monkeypatch.setenv("HMV_VIBE_ACP", str(wrapper))
        monkeypatch.setenv("FAKE_ACP_LOG", str(log))
        return SimpleNamespace(
            wrapper=wrapper,
            scenario=scenario,
            log=log,
            methods=lambda: _methods(log),
        )

    return _make


def _respond(method: str, result: Any) -> dict[str, Any]:
    return {"kind": "respond", "method": method, "result": result}


def _identity() -> dict[str, Any]:
    return {"id": "fake-user-1", "organization": {"id": "fake-org-1"}}


def _account(usage: float = 37.5, reset_at: str = "2027-01-01T00:00:00Z") -> dict[str, Any]:
    return {
        "status": "ready",
        "plan": {"kind": "chat", "title": "Student"},
        "apiKey": {"scope": "vibe"},
        "budget": {"usagePercentage": usage, "paygEnabled": False, "resetAt": reset_at},
    }


def _session_result() -> dict[str, Any]:
    return {
        "sessionId": "fake-session-1",
        "configOptions": [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": _MODEL,
                "options": [
                    {"value": _MODEL, "name": "DeepSeek V4.1 Flash", "description": _MODEL},
                    {"value": "mistral-large-latest", "name": "Mistral Large", "description": "large"},
                ],
            }
        ],
    }


def _leftover_fake_pids(wrapper: Path, scenario: Path) -> list[int]:
    """PIDs (other than ours) whose cmdline still mentions the fake/wrapper."""
    needles = (str(wrapper).encode(), str(scenario).encode())
    pids: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.exists():
        return pids
    for cmdline in proc_root.glob("[0-9]*/cmdline"):
        try:
            data = cmdline.read_bytes()
        except OSError:
            continue
        if any(needle in data for needle in needles):
            try:
                pid = int(cmdline.parent.name)
            except ValueError:
                continue
            if pid != os.getpid():
                pids.append(pid)
    return pids


def test_case1_login_ok_probe_and_setup_status(plugin: Any, make_fake: Any, tmp_path: Path) -> None:
    module, registered = plugin
    profile = registered[0]
    fake = make_fake([_respond("_auth/status", {"authenticated": True})], name="login-ok")

    # Env override + real shutil.which on the absolute wrapper path.
    assert module._resolved_vibe_acp_command(profile) == str(fake.wrapper)
    assert module._probe_login(str(fake.wrapper), dict(os.environ), str(tmp_path)) is True

    status = profile.setup_status()
    assert status["available"] is True
    assert status["logged_in"] is True
    assert status["plan"] is None
    assert status["login_command"] == [
        "env",
        f"VIBE_HOME={tmp_path / 'vibe-home'}",
        "VIBE_TOKEN_STORE=file",
        "vibe",
        "--setup",
    ]
    assert status["login_command"][-2:] == ["vibe", "--setup"]
    assert fake.methods().count("_auth/status") == 2  # direct probe + setup_status
    _assert_no_prompt(fake.methods())


def test_case2_no_login_setup_status_reports_manual_command(
    plugin: Any, make_fake: Any, tmp_path: Path
) -> None:
    module, registered = plugin
    fake = make_fake([_respond("_auth/status", {"authenticated": False})], name="no-login")

    assert module._probe_login(str(fake.wrapper), dict(os.environ), str(tmp_path)) is False

    status = registered[0].setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert status["plan"] is None
    manual = f"VIBE_HOME={tmp_path / 'vibe-home'} VIBE_TOKEN_STORE=file vibe --setup"
    assert manual in status["detail"]
    assert status["login_command"][-2:] == ["vibe", "--setup"]
    _assert_no_prompt(fake.methods())


def test_case3_wrong_version_probe_raises_and_setup_status_degrades(
    plugin: Any, make_fake: Any, tmp_path: Path
) -> None:
    module, registered = plugin
    result = {
        "protocolVersion": 1,
        "agentInfo": {"name": "@mistralai/mistral-vibe", "title": "Mistral Vibe", "version": "9.9.9"},
    }
    fake = make_fake([_respond("initialize", result)], name="wrong-version")

    with pytest.raises(RuntimeError, match="unsupported ACP agent version"):
        module._run_probe(str(fake.wrapper), dict(os.environ), str(tmp_path), auth=True)
    assert fake.methods() == ["initialize"]

    status = registered[0].setup_status()
    assert status["available"] is True
    assert status["logged_in"] is False
    assert status["plan"] is None
    assert "RuntimeError" in status["detail"]
    assert "_auth/status" not in fake.methods()  # never reached past initialize
    _assert_no_prompt(fake.methods())


def test_case4_hang_initialize_probe_times_out_and_leaves_no_process(
    plugin: Any, make_fake: Any, tmp_path: Path
) -> None:
    module, _registered = plugin
    fake = make_fake([{"kind": "hang", "method": "initialize"}], name="hang-initialize")

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        module._run_probe(str(fake.wrapper), dict(os.environ), str(tmp_path), timeout=0.5)
    assert time.monotonic() - started < 5.0
    assert fake.methods() == ["initialize"]

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _leftover_fake_pids(fake.wrapper, fake.scenario):
        time.sleep(0.05)
    assert _leftover_fake_pids(fake.wrapper, fake.scenario) == []
    _assert_no_prompt(fake.methods())


def test_case5_session_probe_closes_session_and_never_prompts(
    plugin: Any, make_fake: Any, tmp_path: Path
) -> None:
    module, _registered = plugin
    account = _account()
    fake = make_fake(
        [_respond("session/new", _session_result()), _respond("_account/read", account)],
        name="session-ok",
    )

    result = module._probe_session(str(fake.wrapper), dict(os.environ), str(tmp_path))
    assert result["session"]["sessionId"] == "fake-session-1"
    assert result["account"] == account
    assert fake.methods() == ["initialize", "session/new", "_account/read", "session/close"]
    _assert_no_prompt(fake.methods())


def test_case6a_discover_models_against_fake_session_new(plugin: Any, make_fake: Any) -> None:
    _module, registered = plugin
    fake = make_fake([_respond("session/new", _session_result())], name="discover-ok")

    assert registered[0].discover_models() == [
        {"id": _MODEL, "label": "DeepSeek V4.1 Flash", "note": _MODEL},
        {"id": "mistral-large-latest", "label": "Mistral Large", "note": "large"},
    ]
    assert fake.methods() == ["initialize", "session/new", "session/close"]
    _assert_no_prompt(fake.methods())


def test_case6b_discover_models_never_calls_account_read(plugin: Any, make_fake: Any) -> None:
    _module, registered = plugin
    fake = make_fake(
        [
            _respond("session/new", _session_result()),
            {
                "kind": "respond",
                "method": "_account/read",
                "error": {"code": -32000, "message": "account would fail"},
            },
        ],
        name="discover-account-would-fail",
    )

    models = registered[0].discover_models()
    assert models is not None and len(models) == 2  # a coupled _account/read would have failed it
    assert "_account/read" not in fake.methods()
    _assert_no_prompt(fake.methods())


def test_case7a_fetch_account_usage_against_fake(plugin: Any, make_fake: Any) -> None:
    module, registered = plugin
    identity = _identity()
    fake = make_fake(
        [
            _respond("session/new", _session_result()),
            _respond("_identity/read", identity),
            _respond("_account/read", _account()),
        ],
        name="usage-ok",
    )

    snapshot = registered[0].fetch_account_usage()
    expected_fp = hashlib.sha256(b"fake-user-1:fake-org-1").hexdigest()[:16]
    assert snapshot.identity == expected_fp == module._compute_fingerprint(identity)
    assert snapshot.unavailable_reason is None
    assert snapshot.plan == "Student"
    (window,) = snapshot.windows
    assert window.label == "Vibe subscription"
    assert window.used_percent == 37.5
    assert window.reset_at == datetime(2027, 1, 1, tzinfo=UTC)
    assert window.scope == "account"
    assert snapshot.raw is None
    assert fake.methods() == [
        "initialize",
        "session/new",
        "_identity/read",
        "_account/read",
        "session/close",
    ]
    _assert_no_prompt(fake.methods())


def test_case7b_fetch_account_usage_account_changed_against_fake(
    plugin: Any, make_fake: Any
) -> None:
    module, registered = plugin
    module._save_fingerprint(module._fingerprint_path(), "0" * 16)
    identity = _identity()
    fake = make_fake(
        [
            _respond("session/new", _session_result()),
            _respond("_identity/read", identity),
            _respond("_account/read", _account()),
        ],
        name="usage-mismatch",
    )

    snapshot = registered[0].fetch_account_usage()
    assert snapshot.windows == ()
    assert snapshot.unavailable_reason is not None
    assert "Account changed" in snapshot.unavailable_reason
    assert snapshot.identity == module._compute_fingerprint(identity)
    _assert_no_prompt(fake.methods())
