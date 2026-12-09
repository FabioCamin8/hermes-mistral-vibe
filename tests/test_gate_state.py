from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from vibe_core.gate import (
    AccountGate,
    GateConfig,
    GateRefused,
    identity_fingerprint,
    load_fingerprint,
    save_fingerprint,
)

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "tests" / "drivers" / "acp_driver.py"
SCENARIOS = ROOT / "tests" / "fixtures" / "scenarios"

IDENTITY = {"id": "user-fake-1", "organization": {"id": "org-fake-1"}}
ACCOUNT = {
    "status": "ready",
    "plan": {"kind": "chat", "title": "Individual"},
    "budget": {"usagePercentage": 20.0, "paygEnabled": False},
}


def test_g12_refreshes_only_after_cache_ttl():
    now = [0.0]
    reads = []

    def reader():
        reads.append(now[0])
        return IDENTITY, ACCOUNT

    gate = AccountGate(reader, clock=lambda: now[0])
    assert gate.check().allow
    now[0] = 300.0
    assert gate.check().allow
    assert len(reads) == 1
    now[0] = 300.01
    assert gate.check().allow
    assert len(reads) == 2


def test_turn_refreshes_account_after_completion():
    reads = []

    def reader():
        reads.append(None)
        return IDENTITY, ACCOUNT

    gate = AccountGate(reader)
    with gate.turn():
        assert len(reads) == 1
    assert len(reads) == 2


def test_g12_reader_failure_after_ttl_refuses_stale():
    now = [0.0]
    fail = [False]

    def reader():
        if fail[0]:
            raise OSError("fake read failure")
        return IDENTITY, ACCOUNT

    gate = AccountGate(reader, clock=lambda: now[0])
    assert gate.check().allow
    now[0] = 301.0
    fail[0] = True
    assert gate.check().reason == "stale"


def _hold_turns(gate: AccountGate, count: int) -> tuple[threading.Event, list[threading.Thread]]:
    entered = threading.Barrier(count + 1)
    release = threading.Event()
    errors = []

    def hold():
        try:
            with gate.turn():
                entered.wait(timeout=1)
                release.wait(timeout=2)
        except Exception as exc:  # captured for assertion in the test thread
            errors.append(exc)

    threads = [threading.Thread(target=hold) for _ in range(count)]
    for thread in threads:
        thread.start()
    entered.wait(timeout=1)
    assert not errors
    return release, threads


@pytest.mark.parametrize(("usage", "held"), [(20.0, 2), (80.0, 1)])
def test_g13_waits_then_refuses_busy_at_usage_specific_limit(usage, held):
    account = {**ACCOUNT, "budget": {"usagePercentage": usage, "paygEnabled": False}}
    gate = AccountGate(
        lambda: (IDENTITY, account),
        GateConfig(max_concurrent=2, max_concurrent_high_usage=1, busy_timeout_s=0.02),
    )
    release, threads = _hold_turns(gate, held)
    try:
        with pytest.raises(GateRefused) as refused:
            with gate.turn():
                pytest.fail("over-cap turn acquired a slot")
        assert refused.value.decision.reason == "busy"
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=1)


def test_fingerprint_round_trip(tmp_path):
    path = tmp_path / "fingerprint"
    assert load_fingerprint(path) is None
    save_fingerprint(path, "0123456789abcdef")
    assert load_fingerprint(path) == "0123456789abcdef"
    # First bind wins: re-saving the same fingerprint is idempotent,
    # a different one is refused and never replaces the binding.
    save_fingerprint(path, "0123456789abcdef")
    with pytest.raises(ValueError):
        save_fingerprint(path, "f" * 16)
    assert load_fingerprint(path) == "0123456789abcdef"


def test_save_fingerprint_forces_mode_0600_on_existing_loose_file(tmp_path):
    path = tmp_path / "fingerprint"
    path.write_text("f" * 16 + "\n", encoding="utf-8")
    os.chmod(path, 0o644)
    save_fingerprint(path, "f" * 16)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_fingerprint(path) == "f" * 16


def test_load_fingerprint_refuses_non_owner_only_file(tmp_path):
    path = tmp_path / "fingerprint"
    save_fingerprint(path, "0" * 16)
    os.chmod(path, 0o644)
    with pytest.raises(ValueError):
        load_fingerprint(path)


def test_save_fingerprint_rejects_invalid_fingerprint_without_creating(tmp_path):
    path = tmp_path / "fingerprint"
    with pytest.raises(ValueError):
        save_fingerprint(path, "not-a-fingerprint")
    assert not path.exists()


