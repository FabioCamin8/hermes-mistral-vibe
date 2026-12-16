"""Minimal Hermes model provider for stock Mistral Vibe ACP."""

from __future__ import annotations

import atexit
import contextvars
import dataclasses
import hashlib
import importlib
import json
import math
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agent.acp_openai_bridge import (
    completion_to_stream_chunks,
    extract_tool_calls_from_text,
    render_tool_bridge_sections,
)
from providers import register_provider
from providers.base import ProviderProfile

# Children this process started, so an interpreter exit cannot orphan them.
_OWNED: set[subprocess.Popen[str]] = set()


def _stop_owned_group(proc: subprocess.Popen[str], grace: float = 2.0) -> None:
    """Signal the child's *own* process group, never the one we are in.

    Our security review calls the MorezMartin failure CRITICAL: it does
    `killpg(getpgid(child))` on a child that shares Hermes' group, which kills
    Hermes. Since `_spawn` below puts the child in its own session, `pgid` is
    the child's and the guard is belt-and-braces.
    """
    _OWNED.discard(proc)
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        # Leader already gone/reaped. start_new_session made pgid == pid at
        # spawn time, so the group id is still known; grandchildren may remain.
        pgid = proc.pid
    if pgid != proc.pid or pgid == os.getpgrp():
        if proc.poll() is None:
            proc.terminate()
        return
    leader_dead = proc.poll() is not None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        # Escalation is per GROUP: wait until the group is gone, not merely
        # until the leader exits (a grandchild ignoring SIGTERM must still
        # receive SIGKILL).
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + max(grace, 0.1)
        while time.monotonic() < deadline:
            if not leader_dead:
                try:
                    proc.wait(timeout=0.05)
                    leader_dead = True
                except subprocess.TimeoutExpired:
                    pass
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            time.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
    if not leader_dead:
        try:
            proc.wait(timeout=max(grace, 0.1))
        except subprocess.TimeoutExpired:
            proc.kill()


def _stop_all_owned(grace: float = 2.0) -> None:
    for proc in list(_OWNED):
        try:
            _stop_owned_group(proc, grace)
        except Exception:  # the exit path must not raise
            pass
    _OWNED.clear()


atexit.register(_stop_all_owned)

# --- Manual mirrors of vibe_core (keep in sync by hand) ---------------------
# The plugin must work installed alone in a Hermes profile, so it cannot
# import vibe_core. The env allowlist below mirrors
# `vibe_core.runtime.scrub_env`; the gate mirrors `vibe_core.gate.evaluate`
# / `tests/fixtures/gate.md`. The closed allowlist is the point (OWN-2): a config can
# declare any env name to read a key from, so a deny-list is not a control.
# `GIT_PYTHON_GIT_EXECUTABLE` is the one deliberate extra exact name
# (upstream GitPython race workaround, Phase 0). `FAKE_ACP_LOG` mirrors the
# core list so offline fake_acp probes can record the methods sent; a real
# vibe-acp ignores it.
# Exact-name allowlist mirroring vibe_core.runtime._ALLOWED_ENV (core):
_ALLOWED_ENV_EXACT = {
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "VIBE_TOKEN_STORE",
    "FAKE_ACP_LOG",
    "GIT_PYTHON_GIT_EXECUTABLE",
}
# Pinned agent versions (mirror of vibe_core.SUPPORTED_AGENT_VERSIONS).
_SUPPORTED_AGENT_VERSIONS = {"3.2.1", "3.2.3"}
_VERSION_RE = re.compile(r"(?<![0-9.])\d+\.\d+\.\d+(?![0-9A-Za-z.\-+])")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{16}")

# Total budget for one probe (initialize + reads + close). Cold vibe-acp
# initialize measured ~9 s on the Hermes LXC (2026-12-09), so 8 s was too
# small. Note Hermes bounds the /usage plugin hook at 10 s regardless
# (agent/account_usage.py PLUGIN_USAGE_HOOK_DEADLINE_S): fetch_account_usage
# can still fail open on cold/slow hosts, while setup/discover are unbounded.
_PROBE_TIMEOUT_S = 30.0
# Honest probe identity; mirror of vibe_core.CLIENT_INFO.
_PROBE_CLIENT_INFO = {"name": "hermes-mistral-vibe", "version": "0.5.0"}


def _hermes_home() -> Path:
    """Hermes profile home: core resolver when available, else env/default."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        raw = os.environ.get("HERMES_HOME", "").strip()
        return Path(raw).expanduser() if raw else Path.home() / ".hermes"


def _profile_vibe_home() -> Path:
    """The one private VIBE_HOME for this Hermes profile (all paths share it).

    An absolute ``vibe_home`` setting (else ``HMV_VIBE_HOME``) overrides
    ``<hermes profile home>/vibe-home``. Set it per profile: a gateway serving several
    profiles shares one process environment. Never ambient ``~/.vibe`` unless set there.
    """
    override = _setting("vibe_home")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_absolute():
            return candidate
    return _hermes_home() / "vibe-home"


def _vibe_core_module(name: str) -> Any:
    """``vibe_core.<name>``: the copy vendored next to this file first, else an installed one.

    Hermes imports provider plugins as packages, so the vendored copy loads under this
    plugin's own package name: each plugin version gets its own ``vibe_core`` (reload-safe),
    and the gateway's interpreter needs nothing installed.
    """
    if __package__:
        try:
            return importlib.import_module(f"{__package__}.vibe_core.{name}")
        except ModuleNotFoundError as exc:
            if exc.name not in (f"{__package__}.vibe_core", f"{__package__}.vibe_core.{name}"):
                raise
    return importlib.import_module(f"vibe_core.{name}")


PLUGIN_ID = "mistral-vibe-acp"
PROVIDER_NAME = PLUGIN_ID  # model.provider in config.yaml
# Setting -> process env fallback. Settings live in the served profile's config.yaml under
# plugins.entries.mistral-vibe-acp.settings (declared in plugin.yaml's config_schema).
_SETTING_ENV = {
    "persist": "HMV_PERSIST",
    "persist_max_sessions": "HMV_PERSIST_MAX_SESSIONS",
    "persist_idle_s": "HMV_PERSIST_IDLE_S",
    "persist_model": "HMV_PERSIST_MODEL",
    "vibe_home": "HMV_VIBE_HOME",
    "bridge_python": "HMV_BRIDGE_PYTHON",
}


def _plugin_settings() -> Mapping[str, Any]:
    """``plugins.entries.mistral-vibe-acp.settings`` of the served profile (read-only)."""
    try:
        from hermes_cli.config import load_config_readonly

        node: Any = load_config_readonly() or {}
        for key in ("plugins", "entries", PLUGIN_ID, "settings"):
            node = node.get(key) if isinstance(node, Mapping) else None
        return node if isinstance(node, Mapping) else {}
    except Exception:
        return {}


def _setting(key: str) -> str | None:
    """One setting as text: the profile's plugin settings first, then the process env."""
    value = _plugin_settings().get(key)
    if value is None or value == "":
        value = os.environ.get(_SETTING_ENV[key], "").strip() or None
    if isinstance(value, bool):
        return "1" if value else "0"
    return None if value is None else str(value).strip()


def _hermes_root() -> str:
    """The hermes-agent checkout (parent of ``agent/``), from the imported module itself."""
    source = getattr(sys.modules.get("providers"), "__file__", None)
    return str(Path(source).resolve().parents[1]) if source else ""


