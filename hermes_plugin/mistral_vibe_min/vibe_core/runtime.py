"""Small process helpers for the stock vibe-acp executable."""

from __future__ import annotations

import atexit
import os
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Mapping

_ALLOWED_ENV = {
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
    "FAKE_ACP_PARAMS_LOG",
    "FAKE_ACP_RESPONSES_LOG",
}

# `extra` may only carry names from the same closed allowlist as `base`, plus
# GIT_PYTHON_GIT_EXECUTABLE: the existing callers (acp_driver, d3_run) pre-set it
# to /usr/bin/git because Vibe sets then pops it around its GitPython import.
_ALLOWED_EXTRA_ENV = _ALLOWED_ENV | {"GIT_PYTHON_GIT_EXECUTABLE", "PYTHONPYCACHEPREFIX"}


def bytecode_cache_dir(base: Mapping[str, str] | None = None) -> str | None:
    """A private, writable bytecode cache for the stock ``vibe-acp`` (``PYTHONPYCACHEPREFIX``).

    A root-owned install (``/opt/mistral-vibe``) has no ``__pycache__`` the child may write, so
    every start recompiles Vibe from source (~5 s of a ~10 s ``initialize``). Python keys each
    cached file on its source's mtime and size, so a Vibe upgrade simply misses and refills it.
    ``HMV_PYCACHE_DIR`` overrides the default ``$XDG_CACHE_HOME`` (or ``~/.cache``)
    ``/hermes-mistral-vibe/pycache``. Cached bytecode runs as this user, so the directory must be
    ours and not group/other-writable; otherwise None (no cache, never someone else's bytecode).
    """
    base = os.environ if base is None else base
    raw = (base.get("HMV_PYCACHE_DIR") or "").strip()
    if not raw:
        root = (base.get("XDG_CACHE_HOME") or "").strip()
        if not root:
            home = (base.get("HOME") or "").strip()
            if not home:
                return None
            root = os.path.join(home, ".cache")
        raw = os.path.join(root, "hermes-mistral-vibe", "pycache")
    path = os.path.abspath(os.path.expanduser(raw))
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return None
    return path


def scrub_env(
    base: Mapping[str, str], *, vibe_home: str | None, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Keep the runtime environment small and reject API-key injection.

    `extra` is validated against the same closed allowlist as `base`
    (`_ALLOWED_EXTRA_ENV`); any other name raises `ValueError`. The separate
    `*_API_KEY` refusal is kept as defence in depth on top of the allowlist.
    """
    if extra is not None and any(
        key.upper() == "MISTRAL_API_KEY" or key.upper().endswith("_API_KEY") for key in extra
    ):
        raise ValueError("API-key variables are not allowed in extra")
    if extra:
        rejected = sorted(key for key in extra if key not in _ALLOWED_EXTRA_ENV)
        if rejected:
            raise ValueError(f"extra environment variables not in allowlist: {rejected}")

    env = {key: value for key, value in base.items() if key in _ALLOWED_ENV}
    if vibe_home is not None:
        env["VIBE_HOME"] = vibe_home
    env["VIBE_ENABLE_TELEMETRY"] = "false"
    if extra:
        env.update(extra)
    return env


_LIVE: dict[int, subprocess.Popen[str]] = {}


def _sweep_live_children() -> None:
    """Stop every child this process still tracks when the interpreter exits.

    A driver that raises before its `finally` block, or returns from `main()`
    without closing, would otherwise leave `vibe-acp` and its children running.
    """
    for proc in list(_LIVE.values()):
        try:
            kill_group(proc)
        except Exception:  # never let the sweep fail the exit path
            pass
    _LIVE.clear()


atexit.register(_sweep_live_children)


def spawn(argv: list[str], *, env: dict[str, str], cwd: str) -> subprocess.Popen[str]:
    """Start a line-oriented child in its own process group.

    A bare `argv[0]` (no slash) is resolved through the child env's `PATH`
    via `shutil.which` and passed to `Popen` as an absolute path; a missing
    binary raises `FileNotFoundError` before anything is spawned. An `argv[0]`
    containing a slash is passed through unchanged.
    """
    if not argv:
        raise ValueError("argv must not be empty")
    if "/" not in argv[0]:
        # Resolve against the CHILD's cwd: relative PATH entries (and the
        # empty entry meaning cwd) are relative to the child's working
        # directory in exec semantics, not to the parent's cwd.
        entries = os.get_exec_path(env)
        adjusted = [
            cwd if entry in ("", ".") else entry if os.path.isabs(entry) else os.path.join(cwd, entry)
            for entry in entries
        ]
        resolved = shutil.which(argv[0], path=os.pathsep.join(adjusted))
        if resolved is None:
            raise FileNotFoundError(f"executable not found in PATH: {argv[0]!r}")
        argv = [os.path.abspath(resolved), *argv[1:]]
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    _LIVE[proc.pid] = proc
    return proc


def kill_group(proc: subprocess.Popen[str], grace: float = 2.0) -> None:
    """Stop the child's process group without ever signaling our own group."""
    _LIVE.pop(proc.pid, None)
    if proc.poll() is not None:
        # The leader is gone (or reaped) but grandchildren may remain in its
        # group: start_new_session made pgid == pid at spawn, so the group is
        # still addressable even without a live leader to wait on.
        if proc.pid == os.getpgrp():
            return
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            deadline = time.monotonic() + max(grace, 0.0)
            while time.monotonic() < deadline:
                try:
                    os.killpg(proc.pid, 0)
                except ProcessLookupError:
                    return
                time.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        pgid = None

    if pgid is not None and pgid == os.getpgrp():
        # A `raise`, not an `assert`: `python -O` strips asserts, and the price
        # of getting this wrong is killing the whole harness (REVIEW §11).
        raise RuntimeError("refusing to signal our own process group")
    if pgid == proc.pid:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.monotonic() + max(grace, 0.0)
        while time.monotonic() < deadline:
            proc.poll()
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            time.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))
        else:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    try:
        proc.wait(timeout=max(grace, 0.0))
    except subprocess.TimeoutExpired:
        if pgid != proc.pid:
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
