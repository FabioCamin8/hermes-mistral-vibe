import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from vibe_core.runtime import bytecode_cache_dir, kill_group, scrub_env, spawn

ROOT = Path(__file__).resolve().parents[1]


def test_scrub_env_allowlist_and_child_keys(tmp_path):
    base = {
        "PATH": "/usr/bin",
        "HOME": "/tmp/home",
        "LANG": "C.UTF-8",
        "MISTRAL_API_KEY": "must-not-pass",
        "OPENAI_API_KEY": "must-not-pass",
        "UNRELATED_SETTING": "must-not-pass",
    }
    env = scrub_env(base, vibe_home="/tmp/vibe", extra={"GIT_PYTHON_GIT_EXECUTABLE": "/usr/bin/git"})
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/tmp/home",
        "LANG": "C.UTF-8",
        "VIBE_HOME": "/tmp/vibe",
        "VIBE_ENABLE_TELEMETRY": "false",
        "GIT_PYTHON_GIT_EXECUTABLE": "/usr/bin/git",
    }

    script = tmp_path / "echo_env.py"
    script.write_text("import json, os; print(json.dumps(sorted(os.environ)))", encoding="utf-8")
    proc = spawn([sys.executable, str(script)], env=env, cwd=str(tmp_path))
    output, _ = proc.communicate(timeout=3)
    child_keys = json.loads(output)
    assert "MISTRAL_API_KEY" not in child_keys
    assert "OPENAI_API_KEY" not in child_keys
    assert "GIT_PYTHON_GIT_EXECUTABLE" in child_keys


@pytest.mark.parametrize("key", ["MISTRAL_API_KEY", "OPENAI_API_KEY", "vendor_api_key"])
def test_scrub_env_rejects_api_key_in_extra(key):
    with pytest.raises(ValueError):
        scrub_env({}, vibe_home=None, extra={key: "dummy"})


@pytest.mark.parametrize(
    "key",
    [
        # Not *_API_KEY, so only the closed extra allowlist can refuse them.
        "MISTRAL_TOKEN",
        "TASK_SETTING",
        "VIBE_HOME",
        "VIBE_ENABLE_TELEMETRY",
        "path",
    ],
)
def test_scrub_env_rejects_extra_outside_allowlist(key):
    with pytest.raises(ValueError, match="not in allowlist"):
        scrub_env({}, vibe_home=None, extra={key: "dummy"})


def test_scrub_env_allows_git_executable_and_allowlisted_names_in_extra():
    """The one legitimate `extra` caller today, plus `_ALLOWED_ENV` overrides."""
    env = scrub_env(
        {"PATH": "/usr/bin"},
        vibe_home=None,
        extra={"GIT_PYTHON_GIT_EXECUTABLE": "/usr/bin/git", "PATH": "/custom/bin"},
    )
    assert env["GIT_PYTHON_GIT_EXECUTABLE"] == "/usr/bin/git"
    assert env["PATH"] == "/custom/bin"


def test_spawn_resolves_a_bare_binary_name_to_an_absolute_path(tmp_path):
    proc = spawn(["python3", "-c", "pass"], env={"PATH": os.environ["PATH"]}, cwd=str(tmp_path))
    assert proc.wait(timeout=10) == 0
    assert proc.args[0] == os.path.abspath(shutil.which("python3"))
    assert Path(proc.args[0]).is_absolute()


def test_spawn_missing_bare_binary_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError, match="not found in PATH"):
        spawn(
            ["hmv-no-such-binary-xyz"],
            env={"PATH": "/usr/bin:/bin"},
            cwd=str(tmp_path),
        )


def test_spawn_empty_argv_raises(tmp_path):
    with pytest.raises(ValueError, match="argv"):
        spawn([], env={"PATH": "/usr/bin"}, cwd=str(tmp_path))


@pytest.mark.parametrize(
    "variable",
    [
        # Vibe/Mistral credential names, including the ones that are not *_API_KEY
        "MISTRAL_API_KEY",
        "MISTRAL_VIBE_API_KEY",
        "VIBE_API_KEY",
        "MISTRAL_TOKEN",
        "MISTRAL_ORGANIZATION_ID",
        "VIBE_TOKEN",
        # traffic redirection and third-party credentials
        "MISTRAL_BASE_URL",
        "MISTRAL_API_BASE",
        "OPENAI_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "HERMES_API_TOKEN",
    ],
)
def test_scrub_env_drops_every_credential_name(variable):
    """The allowlist, not a deny-list: only `_ALLOWED_ENV` names survive."""
    env = scrub_env({variable: "must-not-pass", "PATH": "/usr/bin"}, vibe_home=None)
    assert variable not in env
    assert env == {"PATH": "/usr/bin", "VIBE_ENABLE_TELEMETRY": "false"}