def _bridge_python() -> str:
    """An interpreter that can import Hermes' tool modules, for the bridge subprocess.

    A managed Hermes install runs a bare interpreter and puts an environment venv's
    site-packages on ``sys.path``: ``sys.executable`` alone lacks Hermes' dependencies
    there (measured: the bridge never started). Prefer that venv's python when its
    version matches ours; an absolute ``bridge_python`` setting overrides.
    """
    override = _setting("bridge_python")
    if override and Path(override).is_absolute():
        return override
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for entry in sys.path:
        site = Path(entry)
        if site.name != "site-packages" or site.parent.name != version:
            continue
        venv = site.parents[2]
        candidate = venv / "bin" / "python"
        if (venv / "pyvenv.cfg").is_file() and candidate.exists():
            return str(candidate)
    return sys.executable


def _bridge_entry() -> dict[str, Any]:
    """The hmv_bridge ``mcpServers`` entry (same for the per-turn and persistent paths)."""
    return {
        "name": "hmv_bridge",
        "command": _bridge_python(),
        "args": [str(Path(__file__).resolve().parent / "bridge_server.py")],
        "env": [
            {"name": "PATH", "value": os.environ.get("PATH", "")},
            {"name": "HERMES_HOME", "value": str(_hermes_home())},
            {"name": "PYTHONPATH", "value": _hermes_root()},
        ],
    }


def _fingerprint_path(vibe_home: Path | None = None) -> Path:
    home = vibe_home if vibe_home is not None else _profile_vibe_home()
    return home.parent / ".hmv-identity-fingerprint"


def _compute_fingerprint(identity: Any) -> str | None:
    """Mirror of vibe_core.gate.identity_fingerprint (16 hex chars)."""
    if not isinstance(identity, dict):
        return None
    user_id = identity.get("id")
    if not isinstance(user_id, str) or not user_id:
        return None
    organization = identity.get("organization")
    if organization is None:
        organization_id = ""
    elif isinstance(organization, dict):
        organization_id = organization.get("id", "")
        if not isinstance(organization_id, str):
            return None
    else:
        return None
    return hashlib.sha256(f"{user_id}:{organization_id}".encode()).hexdigest()[:16]


def _load_stored_fingerprint(path: Path) -> str | None:
    """Load the stored fingerprint (mirror of vibe_core.gate.load_fingerprint).

    Absent -> None; symlink, non-regular (incl. FIFO), non-owner-only, or
    foreign-owned files raise ValueError (validated on the opened fd).
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("fingerprint path is not a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, encoding="utf-8") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("fingerprint path is not a regular file")
        if stat.S_IMODE(opened.st_mode) & 0o077:
            raise ValueError("fingerprint file is not owner-only")
        if hasattr(os, "getuid") and opened.st_uid != os.getuid():
            raise ValueError("fingerprint file is not owned by this user")
        content = handle.read().strip()
    if _FINGERPRINT_RE.fullmatch(content) is None:
        raise ValueError("fingerprint file is malformed")
    return content


def _allowed_child_env(base: Mapping[str, str], vibe_home: Path | None = None) -> dict[str, str]:
    """Filter `base` to the closed allowlist; force telemetry off (OWN-2).

    `VIBE_HOME` is never passed through from `base`: it is set explicitly to
    the profile's private home so setup probes and turns see the same account.
    """
    env = {key: value for key, value in base.items() if key in _ALLOWED_ENV_EXACT}
    env.setdefault("GIT_PYTHON_GIT_EXECUTABLE", "/usr/bin/git")
    env["VIBE_HOME"] = str(vibe_home if vibe_home is not None else _profile_vibe_home())
    # File token store inside the profile home: never the shared OS keyring,
    # so two profiles on one machine cannot share credentials via the keyring.
    env["VIBE_TOKEN_STORE"] = "file"
    env["VIBE_ENABLE_TELEMETRY"] = "false"
    pycache = _bytecode_cache_dir()
    if pycache is not None:
        env["PYTHONPYCACHEPREFIX"] = pycache
    return env


def _bytecode_cache_dir() -> str | None:
    """vibe_core.runtime.bytecode_cache_dir (saves ~5 s per vibe-acp start); None without vibe_core."""
    try:
        return _vibe_core_module("runtime").bytecode_cache_dir()
    except Exception:
        return None


def _check_agent_version(result: Any) -> None:
    """Refuse an initialize result outside the pinned version window."""
    version = None
    if isinstance(result, dict):
        info = result.get("agentInfo")
        version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str) or version not in _SUPPORTED_AGENT_VERSIONS:
        supported = ", ".join(sorted(_SUPPORTED_AGENT_VERSIONS))
        raise RuntimeError(f"unsupported ACP agent version (supported: {supported})")


def models_from_config_options(config_options: Any) -> list[dict[str, str]]:
    """Pure mapping of a `session/new` model configOption to Hermes models."""
    if not isinstance(config_options, list):
        return []
    model_option = next(
        (option for option in config_options if isinstance(option, dict) and option.get("id") == "model"),
        None,
    )
    if not isinstance(model_option, dict):
        return []
    options = model_option.get("options")
    if not isinstance(options, list):
        return []
    models: list[dict[str, str]] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        value = option.get("value")
        if not isinstance(value, str) or not value:
            continue
        name = option.get("name")
        description = option.get("description")
        models.append(
            {
                "id": value,
                "label": name if isinstance(name, str) and name else value,
                "note": description if isinstance(description, str) else "",
            }
        )
    return models


def _run_probe(
    command: str,
    env: Mapping[str, str],
    cwd: str,
    *,
    auth: bool = False,
    session: bool = False,
    account: bool = False,
    identity: bool = False,
    timeout: float = _PROBE_TIMEOUT_S,
) -> dict[str, Any]:
    """Run non-billable ACP calls against a throwaway vibe-acp process.

    Never sends `session/prompt`. Server fs/terminal requests are answered
    with an error; child error details are not echoed (generic messages
    only), so a probe failure cannot leak child output upstream.
    """
    proc = subprocess.Popen(
        [command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        cwd=cwd,
        env=_allowed_child_env(env),
        start_new_session=True,
    )
    _OWNED.add(proc)
    lines: queue.Queue[str | None] = queue.Queue()

    def _pump() -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    lines.put(line)
        except Exception:
            pass
        finally:
            lines.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    deadline = time.monotonic() + timeout
    next_id = 0
    session_id: str | None = None
    results: dict[str, Any] = {}

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal next_id
        if proc.stdin is None:
            raise RuntimeError("probe process has no stdin")
        next_id += 1
        request_id = next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError("probe stdin closed") from exc
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"probe timed out waiting for {method}")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise RuntimeError(f"probe timed out waiting for {method}") from None
            if line is None:
                raise RuntimeError(f"probe process ended during {method}")
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError("probe received invalid JSON") from exc
            if not isinstance(message, dict):
                raise RuntimeError("probe received a non-object message")
            if isinstance(message.get("method"), str) and "id" in message:
                # Server-initiated request (fs/terminal/...): deny, keep waiting.
                denied = {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "denied by probe client"},
                }
                try:
                    proc.stdin.write(json.dumps(denied) + "\n")
                    proc.stdin.flush()
                except OSError as exc:
                    raise RuntimeError("probe stdin closed") from exc
                continue
            if isinstance(message.get("method"), str):
                continue  # notification
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError(f"{method} failed")
            result = message.get("result")
            if not isinstance(result, dict):
                raise RuntimeError(f"{method} result was not an object")
            return result

    try:
        results["initialize"] = request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": _PROBE_CLIENT_INFO,
            },
        )
        _check_agent_version(results["initialize"])
        if auth:
            results["auth"] = request("_auth/status", {})
        if session:
            new_session = request("session/new", {"cwd": cwd, "mcpServers": []})
            results["session"] = new_session
            candidate = new_session.get("sessionId")
            if not isinstance(candidate, str) or not candidate:
                raise RuntimeError("session/new did not return a sessionId")
            session_id = candidate
            if identity:
                results["identity"] = request("_identity/read", {"sessionId": session_id})
            if account:
                results["account"] = request("_account/read", {"sessionId": session_id})
        return results
    finally:
        if session_id is not None:
            try:
                request("session/close", {"sessionId": session_id})
            except Exception:
                pass
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            _stop_owned_group(proc, grace=0.5)
        except Exception:
            pass


def _probe_login(command: str, env: Mapping[str, str], cwd: str) -> bool:
    """Non-billable sign-in probe: initialize + `_auth/status` only."""
    results = _run_probe(command, env, cwd, auth=True)
    auth = results.get("auth")
    return isinstance(auth, dict) and auth.get("authenticated") is True


def _probe_session(
    command: str,
    env: Mapping[str, str],
    cwd: str,
    *,
    include_account: bool = True,
    include_identity: bool = False,
) -> dict[str, Any]:
    """Non-billable probe: initialize + session/new (+ reads) (+close)."""
    return _run_probe(
        command, env, cwd, session=True, account=include_account, identity=include_identity
    )


def _resolved_vibe_acp_command(profile: Any) -> str | None:
    """Resolve vibe-acp via the profile's env vars, then its command, then PATH.

    An explicit env override that does not resolve returns None (never a
    silent fallback to a different binary on PATH).
    """
    overrides: list[str] = []
    for var in getattr(profile, "process_command_env_vars", ()) or ():
        if isinstance(var, str):
            value = os.environ.get(var, "").strip()
            if value:
                overrides.append(value)
    if overrides:
        for candidate in overrides:
            found = shutil.which(candidate)
            if found:
                return found
        return None
    candidates: list[str] = []
    command = getattr(profile, "process_command", None)
    if isinstance(command, str) and command.strip():
        candidates.append(command.strip())
    if "vibe-acp" not in candidates:
        candidates.append("vibe-acp")
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _parse_reset_at(value: Any) -> datetime | None:
    """Parse an ISO8601 reset timestamp; naive values are taken as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


