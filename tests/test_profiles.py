from __future__ import annotations

import json
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from vibe_core.profiles import (
    DISABLED_BUILTIN_TOOLS,
    HOOK_SCRIPT,
    render_agent_toml,
    render_hooks_toml,
    write_profile,
)

MODEL = "deepseek-v4-1-flash-1017"
ALLOWED_PREFIXES = "mcp_hermes."


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def run_hook(tmp_path, payload, *, model=MODEL, prefixes=ALLOWED_PREFIXES):
    """Run HOOK_SCRIPT as a subprocess; payload may be a dict or raw stdin text."""
    script = tmp_path / "hmv_hook.py"
    script.write_text(HOOK_SCRIPT, encoding="utf-8")
    log = tmp_path / "hooks.log"
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    result = subprocess.run(
        [sys.executable, str(script), str(log), model, prefixes],
        input=raw,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, log


def test_render_agent_toml_disables_every_builtin_including_cron():
    parsed = tomllib.loads(render_agent_toml("You are Hermes."))
    # Ground truth is the Phase 0 D3 agent file, not our own constant.
    source_toml = tomllib.loads(
        (Path(__file__).parents[1] / "tests" / "fixtures" / "d3_mcp_agent.toml").read_text(encoding="utf-8")
    )
    base = source_toml["disabled_tools"]
    assert parsed["disabled_tools"] == list(DISABLED_BUILTIN_TOOLS)
    assert parsed["disabled_tools"][: len(base)] == base
    # 3.2.3 harness additions (measured on a lean agent: the bridge keeps working without them).
    assert set(parsed["disabled_tools"][len(base) :]) == {
        "compact_context", "connector_web_search", "create_goal", "get_goal", "open_url",
        "sdk_agent", "unified_harness_scratchpad", "update_goal",
    }
    assert "tools.mcp_hmv_bridge.<name>" in parsed["instructions"]
    assert "cron" in parsed["disabled_tools"]
    assert "enabled_tools" not in parsed
    assert "You are Hermes." in parsed["instructions"]
    for tool in ("memory", "todo_list", "skill_view", "skills_list"):
        assert tool in parsed["instructions"]
    assert "no native shell or file tools" in parsed["instructions"]


def test_render_hooks_toml_strict_enforcement_plus_log_only_session_start():
    hooks = tomllib.loads(render_hooks_toml("python3 hook.py log model '*'"))["hooks"]
    by_type = {hook["type"]: hook for hook in hooks}
    assert [hook["name"] for hook in hooks] == [
        "hmv-session-start",
        "hmv-pre-llm",
        "hmv-pre-tool",
        "hmv-post-llm",
    ]
    assert all(hook["name"].startswith("hmv-") for hook in hooks)
    assert len({hook["name"] for hook in hooks}) == len(hooks)
    for event in ("pre_llm", "pre_tool"):
        assert by_type[event]["strict"] is True
    # post_llm is observational only (non-strict): see render_hooks_toml docstring.
    assert "strict" not in by_type["session_start"]
    assert "strict" not in by_type["post_llm"]
    assert all(hook["command"] == "python3 hook.py log model '*'" for hook in hooks)


def test_write_profile_creates_owned_files_private_and_touches_nothing_else(tmp_path):
    home = tmp_path / "vibe-home"
    home.mkdir()
    stranger = home / "keep.txt"
    stranger.write_text("not ours\n", encoding="utf-8")
    command = f"python3 {home}/hooks/hmv_hook.py {home}/hooks.log {MODEL} {ALLOWED_PREFIXES}"

    written = write_profile(home, "Persona text.\n", command, HOOK_SCRIPT)

    assert written == [
        home / "agents" / "hermes.toml",
        home / "prompts" / "hermes.md",
        home / "hooks.toml",
        home / "hooks" / "hmv_hook.py",
    ]
    for directory in (home / "agents", home / "prompts", home / "hooks"):
        assert _mode(directory) == 0o700
    for path in written:
        assert path.is_file()
        assert _mode(path) == 0o600
    assert stranger.read_text(encoding="utf-8") == "not ours\n"
    assert (home / "prompts" / "hermes.md").read_text(encoding="utf-8").endswith("Persona text.\n")
    assert tomllib.loads((home / "agents" / "hermes.toml").read_text(encoding="utf-8"))[
        "disabled_tools"
    ] == list(DISABLED_BUILTIN_TOOLS)
    assert tomllib.loads((home / "hooks.toml").read_text(encoding="utf-8"))["hooks"]
    assert (home / "hooks" / "hmv_hook.py").read_text(encoding="utf-8") == HOOK_SCRIPT


def test_write_profile_overwrites_only_its_own_files(tmp_path):
    home = tmp_path / "vibe-home"
    write_profile(home, "old persona", "old-cmd", HOOK_SCRIPT)
    config = home / "config.toml"
    config.write_text("keep = true\n", encoding="utf-8")

    write_profile(home, "new persona", "new-cmd", HOOK_SCRIPT)

    assert "new persona" in (home / "prompts" / "hermes.md").read_text(encoding="utf-8")
    assert "new-cmd" in (home / "hooks.toml").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "keep = true\n"


def test_hook_pre_llm_right_model_passes_wrong_model_denied(tmp_path):
    payload = {"hook_event_name": "pre_llm", "agent_name": "hermes", "model": MODEL}
    ok, _ = run_hook(tmp_path, payload)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "", "")

    denied, _ = run_hook(tmp_path, {**payload, "model": "some-other-model"})
    assert denied.returncode == 0
    assert denied.stderr == ""
    verdict = json.loads(denied.stdout)
    assert verdict["decision"] == "deny"
    assert "model" in verdict["reason"]