def test_fingerprint_helpers_refuse_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("0" * 16 + "\n", encoding="utf-8")
    link = tmp_path / "fingerprint"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        save_fingerprint(link, "f" * 16)
    with pytest.raises(ValueError):
        load_fingerprint(link)
    assert target.read_text(encoding="utf-8") == "0" * 16 + "\n"


@pytest.mark.parametrize(
    "content",
    ["", "garbage\n", "0123456789abcdef extra\n", "0123456789ABCDEF\n", "0123 4567\n"],
)
def test_load_fingerprint_rejects_malformed_content(tmp_path, content):
    path = tmp_path / "fingerprint"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_fingerprint(path)


def _run_driver(
    tmp_path: Path,
    scenario: str | Path,
    *args: str,
    billable: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    log_path = tmp_path / "acp-methods.log"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    env["FAKE_ACP_LOG"] = str(log_path)
    env.pop("HMV_OK_BILLABLE", None)
    if billable:
        env["HMV_OK_BILLABLE"] = "yes"
    scenario_path = Path(scenario)
    if not scenario_path.is_absolute():
        scenario_path = SCENARIOS / scenario_path
    command = shlex.join([sys.executable, "-m", "fake_acp", "--scenario", str(scenario_path)])
    result = subprocess.run(
        [
            sys.executable,
            str(DRIVER),
            "--acp-cmd",
            command,
            "--prompt",
            "Reply with hello.",
            "--workdir",
            str(tmp_path),
            *args,
            *(["--billable"] if billable else []),
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return result, log_path


def test_driver_persists_fingerprint_then_refuses_changed_account(tmp_path):
    fingerprint_file = tmp_path / "fingerprint"
    result, _ = _run_driver(tmp_path, "prompt_ok.jsonl", "--fingerprint-file", str(fingerprint_file))

    assert result.returncode == 3, result.stderr
    output = json.loads(result.stdout)
    assert output["gate"]["allow"] is True
    assert output["fingerprint_persistence"] == "enabled"
    assert load_fingerprint(fingerprint_file) == identity_fingerprint(IDENTITY)
    assert stat.S_IMODE(fingerprint_file.stat().st_mode) == 0o600

    result, _ = _run_driver(tmp_path, "prompt_ok.jsonl", "--fingerprint-file", str(fingerprint_file))
    assert result.returncode == 3, result.stderr
    assert json.loads(result.stdout)["gate"]["allow"] is True

    other_scenario = tmp_path / "other_identity.jsonl"
    other_scenario.write_text(
        (SCENARIOS / "prompt_ok.jsonl")
        .read_text(encoding="utf-8")
        .replace("user-fake-1", "user-fake-2")
        .replace("org-fake-1", "org-fake-2"),
        encoding="utf-8",
    )
    result, log_path = _run_driver(
        tmp_path, other_scenario, "--fingerprint-file", str(fingerprint_file)
    )
    assert result.returncode == 7, result.stderr
    assert json.loads(result.stdout)["gate"]["reason"] == "account_changed"
    assert "session/prompt" not in log_path.read_text(encoding="utf-8").splitlines()


def test_driver_without_fingerprint_file_reports_persistence_disabled(tmp_path):
    result, _ = _run_driver(tmp_path, "prompt_ok.jsonl")

    assert result.returncode == 3, result.stderr
    output = json.loads(result.stdout)
    assert output["gate"]["allow"] is True
    assert output["fingerprint_persistence"] == "disabled"


def test_driver_malformed_fingerprint_file_refuses_before_acp(tmp_path):
    fingerprint_file = tmp_path / "fingerprint"
    fingerprint_file.write_text("garbage\n", encoding="utf-8")
    result, log_path = _run_driver(
        tmp_path, "prompt_ok.jsonl", "--fingerprint-file", str(fingerprint_file)
    )

    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout) == {"error": "fingerprint_file_invalid"}
    assert not log_path.exists()


def test_driver_billable_saves_fingerprint_through_gate_turn(tmp_path):
    fingerprint_file = tmp_path / "fingerprint"
    result, _ = _run_driver(
        tmp_path,
        "prompt_ok.jsonl",
        "--fingerprint-file",
        str(fingerprint_file),
        billable=True,
    )

    assert result.returncode == 0, result.stderr
    assert load_fingerprint(fingerprint_file) == identity_fingerprint(IDENTITY)