# --- Persistent sessions (opt-in: setting persist: true) ------------------------
#
# One vibe-acp process + one gated ACP session per Hermes conversation
# (vibe_core.session_pool), keyed by Hermes' HERMES_SESSION_ID. The first
# completion of a conversation sends Hermes' full rendered prompt; later ones
# send only what Hermes appended since (user message, tool results). Anything
# else -- edited/compressed history, a changed toolset, a dead process -- gets a
# fresh session with the full prompt. Auxiliary calls (titles, summaries) borrow
# the warm spare for one fresh session. A pre-warmed spare makes a new
# conversation's first turn warm too; a full pool falls back to the per-turn path.

_PERSIST_GENERATION = time.time_ns()  # newer plugin versions win the shared pool registry
_PERSIST_REGISTRY = sys.modules.setdefault("_hmv_persistent_pools", type(sys)("_hmv_persistent_pools"))
_PERSIST_REGISTRY.__dict__.setdefault("lock", threading.Lock())
_PERSIST_REGISTRY.__dict__.setdefault("pools", {})  # profile home -> (generation, SessionPool)
_PERSIST_SETUP_TIMEOUT_S = 120.0


def _persist_settings() -> dict[str, Any] | None:
    """The profile's persistent-session settings, or None when the mode is off."""
    if (_setting("persist") or "").lower() not in ("1", "true", "yes", "on"):
        return None

    def number(name: str, default: float, low: float) -> float:
        try:
            return max(low, float(_setting(name) or default))
        except ValueError:
            return default

    return {"max_sessions": int(number("persist_max_sessions", 3, 1)),
            "idle_s": number("persist_idle_s", 600, 30)}


def _persist_log(home: Path | None = None, **fields: Any) -> None:
    """Metadata-only JSON line in <profile>/logs/hmv-persist.log (never prompt or reply text).

    Worker threads must pass *home*: Hermes' profile context does not follow new threads."""
    try:
        path = (home or _hermes_home()) / "logs" / "hmv-persist.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), **fields}, sort_keys=True) + "\n")
    except OSError:
        pass


def _persist_pool(settings: dict[str, Any]) -> Any:
    """This profile's pool, owned by the newest loaded plugin version (None for older ones)."""
    pool_mod = _vibe_core_module("session_pool")
    home = _hermes_home()
    key = str(home)
    with _PERSIST_REGISTRY.lock:
        current = _PERSIST_REGISTRY.pools.get(key)
        if current is not None:
            generation, pool = current
            if generation == _PERSIST_GENERATION and not pool.closed:
                return pool
            if generation > _PERSIST_GENERATION:
                return None  # a newer version owns it: this stale copy uses the per-turn path
            pool.shutdown()  # retire the older version's processes (busy turns finish first)
            _persist_log(event="pool_retired")
        pool = pool_mod.SessionPool(max_sessions=settings["max_sessions"], idle_s=settings["idle_s"],
                                    on_event=lambda **fields: _persist_log(home, **fields))
        _PERSIST_REGISTRY.pools[key] = (_PERSIST_GENERATION, pool)
    pool.start()
    return pool


_USAGE_MAX_AGE_S = 300.0  # same bound as the turn gate's cache (GateConfig.cache_ttl_s)


def _persist_account_snapshot() -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Identity + account from this profile's live pool (never starts one), or None."""
    if _persist_settings() is None:
        return None
    with _PERSIST_REGISTRY.lock:
        current = _PERSIST_REGISTRY.pools.get(str(_hermes_home()))
    if current is None or current[0] != _PERSIST_GENERATION or current[1].closed:
        return None
    try:
        return current[1].account_snapshot(_USAGE_MAX_AGE_S)
    except Exception:
        return None


def _persist_shutdown_owned() -> None:
    with _PERSIST_REGISTRY.lock:
        owned = [(k, p) for k, (g, p) in _PERSIST_REGISTRY.pools.items() if g == _PERSIST_GENERATION]
        for key, _ in owned:
            _PERSIST_REGISTRY.pools.pop(key, None)
    for _, pool in owned:
        pool.shutdown()


atexit.register(_persist_shutdown_owned)


def _session_command() -> tuple[str, ...]:
    # The profile's process_command_env_vars override (HMV_VIBE_ACP), else vibe-acp.
    return ((os.environ.get("HMV_VIBE_ACP") or "").strip() or "vibe-acp",)


def _session_spec(model: str) -> Any:
    pool_mod = _vibe_core_module("session_pool")
    return pool_mod.SessionSpec(vibe_home=_profile_vibe_home(), model=model, agent="hermes", thinking="low",
                                persona="", bridge_server=pool_mod.freeze_bridge(_bridge_entry()),
                                command=_session_command(), timeout=_PERSIST_SETUP_TIMEOUT_S)


def _in_auxiliary_call() -> bool:
    """True inside Hermes' auxiliary ``call_llm`` (titles, summaries, vision...)."""
    try:
        aux = importlib.import_module("agent.auxiliary_client")
        marker = getattr(aux, "_RELAY_AUX_CALL_CONTEXT", None)
        return marker is not None and marker.get() is not None
    except Exception:
        return False