def test_hook_pre_tool_allowed_prefix_passes_shell_denied(tmp_path):
    payload = {
        "hook_event_name": "pre_tool",
        "tool_name": "mcp_hermes.memory",
        "tool_call_id": "call-1",
    }
    ok, _ = run_hook(tmp_path, payload)
    assert (ok.returncode, ok.stdout) == (0, "")

    denied, _ = run_hook(tmp_path, {**payload, "tool_name": "file_system.bash"})
    assert denied.returncode == 0
    assert json.loads(denied.stdout)["decision"] == "deny"

    wildcard, _ = run_hook(tmp_path, payload, prefixes="*")
    assert (wildcard.returncode, wildcard.stdout) == (0, "")


@pytest.mark.parametrize("raw", ["not json at all", "[1, 2, 3]", '{"no_event": true}'])
def test_hook_malformed_payload_fails_closed_without_crashing(tmp_path, raw):
    # Documented fail-mode: never crash; unparsable/unidentifiable payloads deny.
    result, log = run_hook(tmp_path, raw)
    assert result.returncode == 0
    assert result.stderr == ""
    assert json.loads(result.stdout)["decision"] == "deny"
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert entries and entries[-1]["event"] is None


def test_hook_log_contains_only_metadata_never_content(tmp_path):
    payload = {
        "hook_event_name": "post_llm",
        "agent_name": "hermes",
        "model": MODEL,
        "prompt": "SECRET_PROMPT_SENTINEL",
        "response_text": "SECRET_RESPONSE_SENTINEL",
        "tool_calls": [
            {
                "tool_name": "mcp_hermes.memory",
                "tool_call_id": "call-9",
                "tool_input": {"command": "SECRET_TOOL_INPUT_SENTINEL"},
            }
        ],
    }
    result, log = run_hook(tmp_path, payload)
    assert (result.returncode, result.stdout) == (0, "")

    text = log.read_text(encoding="utf-8")
    for sentinel in ("SECRET_PROMPT_SENTINEL", "SECRET_RESPONSE_SENTINEL", "SECRET_TOOL_INPUT_SENTINEL"):
        assert sentinel not in text
    (entry,) = [json.loads(line) for line in text.splitlines()]
    assert set(entry) == {
        "ts_epoch",
        "event",
        "agent_name",
        "model",
        "tool_name",
        "tool_call_id",
        "keys",
    }
    assert isinstance(entry["ts_epoch"], float)
    assert entry["event"] == "post_llm"
    assert entry["agent_name"] == "hermes"
    assert entry["model"] == MODEL
    assert entry["keys"] == sorted(payload)


def test_hook_unknown_event_and_wildcard_without_tool_name_deny(tmp_path):
    unknown, _ = run_hook(tmp_path, {"hook_event_name": "made_up_event"})
    assert json.loads(unknown.stdout)["decision"] == "deny"
    no_tool, _ = run_hook(tmp_path, {"hook_event_name": "pre_tool"}, prefixes="*")
    assert json.loads(no_tool.stdout)["decision"] == "deny"


def test_write_profile_refuses_symlinks_and_foreign_hooks(tmp_path):
    home = tmp_path / "vibe-home"
    home.mkdir()
    outside = tmp_path / "outside.toml"
    outside.write_text("outside = true\n", encoding="utf-8")
    (home / "agents").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        write_profile(home, "persona", "cmd", HOOK_SCRIPT)
    (home / "agents").unlink()

    foreign = home / "hooks.toml"
    foreign.write_text("# someone else's hooks\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not generated"):
        write_profile(home, "persona", "cmd", HOOK_SCRIPT)
    assert foreign.read_text(encoding="utf-8") == "# someone else's hooks\n"

    foreign.unlink()
    link = home / "hooks.toml"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        write_profile(home, "persona", "cmd", HOOK_SCRIPT)
    assert outside.read_text(encoding="utf-8") == "outside = true\n"
