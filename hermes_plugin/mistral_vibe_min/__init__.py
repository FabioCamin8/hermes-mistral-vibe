"""Minimal Hermes model provider for stock Mistral Vibe ACP."""

from __future__ import annotations

import atexit
import hashlib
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
from pathlib import Path
from typing import Any

from agent import acp_client as _acp
from agent.acp_client import ACPClient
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
_SUPPORTED_AGENT_VERSIONS = {"3.2.1"}
_VERSION_RE = re.compile(r"(?<![0-9.])\d+\.\d+\.\d+(?![0-9A-Za-z.\-+])")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{16}")

# Total budget for one probe (initialize + reads + close). Cold vibe-acp
# initialize measured ~9 s on the Hermes LXC (2026-12-09), so 8 s was too
# small. Note Hermes bounds the /usage plugin hook at 10 s regardless
# (agent/account_usage.py PLUGIN_USAGE_HOOK_DEADLINE_S): fetch_account_usage
# can still fail open on cold/slow hosts, while setup/discover are unbounded.
_PROBE_TIMEOUT_S = 30.0
# Honest probe identity; mirror of vibe_core.CLIENT_INFO.
_PROBE_CLIENT_INFO = {"name": "hermes-mistral-vibe", "version": "0.2.0"}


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

    An absolute `HMV_VIBE_HOME` overrides. Precedence: the SERVED profile's
    `.env` first, then the process env, then `<hermes profile home>/vibe-home`.
    The file must come first: a gateway launched under profile A carries A's
    variables in its process env, and a turn routed to profile B must never
    inherit A's home (the CLI also sanitizes its environ -- measured on a test host).
    Never ambient `~/.vibe` unless an override points there.
    """
    home = _hermes_home()
    override = ""
    try:
        env_file = home / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped.startswith("HMV_VIBE_HOME"):
                    continue
                key, sep, value = stripped.partition("=")
                if sep and key.strip() == "HMV_VIBE_HOME":
                    value = value.strip()
                    if value[:1] in ("'", '"') and len(value) >= 2 and value[-1] == value[0]:
                        value = value[1:-1]
                    else:
                        value = value.split(" #", 1)[0].strip()
                    override = value
                    break
    except OSError:
        pass
    if not override:
        override = os.environ.get("HMV_VIBE_HOME", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_absolute():
            return candidate
    return home / "vibe-home"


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


def _save_fingerprint(path: Path, fingerprint: str) -> None:
    """First-bind only, published atomically via temp+link (mirror of core).

    Readers see the complete binding or none; a different existing binding
    is never replaced.
    """
    if not isinstance(fingerprint, str) or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError("invalid fingerprint")
    if path.is_symlink():
        raise ValueError("fingerprint path is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(fingerprint + "\n")
        try:
            os.link(tmp, path)
        except FileExistsError:
            # Same binding already published? Tighten mode and finish.
            existing_fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(existing_fd, encoding="utf-8") as handle:
                existing = handle.read().strip()
            if existing != fingerprint:
                raise ValueError("fingerprint already bound to another account") from None
            tighten_fd = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fchmod(tighten_fd, 0o600)
            finally:
                os.close(tighten_fd)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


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
    return env


def _check_agent_version(result: Any) -> None:
    """Refuse an initialize result outside the pinned version window."""
    version = None
    if isinstance(result, dict):
        info = result.get("agentInfo")
        version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str) or version not in _SUPPORTED_AGENT_VERSIONS:
        supported = ", ".join(sorted(_SUPPORTED_AGENT_VERSIONS))
        raise RuntimeError(f"unsupported ACP agent version (supported: {supported})")


def _assert_supported_agent_version(command: str, env: Mapping[str, str], cwd: str | None) -> None:
    """Verify `command --version` is in the pinned window before spawning a turn."""
    try:
        completed = subprocess.run(
            [command, "--version"],
            cwd=cwd or ".",
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=10,
            start_new_session=True,
            check=False,
        )
    except Exception as exc:
        raise RuntimeError("could not verify the vibe-acp version") from exc
    if completed.returncode != 0:
        raise RuntimeError("vibe-acp --version failed")
    # Exact token match only: "3.2.1rc1" is not the pinned release.
    tokens = _VERSION_RE.findall(f"{completed.stdout or ''}\n{completed.stderr or ''}")
    if not any(token in _SUPPORTED_AGENT_VERSIONS for token in tokens):
        supported = ", ".join(sorted(_SUPPORTED_AGENT_VERSIONS))
        raise RuntimeError(f"unsupported vibe-acp version (supported: {supported})")


def _evaluate_gate(
    identity: Any, account: Any, stored_fingerprint: str | None = None
) -> tuple[bool, str, str | None, float | None]:
    """Mirror of `vibe_core.gate.evaluate` / `tests/fixtures/gate.md` (G1-G11 + G2).

    G12 (cache) is unnecessary here (reads are always fresh); G13 concurrency
    is enforced by the client around the prompt. Returns
    (allow, reason, fingerprint, usage_percentage).
    """
    if not isinstance(identity, dict):
        return False, "identity_missing", None, None
    user_id = identity.get("id")
    if not isinstance(user_id, str) or not user_id:
        return False, "identity_missing", None, None

    fingerprint = _compute_fingerprint(identity)
    if fingerprint is None or (stored_fingerprint is not None and fingerprint != stored_fingerprint):
        return False, "account_changed", fingerprint, None

    if not isinstance(account, dict):
        return False, "account_unavailable", fingerprint, None
    status = account.get("status")
    if status != "ready":
        reason = f"account_{status}" if isinstance(status, str) and status else "account_unavailable"
        return False, reason, fingerprint, None

    plan = account.get("plan")
    kind = plan.get("kind") if isinstance(plan, dict) else None
    if kind != "chat":
        reason = f"plan_{kind}" if isinstance(kind, str) and kind else "plan_unknown"
        return False, reason, fingerprint, None
    if not isinstance(plan.get("title"), str) or plan["title"] == "Team":
        return False, "team_unsupported", fingerprint, None

    api_key = account.get("apiKey")
    if api_key is not None:
        scope = api_key.get("scope") if isinstance(api_key, dict) else None
        if scope != "vibe":
            reason = f"key_scope_{scope}" if isinstance(scope, str) and scope else "key_scope_unknown"
            return False, reason, fingerprint, None

    budget = account.get("budget")
    if not isinstance(budget, dict):
        return False, "budget_unreadable", fingerprint, None
    usage = budget.get("usagePercentage")
    if isinstance(usage, bool) or not isinstance(usage, (int, float)):
        return False, "budget_malformed", fingerprint, None
    try:
        usage_percentage = float(usage)
    except OverflowError:
        return False, "budget_malformed", fingerprint, None
    if not math.isfinite(usage_percentage):
        return False, "budget_malformed", fingerprint, None

    payg_enabled = budget.get("paygEnabled")
    if payg_enabled is True:
        return False, "payg_enabled", fingerprint, usage_percentage
    if payg_enabled is not False:
        return False, "budget_malformed", fingerprint, usage_percentage

    if usage_percentage >= 95:
        return False, "reserve_reached", fingerprint, usage_percentage
    return True, "ok", fingerprint, usage_percentage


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


class VibeACPClient(ACPClient):
    label = "Mistral Vibe"
    default_command = "vibe-acp"
    command_env_vars = ("HMV_VIBE_ACP",)
    marker_base_url = "acp://mistral-vibe"
    placeholder_model = "acp"
    auth_required_hint = "Run: vibe --setup (as this user)."
    # Last account-gate verdict (OWN-5); diagnostics/tests surface.
    last_gate_allow: bool | None = None
    last_gate_reason: str = "not_evaluated"
    last_gate_payg_state: str = "n/a"
    # G13: concurrent turns across all client instances in this process.
    _in_flight_lock = threading.Lock()
    _in_flight = 0

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        """Hermes' release path must kill the child's OWN group (OWN-3):
        terminating only the leader PID can leave grandchildren running."""
        _stop_owned_group(proc)

    def _acquire_turn_slot(self, usage_percentage: float | None) -> None:
        # G13 deviation (declared): tests/fixtures/gate.md G13 waits up to a timeout;
        # here the slot refuse is immediate (Hermes bounds the completion
        # itself). The counter is process-wide, hence conservative across
        # independent accounts served by one Hermes process.
        limit = 1 if (usage_percentage is not None and usage_percentage >= 80) else 2
        with self._in_flight_lock:
            if type(self)._in_flight >= limit:
                raise RuntimeError(f"{self.label} account gate refused (busy); the turn was not started.")
            type(self)._in_flight += 1

    def _release_turn_slot(self) -> None:
        with self._in_flight_lock:
            type(self)._in_flight = max(0, type(self)._in_flight - 1)

    def _run_prompt_via_turnclient(
        self, turn_client_cls: Any, prompt_text: str, requested_model: str, timeout_seconds: float
    ) -> tuple[str, str]:
        """Shipped turn path: vibe_core TurnClient + bridge_server subprocess.

        The bridge backend runs in a subprocess under the Hermes interpreter
        with HERMES_HOME=<profile> and PYTHONPATH=<hermes-agent root>, so
        `bridge_server.make_hermes_backend` can import Hermes' real tools.
        Persona text itself reaches the model through the prompt Hermes
        already rendered; the generated agent profile contributes the
        bridge-only rules and disabled builtins.
        """
        plugin_dir = Path(__file__).resolve().parent
        try:
            hermes_root = str(Path(sys.executable).resolve().parents[2])
        except Exception:
            hermes_root = ""
        bridge_entry = {
            "name": "hmv_bridge",
            "command": sys.executable,
            "args": [str(plugin_dir / "bridge_server.py")],
            "env": [
                {"name": "PATH", "value": os.environ.get("PATH", "")},
                {"name": "HERMES_HOME", "value": str(_hermes_home())},
                {"name": "PYTHONPATH", "value": hermes_root},
            ],
        }
        client = turn_client_cls(
            vibe_home=_profile_vibe_home(),
            model=requested_model,
            thinking="low",
            agent="hermes",
            persona="",
            bridge_server=bridge_entry,
            timeout=float(timeout_seconds),
            allow_billable=True,
        )
        result = client.run_turn(prompt_text)
        self.last_gate_allow = bool(getattr(result, "gate_allow", False))
        self.last_gate_reason = str(getattr(result, "gate_reason", "ok"))
        self.last_gate_payg_state = str(getattr(result, "gate_payg_state", "n/a"))
        return (getattr(result, "text", "") or "", "")

    def _build_child_env(self) -> dict[str, str]:
        """Child env from Hermes' parent env, closed allowlist (OWN-2).

        Mirrors `vibe_core.runtime.scrub_env` (manual sync, see
        `_allowed_child_env`): an explicit credential-named variable in the
        environment overrides the signed-in Vibe credential and moves the
        turn onto the API allowance (REVIEW §11, HIGH), and a config can
        declare *any* env name to read a key from -- only a closed
        allowlist is immune to both.
        """
        # Resolve the profile home ONCE per client: spawn env and the
        # fingerprint binding must refer to the same home for this turn
        # even if the profile .env changes mid-turn.
        resolved_home = getattr(self, "_resolved_vibe_home", None)
        if resolved_home is None:
            resolved_home = _profile_vibe_home()
            self._resolved_vibe_home = resolved_home  # type: ignore[attr-defined]
        return _allowed_child_env(_acp._build_subprocess_env(), vibe_home=resolved_home)

    # Override spawn because ACPClient has no per-instance child-environment hook.
    def _spawn(self) -> subprocess.Popen[str]:
        if _acp._acp_supported(self._acp_command, self._acp_args) is False:
            preview = " ".join(self._acp_args[:3]) if self._acp_args else "(none)"
            raise RuntimeError(
                f"ACP transport not supported by '{self._acp_command}': `{preview}` is rejected "
                "as an unknown option. " + self.unsupported_transport_hint
            )
        # Pinned version window (OWN-17): Hermes' _session discards the
        # initialize result, so verify the binary version before spawning.
        _assert_supported_agent_version(self._acp_command, self._build_child_env(), self._acp_cwd)
        try:
            from hermes_cli._subprocess_compat import windows_hide_flags

            proc = subprocess.Popen(
                [self._acp_command] + self._acp_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self._acp_cwd,
                env=self._build_child_env(),
                creationflags=windows_hide_flags(),
                # Own process group (REVIEW §11, CRITICAL): nothing we or Hermes
                # do to this child's group can reach Hermes' own group.
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Could not start {self.label} command '{self._acp_command}'. {self._missing_command_hint()}"
            ) from exc
        if proc.stdin is None or proc.stdout is None:
            proc.kill()
            raise RuntimeError(f"{self.label} process did not expose stdin/stdout pipes.")
        with self._active_process_lock:
            self._active_processes.add(proc)
            self.is_closed = False
        _OWNED.add(proc)
        return proc

    # Override prompt handling so every inference requires an echoed explicit model selection.
    def _run_prompt(
        self, prompt_text: str, *, timeout_seconds: float, model: str | None = None
    ) -> tuple[str, str]:
        requested_model = str(model or "").strip()
        if not requested_model or requested_model == self.placeholder_model:
            raise RuntimeError(f"{self.label} requires an explicit model.")

        # Preferred shipped path (M3): the vibe_core TurnClient owns the
        # whole turn lifecycle (generated profile, gate, echoes, bridge
        # permission policy). When vibe_core is not importable in the
        # Hermes process (plugin copied alone without the package), fall
        # back to the Hermes ACPClient session path below.
        try:
            from vibe_core.client import TurnClient as _TurnClient
        except Exception:
            _TurnClient = None  # type: ignore[assignment]
        if _TurnClient is not None:
            return self._run_prompt_via_turnclient(
                _TurnClient, prompt_text, requested_model, timeout_seconds
            )

        with self._session(timeout_seconds) as (session, request):
            # Account gate before anything else in the session (OWN-5):
            # fail closed on any read failure; never reach session/prompt
            # on a refusal. `_evaluate_gate` mirrors vibe_core.gate /
            # tests/fixtures/gate.md including G2 (persisted fingerprint, first bind wins).
            gate_session_id = session.get("sessionId") if isinstance(session, dict) else None
            gate_identity: Any = None
            gate_account: Any = None
            gate_usage: float | None = None
            try:
                if not isinstance(gate_session_id, str) or not gate_session_id:
                    raise RuntimeError("session has no sessionId")
                stored_fingerprint = _load_stored_fingerprint(
                    _fingerprint_path(getattr(self, "_resolved_vibe_home", None))
                )
                gate_identity = request("_identity/read", {"sessionId": gate_session_id})
                gate_account = request("_account/read", {"sessionId": gate_session_id})
                gate_allow, gate_reason, gate_fingerprint, gate_usage = _evaluate_gate(
                    gate_identity, gate_account, stored_fingerprint
                )
            except ValueError:
                gate_allow, gate_reason, gate_fingerprint = False, "account_changed", None
            except Exception:
                gate_allow, gate_reason, gate_fingerprint = False, "account_unavailable", None
            gate_budget = gate_account.get("budget") if isinstance(gate_account, dict) else None
            gate_payg = gate_budget.get("paygEnabled") if isinstance(gate_budget, dict) else None
            self.last_gate_allow = gate_allow
            self.last_gate_reason = gate_reason
            self.last_gate_payg_state = (
                "unverified"
                if gate_allow and gate_payg is False
                else "enabled"
                if gate_payg is True
                else "n/a"
            )
            if not gate_allow:
                raise RuntimeError(
                    f"{self.label} account gate refused ({gate_reason}); the turn was not started."
                )
            if stored_fingerprint is None and gate_fingerprint is not None:
                try:
                    _save_fingerprint(
                        _fingerprint_path(getattr(self, "_resolved_vibe_home", None)),
                        gate_fingerprint,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"{self.label} account gate refused (fingerprint_unwritable); "
                        "the turn was not started."
                    ) from exc
            self._acquire_turn_slot(gate_usage)
            try:
                return self._prompt_after_gate(session, request, requested_model, prompt_text)
            finally:
                self._release_turn_slot()

    def _prompt_after_gate(
        self, session: dict[str, Any], request: Any, requested_model: str, prompt_text: str
    ) -> tuple[str, str]:
        selection = _acp._model_selection_request(
            session,
            requested_model,
            placeholder=self.placeholder_model,
            disabled=self.model_entry_disabled,
        )
        if selection is None or selection[0] != "session/set_config_option":
            raise RuntimeError(f"{self.label} could not select model {requested_model!r}.")
        method, params = selection
        result = request(method, params)
        config_id = str(params.get("configId") or "model")
        options = result.get("configOptions") if isinstance(result, dict) else None
        if not isinstance(options, list):
            raise RuntimeError(f"{self.label} did not echo the selected model.")
        echoed_model = next(
            (
                option.get("currentValue")
                for option in options
                if isinstance(option, dict) and option.get("id") == config_id
            ),
            None,
        )
        if echoed_model != requested_model:
            raise RuntimeError(f"{self.label} did not confirm requested model {requested_model!r}.")

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        request(
            "session/prompt",
            {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": prompt_text}]},
            text_parts=text_parts,
            reasoning_parts=reasoning_parts,
        )
        return "".join(text_parts), "".join(reasoning_parts)


class VibeProviderProfile(ProviderProfile):
    # Override client construction to select Hermes' stdio ACP transport.
    def create_client(self, **client_kwargs: Any) -> VibeACPClient:
        return VibeACPClient(**client_kwargs)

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

        provider = str(getattr(self, "name", "") or "mistral-vibe")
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


register_provider(
    VibeProviderProfile(
        name="mistral-vibe",
        display_name="Mistral Vibe (ACP)",
        auth_type="external_process",
        process_command="vibe-acp",
        process_command_env_vars=("HMV_VIBE_ACP",),
        base_url="acp://mistral-vibe",
        supports_model_listing=False,
        fallback_models=("deepseek-v4-1-flash-1017",),
    )
)