def _conversation_id() -> str:
    try:
        from gateway.session_context import get_session_env

        return get_session_env("HERMES_SESSION_ID", "") or ""
    except Exception:
        return ""


# Hermes' ACP prompt rendering (agent/acp_client.py, MIT licence), copied so the plugin uses
# only documented interfaces; render_tool_bridge_sections is Hermes' public bridge text.
_ROLE_LABELS = {
    "system": "System", "user": "User", "assistant": "Assistant", "tool": "Tool", "context": "Context",
}
_PROMPT_PREAMBLE = (
    "You are being used as the active ACP agent backend for Hermes.",
    "Use ACP capabilities to complete tasks.",
    "IMPORTANT: If you take an action with a tool, you MUST output tool calls using "
    "<tool_call>{...}</tool_call> blocks with JSON exactly in OpenAI function-call shape.",
    "If no tool is needed, answer normally.",
)
_DEFAULT_TIMEOUT_S = 900.0


def _render_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        if isinstance(content.get("content"), str):
            return content["content"].strip()
        return json.dumps(content, ensure_ascii=True)
    if isinstance(content, list):
        parts = [item if isinstance(item, str) else item["text"].strip() for item in content
                 if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("text"), str)
                                              and item["text"].strip())]
        return "\n".join(parts).strip()
    return str(content).strip()


def _format_messages_as_prompt(messages: list[dict[str, Any]], *, tools: Any = None, tool_choice: Any = None,
                               **_: Any) -> str:
    """The full first prompt: preamble, Hermes' tool bridge text, then the labelled transcript."""
    sections: list[str] = [*_PROMPT_PREAMBLE, *render_tool_bridge_sections(tools, tool_choice)]
    transcript = []
    for message in (m for m in messages if isinstance(m, dict)):
        role = str(message.get("role") or "unknown").strip().lower()
        if rendered := _render_message_content(message.get("content")):
            transcript.append(f"{_ROLE_LABELS.get(role, 'Context')}:\n{rendered}")
    if transcript:
        sections.append("Conversation transcript:\n\n" + "\n\n".join(transcript))
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


def _effective_timeout(timeout: Any) -> float:
    """A float or httpx.Timeout-like object as wall-clock seconds (largest component wins)."""
    if isinstance(timeout, (int, float)):
        return float(timeout)
    candidates = [getattr(timeout, attr, None) for attr in ("read", "write", "connect", "pool", "timeout")]
    return max((float(v) for v in candidates if isinstance(v, (int, float))), default=_DEFAULT_TIMEOUT_S)


def _message_digest(message: Any) -> str:
    if not isinstance(message, dict):
        return "-"
    material = {
        "role": message.get("role"),
        "content": _render_message_content(message.get("content")),
        "tool_calls": message.get("tool_calls"),
        "tool_call_id": message.get("tool_call_id"),
        "name": message.get("name"),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _tools_digest(tools: Any, tool_choice: Any) -> str:
    material = json.dumps([tools, tool_choice], sort_keys=True, default=str)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _render_delta(messages: list[Any]) -> str:
    """Hermes' transcript rendering for the appended messages only (assistant turns are Vibe's own)."""
    labels = _ROLE_LABELS
    parts = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "unknown").strip().lower()
        if role == "assistant":
            continue
        body = _render_message_content(message.get("content"))
        if body:
            parts.append(f"{labels.get(role, 'Context')}:\n{body}")  # always labelled: never a leading "/"
    return "\n\n".join(parts)


def _continues(messages: list[Any], digests: list[str], previous: list[str]) -> bool:
    """*messages* extend what Vibe already holds (*previous*) by Vibe's reply plus new messages."""
    return (bool(previous) and len(messages) > len(previous) and digests[: len(previous)] == previous
            and messages[len(previous)].get("role") == "assistant")


def _resume_miss(saved: Any, spec_digest: str, tools_digest: str, messages: list[Any],
                 digests: list[str]) -> str | None:
    """Why a saved session cannot be resumed (None = it can); logged, never message text."""
    if not saved:
        return "none"
    if saved.get("spec") != spec_digest:
        return "spec"
    if saved.get("tools") != tools_digest:
        return "tools"
    previous = saved.get("digests") or []
    if _continues(messages, digests, previous):
        return None
    differ = next((i for i, (a, b) in enumerate(zip(previous, digests, strict=False)) if a != b), None)
    return "history" if differ is None else f"history@{differ}"


_RESUME_FAILURES = {
    "busy": "the saved Vibe session is open in another vibe-acp process (another gateway or a vibe "
            "client on the same VIBE_HOME); close it there to resume. Sending the full history instead.",
    "not_found": "Vibe no longer has the saved session (deleted or a different VIBE_HOME). "
                 "Sending the full history instead.",
}


def _resume_failure(exc: BaseException) -> tuple[str, str]:
    """Why session/resume failed, as a fixed cause and sentence (never Vibe's message: it names ids)."""
    seen: BaseException | None = exc
    while seen is not None:
        data = getattr(seen, "data", None)
        code = data.get("harnessCode") if isinstance(data, dict) else None
        text = str(getattr(seen, "message", None) or seen).lower()
        # Vibe 3.2.3: -31011 "This session is open in another Vibe window"; newer: harnessCode session_busy
        if code == "session_busy" or getattr(seen, "code", None) == -31011 or "open in another" in text \
                or "already open" in text:
            return "busy", _RESUME_FAILURES["busy"]
        if code == "session_not_found" or "not found" in text:
            return "not_found", _RESUME_FAILURES["not_found"]
        seen = seen.__cause__
    return "other", "session/resume failed; sending the full history instead."


# Conversation -> the Vibe session holding it, so a restarted gateway resumes it (session/resume)
# instead of resending the whole history. Hashes only: never message text or the session key.
_STORE_LOCK = threading.Lock()
_STORE_MAX = 64


def _store_key(conversation_key: str) -> str:
    return hashlib.sha256(conversation_key.encode()).hexdigest()[:32]


def _spec_digest(spec: Any) -> str:
    # Hermes runs user provider plugins from a fresh copy per process (runtime/provider-plugins/
    # owned-<random>/), so the bridge script path changes on every restart: compare its file name.
    bridge = spec.bridge_server and tuple(
        (k, tuple(Path(a).name for a in v) if k == "args" else v) for k, v in spec.bridge_server)
    return hashlib.sha256(repr(dataclasses.replace(spec, bridge_server=bridge)).encode()).hexdigest()[:16]


def _store_path() -> Path:
    return _hermes_home() / "cache" / "hmv-sessions.json"


def _store_read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store_get(key: str) -> dict[str, Any] | None:
    record = _store_read(_store_path()).get(key)
    ok = isinstance(record, dict) and isinstance(record.get("session_id"), str) and isinstance(
        record.get("digests"), list)
    return record if ok else None


def _store_put(key: str, record: dict[str, Any] | None) -> None:
    path = _store_path()
    with _STORE_LOCK:
        data = _store_read(path)
        if record is None and key not in data:
            return
        if record is None:
            data.pop(key, None)
        else:
            data[key] = {**record, "ts": round(time.time())}
        records = [(k, v) for k, v in data.items() if isinstance(v, dict)]
        data = dict(sorted(records, key=lambda item: item[1].get("ts", 0))[-_STORE_MAX:])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True)
            tmp.replace(path)
        except OSError:
            pass


