"""Pure renderers/writers for the private Vibe profile used by the plugin.

Stdlib only, no hermes/vibe imports: this module only produces text files
(agent profile, hooks config, hook script) inside a caller-chosen VIBE_HOME.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

# Provenance: tests/fixtures/d3_mcp_agent.toml (D3 variant C, stock Vibe 3.2.1) --
# every Vibe builtin disabled there, `cron` added after D3 run c3. Phase 1
# keeps the same full list via `disabled_tools` (not `enabled_tools`, which
# D1 showed still offers the tool to the model).
DISABLED_BUILTIN_TOOLS: tuple[str, ...] = (
    "ask_user_question",
    "bash",
    "cron",
    "edit",
    "grep",
    "read_file",
    "skill",
    "task",
    "todo",
    "web_fetch",
    "web_search",
    "write_file",
    # Added by the 3.2.3 harness. `run_typescript` and `search_tool_functions` are not listed:
    # they carry the MCP bridge in 3.2.3 and disabling them has no effect (measured).
    "compact_context",
    "connector_web_search",
    "create_goal",
    "get_goal",
    "open_url",
    "sdk_agent",
    "unified_harness_scratchpad",
    "update_goal",
)

# Hermes tools exposed to the model only through the MCP bridge (by design).
# Names are Hermes' real tool names (memory_tool.py / todo_tool.py / skills_tool.py).
BRIDGE_TOOL_NAMES: tuple[str, ...] = ("memory", "todo_list", "skill_view", "skills_list")

_BRIDGE_RULES = (
    "Tools rule: you MUST call the Hermes bridge MCP tools "
    f"({', '.join(BRIDGE_TOOL_NAMES)}) directly whenever the user asks you to "
    "remember, forget, update a note, or change a task -- one call per change, "
    "and only confirm completion from the tool result. Never merely say that "
    "something was saved, removed, or completed without calling the tool. "
    "You have no native shell or file tools and must not claim to use any; "
    "when no bridge tool is needed, answer normally. "
    "The bridge tools are already loaded (in run_typescript as tools.mcp_hmv_bridge.<name>): "
    "call them directly and do not search for them."
)

# Standalone hook script (stdlib only, run by Vibe as a shell command).
# argv: [1]=log path, [2]=expected model, [3]=allowed tool prefixes (csv, "*" = any).
# Fail-mode (documented decision): never crash. Any payload that cannot be parsed
# or validated (non-JSON, non-object, missing hook_event_name, wrong model,
# missing/non-string tool_name, hook misconfigured) fails closed with a deny JSON
# on stdout and exit 0 -- strict hooks would block on a crash anyway, so a deny
# is the same outcome without a traceback. Well-formed post_llm/session_start
# payloads are log-only and pass. The log line contains only scalar metadata
# (ts_epoch, event, names/ids, sorted payload keys), never prompt/response/tool
# contents; logging is best-effort and never changes the decision.
HOOK_SCRIPT = '''"""HMV Vibe hook: log metadata only; deny model mismatch / disallowed tools."""
import json
import os
import sys
import time


def _deny(reason):
    print(json.dumps({"decision": "deny", "reason": reason}, separators=(",", ":")))
    return 0


def _str_or_none(value):
    return value if isinstance(value, str) else None


def _log(log_path, payload):
    entry = {
        "ts_epoch": time.time(),
        "event": _str_or_none(payload.get("hook_event_name")),
        "agent_name": _str_or_none(payload.get("agent_name")),
        "model": _str_or_none(payload.get("model")),
        "tool_name": _str_or_none(payload.get("tool_name")),
        "tool_call_id": _str_or_none(payload.get("tool_call_id")),
        "keys": sorted(payload),
    }
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, separators=(",", ":")) + "\\n")


def main():
    if len(sys.argv) < 4:
        return _deny("hmv hook misconfigured: missing argv")
    log_path, expected_model = sys.argv[1], sys.argv[2]
    prefixes = [p.strip() for p in sys.argv[3].split(",") if p.strip()]
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        try:
            _log(log_path, {})
        except Exception:
            pass
        return _deny("malformed hook payload")
    try:
        _log(log_path, payload)
    except Exception:
        pass
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or not event:
        return _deny("malformed hook payload: missing hook_event_name")
    known = {"session_start", "session_end", "pre_agent", "pre_llm", "post_llm",
             "post_agent", "pre_tool", "post_tool", "notification"}
    if event not in known:
        return _deny("unknown hook event")
    if event in ("post_llm", "post_agent", "post_tool", "session_start", "session_end", "notification"):
        # Observational only: never emit a deny here. On post_llm an explicit
        # deny means "discard and retry" in Vibe, and strict failures reject
        # the response -- either would turn logging into a retry loop.
        return 0
    if event == "pre_llm":
        if not expected_model or payload.get("model") != expected_model:
            return _deny("pre_llm model mismatch")
    elif event == "pre_tool":
        tool_name = payload.get("tool_name")
        allowed = isinstance(tool_name, str) and (
            "*" in prefixes or any(tool_name.startswith(prefix) for prefix in prefixes)
        )
        if not allowed:
            return _deny("pre_tool tool not allowed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        try:
            _deny("hmv hook internal error")
        except Exception:
            pass
        raise SystemExit(0)
'''


def _toml_string(value: str) -> str:
    # JSON string escaping is valid TOML basic-string escaping for our inputs.
    return json.dumps(value, ensure_ascii=False)


def render_agent_toml(persona: str) -> str:
    """Agent profile: persona + bridge-only rules, every Vibe builtin disabled."""
    instructions = persona.strip()
    instructions = f"{instructions}\n\n{_BRIDGE_RULES}" if instructions else _BRIDGE_RULES
    disabled = ", ".join(json.dumps(name) for name in DISABLED_BUILTIN_TOOLS)
    return (
        "# Generated by hermes-mistral-vibe (vibe_core.profiles); owned file, do not edit.\n"
        f"instructions = {_toml_string(instructions)}\n"
        f"disabled_tools = [{disabled}]\n"
    )


def render_hooks_toml(hook_command: str) -> str:
    """Hooks config: strict enforcement on pre_llm/pre_tool, observational elsewhere.

    `post_llm` stays non-strict and log-only: a strict failure there rejects
    the response outright, while an explicit deny asks Vibe for a retry --
    neither is wanted until a post_llm policy exists (M0 measured its payload
    was needed for observation, and pre_tool carries the reliable tool name).
    """
    blocks: list[str] = []
    header = "# Generated by hermes-mistral-vibe (vibe_core.profiles); owned file, do not edit.\n"
    for event in ("session_start", "pre_llm", "pre_tool", "post_llm"):
        lines = [
            "[[hooks]]",
            f"name = {_toml_string('hmv-' + event.replace('_', '-'))}",
            f'type = "{event}"',
        ]
        if event in ("pre_llm", "pre_tool"):
            lines.append("strict = true")
        lines.append(f"command = {_toml_string(hook_command)}")
        blocks.append("\n".join(lines))
    return header + "\n\n".join(blocks) + "\n"


def _write_private(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to follow symlinked profile file: {path}")
    if not content.endswith("\n"):
        content += "\n"
    # Atomic publish: write a private temp in the same directory, then rename.
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlinked profile directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing symlinked profile directory: {path}")
    path.chmod(0o700)


def _assert_owned(path: Path, marker: str) -> None:
    """Refuse to replace a generated-profile file that is not ours (marker check)."""
    if path.is_symlink():
        raise ValueError(f"refusing symlinked profile file: {path}")
    if not path.exists():
        return
    head = path.read_text(encoding="utf-8", errors="replace")[:512]
    if marker not in head:
        raise ValueError(f"refusing to overwrite a file not generated by hermes-mistral-vibe: {path}")


def write_profile(
    vibe_home: Path, persona: str, hook_command: str, hook_script_source: str
) -> list[Path]:
    """Write only the four owned profile files (0700 dirs / 0600 files); touch nothing else.

    Refuses symlinked home/dirs/files and refuses to replace a generated file
    that lacks our header marker (someone else's hooks.toml stays untouched).
    """
    if vibe_home.is_symlink():
        raise ValueError(f"refusing symlinked VIBE_HOME: {vibe_home}")
    home_existed = vibe_home.exists()
    vibe_home.mkdir(parents=True, exist_ok=True)
    if vibe_home.is_symlink():
        raise ValueError(f"refusing symlinked VIBE_HOME: {vibe_home}")
    if not home_existed:
        vibe_home.chmod(0o700)
    agents_dir, prompts_dir, hooks_dir = vibe_home / "agents", vibe_home / "prompts", vibe_home / "hooks"
    for directory in (agents_dir, prompts_dir, hooks_dir):
        _private_dir(directory)
    written = [
        agents_dir / "hermes.toml",
        prompts_dir / "hermes.md",
        vibe_home / "hooks.toml",
        hooks_dir / "hmv_hook.py",
    ]
    _assert_owned(written[0], "# Generated by hermes-mistral-vibe")
    _assert_owned(written[1], "generated by hermes-mistral-vibe")
    _assert_owned(written[2], "# Generated by hermes-mistral-vibe")
    _assert_owned(written[3], "HMV Vibe hook")
    _write_private(written[0], render_agent_toml(persona))
    _write_private(
        written[1],
        "<!-- generated by hermes-mistral-vibe: edit the persona in Hermes config "
        "-->\n" + persona,
    )
    _write_private(written[2], render_hooks_toml(hook_command))
    _write_private(written[3], hook_script_source)
    return written