def test_kill_group_refuses_a_child_that_shares_our_process_group():
    """The CRITICAL guard: never `killpg` the group we are ourselves in.

    `review §11` puts "Hermes killed by watchdog killpg on inherited group" at
    CRITICAL. The guard has to survive `python -O`, so it must raise rather than
    assert, and it must not signal anything.
    """
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert os.getpgid(child.pid) == os.getpgrp()
        with pytest.raises(RuntimeError):
            kill_group(child, grace=0.1)
        os.kill(os.getpid(), 0)  # this test's own group is untouched
        assert child.poll() is None
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=5)


def test_kill_group_is_a_no_op_for_an_already_reaped_child():
    proc = spawn([sys.executable, "-c", "pass"], env={"PATH": "/usr/bin"}, cwd="/tmp")
    proc.wait(timeout=10)
    kill_group(proc)  # must not raise, must not wait for the grace period
    assert proc.poll() is not None


def test_kill_group_stops_a_child_and_its_descendants():
    proc = spawn(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time;"
            " subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
            " time.sleep(60)",
        ],
        env={"PATH": "/usr/bin"},
        cwd="/tmp",
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:  # pragma: no cover - the child starts at once
            break
        else:
            time.sleep(0.05)
            break
    kill_group(proc)
    assert proc.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, 0)


def test_spawn_child_is_stopped_when_the_parent_exits_without_closing(tmp_path):
    """`atexit` teardown: a driver that returns early must not orphan `vibe-acp`."""
    script = tmp_path / "leaky_driver.py"
    script.write_text(
        "import sys\n"
        "sys.path.insert(0, sys.argv[1] + '/hermes_plugin/mistral_vibe_min')\n"
        "from vibe_core.runtime import spawn\n"
        "proc = spawn([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "             env={'PATH': '/usr/bin'}, cwd=sys.argv[1])\n"
        "print(proc.pid, flush=True)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    finished = subprocess.run(
        [sys.executable, str(script), str(ROOT)],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    child_pid = int(finished.stdout.strip())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"child {child_pid} outlived the driver that spawned it")


def test_kill_group_still_reaches_grandchildren_after_leader_death(tmp_path):
    """Leader exits first: the isolated group must still be signalable."""
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, sys, time\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "open(sys.argv[1], 'w').write(str(pid))\n"
    )
    proc = spawn(
        [sys.executable, "-c", script, str(pid_file)],
        env={"PATH": os.environ.get("PATH", "/usr/bin")},
        cwd=str(tmp_path),
    )
    proc.wait(timeout=10)  # leader dead, grandchild remains in its group
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    os.kill(grandchild_pid, 0)  # alive before teardown
    kill_group(proc, grace=2.0)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"grandchild {grandchild_pid} survived kill_group after leader death")


def test_spawn_resolves_bare_name_against_child_cwd_for_relative_path(tmp_path):
    """A relative PATH entry resolves against the child's cwd, not the parent's."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "ran.txt"
    exe = bindir / "hmv-test-exe"
    exe.write_text(f"#!/bin/sh\nprintf ran > {marker}\n", encoding="utf-8")
    exe.chmod(0o755)
    proc = spawn(["hmv-test-exe"], env={"PATH": "bin"}, cwd=str(tmp_path))
    proc.wait(timeout=10)
    assert marker.read_text(encoding="utf-8") == "ran"


def test_bytecode_cache_dir_is_private_and_overridable(tmp_path):
    default = bytecode_cache_dir({"HOME": str(tmp_path)})
    assert default == str(tmp_path / ".cache" / "hermes-mistral-vibe" / "pycache")
    assert os.stat(default).st_mode & 0o077 == 0
    assert bytecode_cache_dir({"XDG_CACHE_HOME": str(tmp_path / "xdg")}) == str(
        tmp_path / "xdg" / "hermes-mistral-vibe" / "pycache"
    )
    custom = tmp_path / "pyc"
    assert bytecode_cache_dir({"HMV_PYCACHE_DIR": str(custom), "HOME": "/nonexistent"}) == str(custom)
    custom.chmod(0o777)  # writable by others: their bytecode would run as us
    assert bytecode_cache_dir({"HMV_PYCACHE_DIR": str(custom)}) is None
    assert bytecode_cache_dir({}) is None
    env = scrub_env({}, vibe_home=None, extra={"PYTHONPYCACHEPREFIX": default})
    assert env["PYTHONPYCACHEPREFIX"] == default


def test_transport_passes_the_bytecode_cache_to_vibe_acp(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "vibe_core.client", raising=False)  # other tests stub it
    from vibe_core.client import AcpTransport

    monkeypatch.setenv("HMV_PYCACHE_DIR", str(tmp_path / "cache"))
    transport = AcpTransport(["vibe-acp"], vibe_home=tmp_path / "vibe", cwd=tmp_path)
    assert transport.client.env["PYTHONPYCACHEPREFIX"] == str(tmp_path / "cache")