class _Usage(SimpleNamespace):
    """OpenAI-shaped usage; ``model_dump`` is how Hermes keeps it as ``raw_usage`` (cost hook)."""

    def model_dump(self) -> dict[str, Any]:
        data = {k: v for k, v in vars(self).items() if k != "prompt_tokens_details"}
        return {**data, "prompt_tokens_details": dict(vars(self.prompt_tokens_details))}


def _completion_from_reply(text: str, usage: dict[str, Any], model: str, reply: Any = None) -> Any:
    from types import SimpleNamespace

    def count(*names: str) -> int:
        value = next((usage.get(n) for n in names if isinstance(usage.get(n), (int, float))), 0)
        return int(value)

    tool_calls, cleaned = extract_tool_calls_from_text(text)
    message = SimpleNamespace(content=cleaned, tool_calls=tool_calls, reasoning=None, reasoning_content=None,
                              reasoning_details=None)
    prompt_tokens = count("inputTokens", "input_tokens")
    completion_tokens = count("outputTokens", "output_tokens")
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
        usage=_Usage(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            total_tokens=count("totalTokens", "total_tokens") or prompt_tokens + completion_tokens,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=count("cachedReadTokens", "cached_read_tokens")),
            vibe_cost_usd=getattr(reply, "cost_usd", None),
            vibe_payg=getattr(getattr(reply, "gate", None), "payg_state", None)),
        model=model,
    )


def _cost_field(reply: Any) -> dict[str, Any]:
    cost = getattr(reply, "cost_usd", None)
    return {} if cost is None else {"cost_usd": cost}


def _tools_field(reply: Any) -> dict[str, Any]:
    """Tool-call metadata for the log line (Hermes has no provider hook to show it yet)."""
    tools = getattr(reply, "tools", None)
    return {"tools": tools} if tools else {}


_TOOL_CALL_OPEN = "<tool_call>"


def _marker_prefix_len(text: str) -> int:
    """Length of the longest end of *text* that could start a ``<tool_call>`` tag."""
    for size in range(min(len(text), len(_TOOL_CALL_OPEN) - 1), 0, -1):
        if _TOOL_CALL_OPEN.startswith(text[-size:]):
            return size
    return 0


def _delta_chunk(model: str, *, content: str | None = None, reasoning: str | None = None) -> Any:
    delta = SimpleNamespace(role="assistant", content=content, tool_calls=None, reasoning_content=reasoning,
                            reasoning=reasoning)
    return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)], model=model,
                           usage=None)


def _probe_bridge(entry: dict[str, Any], timeout: float = 60.0) -> list[str] | str:
    """Start the bridge like Vibe would (MCP initialize + tools/list, non-billable).

    Returns the tool names, or an error string."""
    payload = "".join(json.dumps(m) + "\n" for m in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": _PROBE_CLIENT_INFO}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    env = {e["name"]: e["value"] for e in entry.get("env", [])}
    try:
        done = subprocess.run([entry["command"], *entry.get("args", [])], input=payload, capture_output=True,
                              text=True, timeout=timeout, env=env, start_new_session=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    for line in done.stdout.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("id") == 2:
            tools = (message.get("result") or {}).get("tools") or []
            return sorted(str(t.get("name")) for t in tools if isinstance(t, dict))
    return f"no tools/list reply (exit {done.returncode})"


def _vibe_interpreter(command: tuple[str, ...]) -> str | None:
    """The interpreter a ``vibe-acp`` launcher names in its shebang (None when not an absolute one)."""
    path = shutil.which(command[0]) if command else None
    try:
        with open(path or "", "rb") as fh:
            first = fh.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        return None
    interpreter = first[2:].strip().split(" ")[0] if first.startswith("#!") else ""
    return interpreter if os.path.isabs(interpreter) and "python" in Path(interpreter).name else None


def _vibe_mcp_missing(command: tuple[str, ...], timeout: float = 15.0) -> bool:
    """True only when Vibe's interpreter clearly lacks ``cryptography.exceptions``.

    Vibe's MCP client imports it; without it Vibe drops every MCP server, the bridge included, while
    its own turns still run. Any other failure (no interpreter, timeout, unrelated error) is False,
    so the warning never names the wrong cause."""
    interpreter = _vibe_interpreter(command)
    if interpreter is None:
        return False
    try:
        done = subprocess.run([interpreter, "-I", "-c", "import cryptography.exceptions"],
                              capture_output=True, text=True, timeout=timeout,
                              env={"PATH": os.environ.get("PATH", "")}, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode != 0 and "cryptography" in done.stderr and (
        "ModuleNotFoundError" in done.stderr or "ImportError" in done.stderr)


def _in_gateway_process() -> bool:
    forced = (os.environ.get("HMV_PERSIST_PREWARM") or "").strip()
    if forced in ("0", "1"):
        return forced == "1"
    return sys.argv[1:3] == ["gateway", "run"]


def _persist_prewarm_at_load() -> None:
    """Gateway only: build the spare and check the bridge as soon as the plugin loads."""
    try:
        if not _in_gateway_process():
            return
        settings = _persist_settings()
        model = _setting("persist_model") or _configured_model()
        if settings is None or not model:
            return
        pool = _persist_pool(settings)
        if pool is None:
            return
        spec = _session_spec(model)
        home, entry = _hermes_home(), _bridge_entry()  # resolved here: the thread has no profile context
        command = _session_command()
    except Exception as exc:  # prewarm is an optimisation; never break plugin loading
        _persist_log(event="prewarm_skipped", error=type(exc).__name__)
        return

    def probe() -> None:
        tools = _probe_bridge(entry)
        if isinstance(tools, str) or not set(_BRIDGE_TOOLS) <= set(tools):
            detail = tools if isinstance(tools, str) else "missing tools"
            _persist_log(home, event="bridge_probe_failed", detail=detail)
        else:
            _persist_log(home, event="bridge_probe_ok", tools=len(tools))
        if _vibe_mcp_missing(command):
            _persist_log(home, event="vibe_mcp_unavailable",
                         detail="Vibe's interpreter cannot import cryptography.exceptions, so Vibe "
                                "drops every MCP server (no Hermes tools). Reinstall mistral-vibe.")

    # The spare build starts now (its own thread), so a turn arriving right after a load or a
    # restart waits for it instead of starting a second process; the bridge check runs alongside.
    try:
        pool.prewarm(spec)
    except Exception as exc:
        _persist_log(home, event="prewarm_skipped", error=type(exc).__name__)
    threading.Thread(target=probe, name="hmv-persist-bridge-probe", daemon=True).start()


_BRIDGE_TOOLS = ("memory", "todo_list", "skill_view", "skills_list")


def _configured_model() -> str | None:
    """The profile's default model when this provider is its configured one."""
    try:
        from hermes_cli.config import load_config_readonly

        model = (load_config_readonly() or {}).get("model") or {}
    except Exception:
        return None
    if not isinstance(model, dict) or model.get("provider") != PROVIDER_NAME:
        return None
    return model["default"] if isinstance(model.get("default"), str) else None
    return None


class VibeClient:
    """OpenAI-client facade over Vibe ACP sessions: the shape ``create_client`` returns.

    Every turn runs on a vibe_core ``PersistentSession`` -- the conversation's warm one
    (setting ``persist``), the warm spare for an auxiliary call, else a one-shot session
    closed after the turn. Each open passes the account gate and confirms the explicit
    model before any prompt. Only documented Hermes interfaces are used.
    """

    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True
    label = "Mistral Vibe"
    marker_base_url = "acp://mistral-vibe"
    placeholder_model = "acp"
    # Last account-gate verdict (OWN-5); diagnostics/tests surface.
    last_gate_allow: bool | None = None
    last_gate_reason: str = "not_evaluated"
    last_gate_payg_state: str = "n/a"

    def __init__(self, *, api_key: str | None = None, base_url: str | None = None, **_: Any) -> None:
        # Hermes also passes command/args: the session command is resolved like the pool's
        # (HMV_VIBE_ACP, else vibe-acp) so a turn always matches the warm spare.
        self.api_key = api_key or self.placeholder_model
        self.base_url = base_url or self.marker_base_url
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))
        self.is_closed = False
        self._persist_inflight: Any = None
        self._on_update: Any = None  # set while a streamed turn runs

    def _create_chat_completion(
        self, *, model: str | None = None, messages: list[dict[str, Any]] | None = None, timeout: Any = None,
        tools: list[dict[str, Any]] | None = None, tool_choice: Any = None, stream: bool = False, **_: Any,
    ) -> Any:
        model = str(model or "").strip()
        if not model or model == self.placeholder_model:
            raise RuntimeError(f"{self.label} requires an explicit model.")
        messages = [m for m in (messages or []) if isinstance(m, dict)]
        spec = _session_spec(model)
        if stream:
            return self._stream(spec, model, messages, tools, tool_choice, timeout)
        reply = self._turn(spec, model, messages, tools, tool_choice, timeout)
        return _completion_from_reply(reply.text, reply.usage, model, reply)

    def _turn(self, spec: Any, model: str, messages: list[dict[str, Any]], tools: Any, tool_choice: Any,
              timeout: Any) -> Any:
        reply = self._pooled_turn(spec, model, messages, tools, tool_choice, timeout)
        if reply is None:
            reply = self._one_shot_turn(spec, model, messages, tools, tool_choice, timeout)
        return reply

    def _stream(self, spec: Any, model: str, messages: list[dict[str, Any]], tools: Any, tool_choice: Any,
                timeout: Any) -> Any:
        """OpenAI stream chunks as Vibe sends them: text and reasoning deltas, then tool calls,
        finish reason and usage. Text from a ``<tool_call>`` block on is held back (it becomes
        tool calls at the end). Closing the stream early cancels the turn."""
        events: queue.Queue[tuple[str, str] | None] = queue.Queue()
        outcome: dict[str, Any] = {}

        def on_update(notification: dict[str, Any]) -> None:
            update = (notification.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            content = update.get("content")
            text = content.get("text") if isinstance(content, dict) else None
            if kind in ("agent_message_chunk", "agent_thought_chunk") and isinstance(text, str) and text:
                events.put((kind, text))

        def run() -> None:
            self._on_update = on_update
            try:
                outcome["reply"] = self._turn(spec, model, messages, tools, tool_choice, timeout)
            except BaseException as exc:  # re-raised in the consumer's thread
                outcome["error"] = exc
            finally:
                self._on_update = None
                events.put(None)

        context = contextvars.copy_context()  # the turn needs Hermes' profile and session context
        worker = threading.Thread(target=context.run, args=(run,), name="hmv-stream", daemon=True)
        worker.start()
        shown, held, hidden = "", "", False
        try:
            while (item := events.get()) is not None:
                kind, text = item
                if kind == "agent_thought_chunk":
                    yield _delta_chunk(model, reasoning=text)
                    continue
                if hidden:
                    continue
                held += text
                cut = held.find(_TOOL_CALL_OPEN)
                if cut >= 0:
                    out, held, hidden = held[:cut], "", True
                else:
                    keep = _marker_prefix_len(held)
                    out, held = held[: len(held) - keep], held[len(held) - keep:]
                if out:
                    shown += out
                    yield _delta_chunk(model, content=out)
        finally:
            if worker.is_alive():  # the consumer stopped early: stop the turn as well
                self.cancel()
                worker.join(30)
        if "error" in outcome:
            raise outcome["error"]
        reply = outcome["reply"]
        completion = _completion_from_reply(reply.text, reply.usage, model, reply)
        message = completion.choices[0].message
        # The parser strips and joins what surrounds the tool calls: send only what was not shown.
        # shortcut: a bare-JSON tool call (no <tool_call> tag, Hermes' fallback parse) has already been
        # streamed as text; upgrade if Vibe is seen emitting untagged calls.
        rest, done = message.content or "", shown.strip()
        message.content = rest[len(done):].strip() if rest.startswith(done) else ""
        yield from completion_to_stream_chunks(completion)

    def _pooled_turn(self, spec: Any, model: str, messages: list[dict[str, Any]], tools: Any,
                     tool_choice: Any, timeout: Any) -> Any:
        """The turn on a pooled session; None = no pool for it (one-shot path)."""
        settings = _persist_settings()
        if settings is None:
            return None
        auxiliary = _in_auxiliary_call()
        conversation_id = _conversation_id()
        if not auxiliary and not conversation_id:
            return None
        pool = _persist_pool(settings)
        if pool is None:
            return None
        try:
            if auxiliary:
                return self._auxiliary_turn(pool, spec, model, messages, tools, tool_choice, timeout)
            with pool.conversation(f"{model}|{conversation_id}") as conv:
                return self._persistent_turn(pool, conv, spec, model, messages, tools, tool_choice, timeout)
        except _vibe_core_module("session_pool").PoolFull:
            _persist_log(event="pool_full")
            return None

    def _one_shot_turn(self, spec: Any, model: str, messages: list[dict[str, Any]], tools: Any,
                       tool_choice: Any, timeout: Any) -> Any:
        """One session for this turn only (persist off, no conversation id, or a full pool)."""
        began = time.monotonic()
        text = _format_messages_as_prompt(messages, tools=tools, tool_choice=tool_choice)
        session = _vibe_core_module("session_pool").PersistentSession(spec)
        try:
            ready = time.monotonic()
            reply = self._prompt_cancellable(session, text, timeout)
        finally:
            session.close()
        self._note_gate(reply)
        _persist_log(event="completion", mode="one_shot", n_msgs=len(messages), prompt_chars=len(text),
                     setup_s=round(ready - began, 2), prompt_s=round(reply.prompt_s, 2),
                     tokens={k: v for k, v in reply.usage.items() if isinstance(v, (int, float))},
                     **_cost_field(reply), **_tools_field(reply))
        return reply

    def _note_gate(self, reply: Any) -> None:
        self.last_gate_allow = reply.gate.allow
        self.last_gate_reason = reply.gate.reason
        self.last_gate_payg_state = reply.gate.payg_state

    def _persistent_turn(self, pool: Any, conv: Any, spec: Any, model: str, messages: list[dict[str, Any]],
                         tools: Any, tool_choice: Any, timeout: Any) -> Any:
        began = time.monotonic()
        digests = [_message_digest(m) for m in messages]
        tools_digest = _tools_digest(tools, tool_choice)
        store_key, spec_digest = _store_key(conv.key), _spec_digest(spec)
        state, reason, text, resume_id, miss = conv.state, None, "", None, None
        if conv.session is None:
            reason = "new"
            saved = _store_get(store_key)
            miss = _resume_miss(saved, spec_digest, tools_digest, messages, digests)
            if miss is None:
                resume_id, text = saved.get("session_id"), _render_delta(messages[len(saved["digests"]) + 1:])
        elif not conv.session.alive:
            reason = "dead"
        elif state.get("spec") != spec or state.get("tools") != tools_digest:
            reason = "config"
        elif not _continues(messages, digests, state.get("digests") or []):
            reason = "history"  # edited, retried or compressed history: Vibe's copy no longer matches
        else:
            text = _render_delta(messages[len(state["digests"]) + 1 :])
            reason = None if text else "empty_delta"
        try:
            if reason is None:
                mode = "reuse"
            else:
                state.clear()
                mode = pool.open_session(conv, spec)
                if isinstance(resume_id, str) and text and self._resumed(conv, resume_id):
                    mode, reason = f"{mode}+resume", "resumed"
                else:
                    if resume_id is not None:
                        reason = "resume_failed"
                        if not conv.session.alive:
                            mode = pool.open_session(conv, spec)
                    text = _format_messages_as_prompt(
                        messages, model=model, tools=tools, tool_choice=tool_choice)
            session = conv.session
            ready = time.monotonic()
            reply = self._prompt_cancellable(session, text, timeout)
        except BaseException as exc:
            pool.discard(conv)  # never reuse a session whose open or turn failed
            _store_put(store_key, None)
            _persist_log(event="completion_failed", error=type(exc).__name__,
                         reason=getattr(exc, "gate_reason", None) or getattr(exc, "category", None))
            raise
        if reply.stop_reason == "cancelled":
            # Vibe holds a half turn Hermes will not replay: the next turn opens a fresh session.
            state.clear()
            _store_put(store_key, None)
            _persist_log(event="cancelled", mode=mode, prompt_s=round(reply.prompt_s, 2))
            return reply
        state.update(spec=spec, tools=tools_digest, digests=digests)
        _store_put(store_key, {"session_id": session.session_id, "spec": spec_digest, "tools": tools_digest,
                               "digests": digests})
        self._note_gate(reply)
        _persist_log(event="completion", mode=mode, reason=reason, resume_miss=miss, n_msgs=len(messages),
                     prompt_chars=len(text), setup_s=round(ready - began, 2),
                     prompt_s=round(reply.prompt_s, 2),
                     ttft_s=None if reply.ttft_s is None else round(reply.ttft_s, 2),
                     tokens={k: v for k, v in reply.usage.items() if isinstance(v, (int, float))},
                     **_cost_field(reply), **_tools_field(reply), **pool.stats())
        return reply

    @staticmethod
    def _resumed(conv: Any, resume_id: str) -> bool:
        """Reattach the conversation's Vibe session saved before a restart; False = use a fresh one."""
        try:
            with conv.session.lock:
                conv.session.renew(resume_id=resume_id)
            return True
        except Exception as exc:  # renew closed the process; the caller opens another
            cause, detail = _resume_failure(exc)
            _persist_log(event="resume_failed", error=type(exc).__name__, cause=cause, detail=detail,
                         reason=getattr(exc, "gate_reason", None) or getattr(exc, "category", None))
            return False

    def _auxiliary_turn(self, pool: Any, spec: Any, model: str, messages: list[dict[str, Any]],
                        tools: Any, tool_choice: Any, timeout: Any) -> Any:
        """A one-shot call (title, summary...): a fresh session on the warm spare, never a conversation's."""
        began = time.monotonic()
        text = _format_messages_as_prompt(messages, model=model, tools=tools, tool_choice=tool_choice)
        try:
            with pool.borrow(spec) as (session, mode):
                ready = time.monotonic()
                reply = self._prompt_cancellable(session, text, timeout)
        except BaseException as exc:
            _persist_log(event="aux_failed", error=type(exc).__name__,
                         reason=getattr(exc, "gate_reason", None) or getattr(exc, "category", None))
            raise
        self._note_gate(reply)
        _persist_log(event="aux_completion", mode=mode, n_msgs=len(messages), prompt_chars=len(text),
                     setup_s=round(ready - began, 2), prompt_s=round(reply.prompt_s, 2),
                     tokens={k: v for k, v in reply.usage.items() if isinstance(v, (int, float))},
                     **_cost_field(reply), **_tools_field(reply), **pool.stats())
        return reply

    def _prompt_cancellable(self, session: Any, text: str, timeout: Any) -> Any:
        self._persist_inflight = session
        try:
            with session.lock:
                if self._cancel_event().is_set():
                    raise InterruptedError("cancelled before the prompt was sent")
                return session.prompt(text, timeout=_effective_timeout(timeout), on_update=self._on_update)
        finally:
            self._persist_inflight = None

    def _cancel_event(self) -> threading.Event:
        event = self.__dict__.get("_cancelled")
        if event is None:
            event = self.__dict__.setdefault("_cancelled", threading.Event())
        return event

    def cancel(self) -> None:
        """Hermes' interrupt hook (called from another thread): ACP ``session/cancel``.

        The prompt then ends with stopReason ``cancelled`` and the process stays in the
        pool. shortcut: a cancel landing between the pre-prompt check and the prompt write
        is ignored by Vibe and that turn runs to the end; close() still bounds it."""
        self._cancel_event().set()
        session = getattr(self, "_persist_inflight", None)
        if session is not None:  # no log here: this thread may not carry the profile's context
            session.cancel()

    def close(self) -> None:
        # Hermes closes the client after a turn or to interrupt one: stop a prompt still in
        # flight (its session is then discarded). Idle pooled sessions are not this client's.
        session = self._persist_inflight
        if session is not None:
            session.close()
        self.is_closed = True

    def list_models(self, *, timeout_seconds: float = 15.0) -> list[str]:
        """Model ids from a throwaway, non-billable ``session/new``."""
        return [m["id"] for m in (_PROFILE.discover_models() or [])]


class VibeProviderProfile(ProviderProfile):
    # Override client construction to select Hermes' stdio ACP transport.
    def create_client(self, **client_kwargs: Any) -> VibeClient:
        return VibeClient(**client_kwargs)

    def setup_status(self) -> dict[str, Any]:
        """Hermes setup probe; never raises (degrades to a detail string)."""
        # Hermes' setup flow runs login_command as an argv list in ITS env,
        # so the profile home + file token store travel inside the argv via
        # env(1); the detail string carries the same thing for manual use.
        login_argv = [
            "env",
            f"VIBE_HOME={_profile_vibe_home()}",
            "VIBE_TOKEN_STORE=file",
            "vibe",
            "--setup",
        ]
        login_manual = f"VIBE_HOME={_profile_vibe_home()} VIBE_TOKEN_STORE=file vibe --setup"
        command: str | None = None
        try:
            command = _resolved_vibe_acp_command(self)
            if command is None:
                return {
                    "available": False,
                    "logged_in": False,
                    "plan": None,
                    "detail": (
                        "vibe-acp was not found on PATH. Install Mistral Vibe, "
                        f"then run: {login_manual}."
                    ),
                    "login_command": login_argv,
                }
            logged_in = _probe_login(command, _allowed_child_env(os.environ), os.getcwd())
        except Exception as exc:  # Hermes expects a dict/None here, not a raise.
            return {
                "available": command is not None,
                "logged_in": False,
                "plan": None,
                "detail": f"Could not verify Vibe sign-in ({type(exc).__name__}). Run: {login_manual}.",
                "login_command": login_argv,
            }
        return {
            "available": True,
            "logged_in": bool(logged_in),
            # `_auth/status` attests sign-in, not the plan kind: never invent one.
            "plan": None,
            "detail": (
                "vibe-acp found and Vibe sign-in detected for this profile."
                if logged_in
                else f"vibe-acp found but no Vibe sign-in was detected. Run: {login_manual}."
            ),
            "login_command": login_argv,
        }

    def get_usage_cost(self, model: str, usage: Any) -> Any | None:
        """Turns on the Vibe subscription are included; Vibe's own list price goes in the notes.

        With pay-as-you-go enabled (only if allowed) a turn may be charged: then Vibe's price is the
        estimate. None (Hermes' own lookup) for usage this plugin did not produce."""
        raw = getattr(usage, "raw_usage", None)
        if not isinstance(raw, dict) or "vibe_cost_usd" not in raw:
            return None
        try:
            from agent.usage_pricing import CostResult
        except Exception:
            return None
        price = raw.get("vibe_cost_usd")
        priced = isinstance(price, (int, float)) and not isinstance(price, bool)
        price = Decimal(str(price)) if priced else None
        notes = () if price is None else (f"Vibe list price {price} USD",)
        if raw.get("vibe_payg") == "enabled":
            return CostResult(amount_usd=price, status="estimated" if price is not None else "unknown",
                              source="provider_cost_api" if price is not None else "none",
                              label=f"~${price}" if price is not None else "n/a", notes=notes)
        return CostResult(amount_usd=Decimal(0), status="included", source="none", label="included",
                          notes=notes)

    def get_model_context_length(self, model: str) -> int | None:
        """The window Vibe itself reports for *model*, else Hermes' lookup.

        Hermes asks before the first session of a fresh process is open, so the last window
        seen is kept in <profile>/cache/hmv-context-windows.json (model -> int, nothing else)."""
        model = str(model)
        try:
            live = _vibe_core_module("session_pool").context_window(model)
        except Exception:
            live = None
        path = _hermes_home() / "cache" / "hmv-context-windows.json"
        try:
            known = json.loads(path.read_text(encoding="utf-8"))
            known = known if isinstance(known, dict) else {}
        except (OSError, ValueError):
            known = {}
        if live is None:
            saved = known.get(model)
            return saved if isinstance(saved, int) and not isinstance(saved, bool) and saved > 0 else None
        if known.get(model) != live:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({**known, model: live}, sort_keys=True), encoding="utf-8")
                tmp.replace(path)
            except OSError:
                pass
        return live

    def discover_models(self) -> list[dict[str, str]] | None:
        """Catalogue from a throwaway `session/new`; None falls back to fallback_models."""
        try:
            command = _resolved_vibe_acp_command(self)
            if command is None:
                return None
            with tempfile.TemporaryDirectory(prefix="hmv-vibe-discover-") as cwd:
                # Discovery needs only the catalogue: no _account/read coupling.
                probe = _probe_session(
                    command, _allowed_child_env(os.environ), cwd, include_account=False
                )
            session = probe.get("session") if isinstance(probe, dict) else None
            options = session.get("configOptions") if isinstance(session, dict) else None
            return models_from_config_options(options) or None
        except Exception:
            return None

    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None) -> Any:
        """Map `_account/read` onto Hermes' usage snapshot; never raises.

        `base_url`/`api_key` are Hermes hook arguments and are deliberately
        unused: the vibe-acp child authenticates from the signed-in Vibe
        profile, and no API key may enter this path. `identity` carries the
        stored account fingerprint when present (never a secret) and `raw`
        stays None (the account body carries a credential preview).
        """
        del base_url, api_key
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow

        provider = str(getattr(self, "name", "") or PROVIDER_NAME)
        try:
            stored_fp = _load_stored_fingerprint(_fingerprint_path())
            stored_unreadable = False
        except Exception:
            stored_fp = None
            stored_unreadable = True
        identity_fp: str | None = None

        def _unavailable(reason: str, plan: str | None) -> Any:
            return AccountUsageSnapshot(
                provider=provider,
                source="vibe_acp_account_read",
                fetched_at=datetime.now(UTC),
                title="Vibe subscription",
                plan=plan,
                windows=(),
                details=(),
                unavailable_reason=reason,
                identity=identity_fp,
                raw=None,
            )

        if stored_unreadable:
            return _unavailable("Vibe account fingerprint unreadable.", None)

        plan_title: str | None = None
        try:
            # A live persistent session's gate read (at most _USAGE_MAX_AGE_S old) answers well
            # inside Hermes' 10 s hook deadline; a cold probe (~8-13 s) may not.
            pooled = _persist_account_snapshot()
            if pooled is not None:
                probe: Any = {"identity": pooled[0], "account": pooled[1]}
            else:
                command = _resolved_vibe_acp_command(self)
                if command is None:
                    raise RuntimeError("vibe-acp not found")
                with tempfile.TemporaryDirectory(prefix="hmv-vibe-usage-") as cwd:
                    # Identity is read in THIS probe session and compared with the
                    # stored binding before any quota is attributed (G2).
                    probe = _probe_session(
                        command, _allowed_child_env(os.environ), cwd, include_identity=True
                    )
            current_fp = _compute_fingerprint(probe.get("identity") if isinstance(probe, dict) else None)
            if stored_fp is not None and current_fp != stored_fp:
                identity_fp = current_fp
                plan = (probe.get("account") or {}).get("plan") if isinstance(probe, dict) else None
                if isinstance(plan, dict) and isinstance(plan.get("title"), str) and plan["title"]:
                    plan_title = plan["title"]
                return _unavailable(
                    "Account changed since the first bind; the turn gate will refuse.", plan_title
                )
            identity_fp = current_fp if current_fp is not None else stored_fp
            account = probe.get("account") if isinstance(probe, dict) else None
            if not isinstance(account, dict):
                raise RuntimeError("_account/read result was not an object")
            plan = account.get("plan")
            if isinstance(plan, dict) and isinstance(plan.get("title"), str) and plan["title"]:
                plan_title = plan["title"]
            budget = account.get("budget")
            if not isinstance(budget, dict):
                return _unavailable("Vibe budget unavailable.", plan_title)
            # Mirror vibe_core.usage: a present budget yields a window even when
            # the percentage is malformed (used_percent stays None).
            usage = budget.get("usagePercentage")
            used_percent: float | None = None
            if not isinstance(usage, bool) and isinstance(usage, (int, float)):
                try:
                    parsed_usage = float(usage)
                except OverflowError:
                    parsed_usage = None
                if parsed_usage is not None and math.isfinite(parsed_usage):
                    used_percent = parsed_usage
        except Exception as exc:
            return _unavailable(f"Vibe account usage unavailable ({type(exc).__name__}).", plan_title)
        return AccountUsageSnapshot(
            provider=provider,
            source="vibe_acp_account_read",
            fetched_at=datetime.now(UTC),
            title="Vibe subscription",
            plan=plan_title,
            windows=(
                AccountUsageWindow(
                    label="Vibe subscription",
                    used_percent=used_percent,
                    reset_at=_parse_reset_at(budget.get("resetAt")),
                    detail=None,
                    scope="account",
                ),
            ),
            details=(),
            unavailable_reason=None,
            identity=identity_fp,
            raw=None,
        )


_PROFILE = VibeProviderProfile(
        name=PROVIDER_NAME,
        display_name="Mistral Vibe ACP",
        auth_type="external_process",
        process_command="vibe-acp",
        process_command_env_vars=("HMV_VIBE_ACP",),
        base_url="acp://mistral-vibe",
        supports_model_listing=False,
        fallback_models=("deepseek-v4-1-flash-1017",),
)
register_provider(_PROFILE)

_persist_prewarm_at_load()
