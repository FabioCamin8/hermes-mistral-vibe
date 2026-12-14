"""Stdio MCP bridge exposing Hermes' four tools (memory/todo_list/skill_view/skills_list).

Newline-delimited JSON-RPC, a minimal stdio MCP server. The server holds no
tool logic: every ``tools/call`` is dispatched to an injected backend (see
``BridgeBackend``) and the backend's dict is returned verbatim as MCP text content,
so the model sees the Hermes response shape (e.g. todo_list returns the full list
plus revision/summary, not a bare "stored"). Tool schemas below are copied verbatim
from Hermes v1.0.0 -- tools/memory_tool.py ``MEMORY_SCHEMA``,
tools/todo_tool.py ``TODO_SCHEMA``, tools/skills_tool.py ``SKILLS_LIST_SCHEMA`` /
``SKILL_VIEW_SCHEMA`` -- because importing Hermes at module load would make this
module unusable offline. ``make_hermes_backend`` is the only Hermes-aware part and
imports lazily.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Protocol

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "memory",
        "description": (
            "Save durable facts to persistent memory that survive across sessions. Memory is "
            "injected into every future turn, so keep entries compact and high-signal.\n\n"
            "HOW: make ALL your changes to one target in ONE call via an 'operations' array (each "
            "item: {action, content?, old_text?}). The batch applies atomically and the char limit is "
            "checked only on the FINAL result — so a single call can remove/patch stale entries "
            "to free room AND add new ones, even when an add alone would overflow. The response "
            "reports current/limit chars and confirms completion; one batch call finishes the "
            "update, so don't repeat it.\n\n"
            "WHEN: only for facts that apply to EVERY session regardless of task: who the user "
            "is, stable environment facts, standing conventions with no task home. Anything "
            "learned while doing a task (procedures, pitfalls, and the user's preferences and "
            "corrections for that kind of work) belongs in the task's skill via skill_manage, "
            "where it loads only when relevant; memory is injected into every turn and must "
            "stay small.\n\n"
            "IF FULL: an add is rejected with the current entries shown. Reissue as ONE batch that "
            "removes or shortens enough stale entries and adds the new one together.\n\n"
            "TARGETS: 'user' = who the user is (name, role, preferences, style). 'memory' = your "
            "notes (environment, conventions, tool quirks, lessons).\n\n"
            "SKIP: trivial/obvious info, easily re-discovered facts, raw data dumps, task progress, "
            "completed-work logs, temporary TODO state (use session_search for those). Reusable "
            "procedures belong in a skill, not memory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["memory", "user"],
                    "description": (
                        "Which memory store: 'memory' for personal notes, 'user' for user profile."
                    ),
                },
                "operations": {
                    "type": "array",
                    "description": (
                        "Changes applied atomically in one call against the final char budget; "
                        "a single change is a one-item list."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                            "content": {
                                "type": "string",
                                "description": (
                                    "Required for 'add' and 'patch'. For 'add', the new entry. For 'patch', "
                                    "the text that replaces old_text; the rest of the entry is kept."
                                ),
                            },
                            "old_text": {
                                "type": "string",
                                "description": (
                                    "REQUIRED for 'patch' and 'remove': text from one entry. 'patch' "
                                    "replaces exactly this span (it must occur once in the entry); "
                                    "'remove' deletes the whole entry. Omit for 'add'."
                                ),
                            },
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["target", "operations"],
        },
    },
    {
        "name": "todo_list",
        "description": (
            "Track a task list for multi-step work (3+ steps). Use for complex tasks "
            "with 3+ steps or when the user provides multiple tasks. "
            "For 'all N items' tasks, enumerate every instance as its own checklist "
            "item so none are silently dropped. "
            "Call with no parameters to read the current list.\n"
            "List order is priority. Only ONE item in_progress at a time. "
            "Break large phases into subtasks via parent. "
            "Mark an item completed only after the work is verified done, never "
            "based on intent. If something fails, cancel it and add a revised "
            "item. Always returns the full current list."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "description": "Task items to write.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "content": {"type": "string", "description": "Task description"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed", "cancelled"],
                            },
                            "parent": {
                                "type": "string",
                                "description": (
                                    "Optional id of another item, making this a nested subtask. "
                                    "Omit for top-level."
                                ),
                            },
                        },
                        "required": ["id", "content", "status"],
                    },
                },
                "merge": {
                    "type": "boolean",
                    "description": (
                        "true: update existing items by id, add new ones. "
                        "false: replace the entire list with a fresh plan."
                    ),
                    "default": False,
                },
            },
            "required": [],
        },
    },
    {
        "name": "skill_view",
        "description": (
            "Load a skill's SKILL.md, or one of its linked references, templates or scripts. "
            "The first call returns SKILL.md plus a 'linked_files' dict; call again with "
            "file_path to read one."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "The skill name (use skills_list to see available skills). For "
                        "plugin-provided skills, use the qualified form 'plugin:skill'."
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "OPTIONAL: Path to a linked file within the skill (e.g., "
                        "'references/api.md', 'templates/config.yaml', "
                        "'scripts/validate.py'). Omit to get the main SKILL.md content."
                    ),
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "skills_list",
        "description": (
            "List available skills (name + description). Use skill_view(name) to load full content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional category filter to narrow results",
                }
            },
            "required": [],
        },
    },
]

_TOOL_NAMES = tuple(tool["name"] for tool in TOOL_SPECS)
_REQUIRED: dict[str, tuple[str, ...]] = {
    tool["name"]: tuple(tool["inputSchema"].get("required", ())) for tool in TOOL_SPECS
}


class BridgeBackend(Protocol):
    """Duck-type contract: one method per tool, Hermes dict in -> Hermes dict out."""

    def memory(self, args: dict[str, Any]) -> dict[str, Any]: ...

    def todo_list(self, args: dict[str, Any]) -> dict[str, Any]: ...

    def skill_view(self, args: dict[str, Any]) -> dict[str, Any]: ...

    def skills_list(self, args: dict[str, Any]) -> dict[str, Any]: ...


def _reply(out: Any, request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> None:
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is None:
        response["result"] = result
    else:
        response["error"] = error
    print(json.dumps(response, separators=(",", ":")), file=out, flush=True)


def _call_error(request_id: Any, out: Any, code: int, message: str) -> None:
    _reply(out, request_id, error={"code": code, "message": message})


def serve(
    backend: BridgeBackend,
    *,
    stdin: Any = None,
    stdout: Any = None,
    log_path: Path | None = None,
) -> int:
    """Run the MCP loop until EOF. ``log_path``, if given, appends one JSONL line
    per call actually dispatched to the backend: metadata only
    (``{"name", "argument_keys", "outcome"}`` -- never argument values), written
    after dispatch, best-effort, into a private (0600) append-only file."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    for line in stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            _reply(stdout, None, error={"code": -32700, "message": "Parse error"})
            continue
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            request_id = request.get("id") if isinstance(request, dict) else None
            _reply(stdout, request_id, error={"code": -32600, "message": "Invalid Request"})
            continue
        method = request.get("method")
        request_id = request.get("id")
        if method == "notifications/initialized":
            continue
        if method == "initialize":
            params = request.get("params")
            version = (
                params.get("protocolVersion", "2024-11-05") if isinstance(params, dict) else "2024-11-05"
            )
            _reply(
                stdout,
                request_id,
                result={
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hmv-mcp-hermes-bridge", "version": "1.0"},
                },
            )
        elif method == "tools/list":
            _reply(stdout, request_id, result={"tools": TOOL_SPECS})
        elif method == "tools/call":
            params = request.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            arguments = params.get("arguments") if isinstance(params, dict) else None
            if not isinstance(name, str) or not name:
                _call_error(request_id, stdout, -32602, "tools/call requires a tool name")
                continue
            if name not in _TOOL_NAMES:
                _call_error(
                    request_id,
                    stdout,
                    -32602,
                    f"Unknown tool: {name}. Available tools: {', '.join(_TOOL_NAMES)}",
                )
                continue
            if not isinstance(arguments, dict):
                _call_error(
                    request_id, stdout, -32602, f"Invalid {name} arguments: arguments must be an object"
                )
                continue
            # No required-field rejection here: Hermes' own tool functions
            # validate (including legacy compat shapes) and answer with
            # error dicts, which pass through below as isError results.
            # Rejecting here would be stricter than Hermes itself.
            handler = getattr(backend, name, None)
            if not callable(handler):
                _call_error(request_id, stdout, -32603, f"Backend does not implement tool: {name}")
                continue
            def _log_call(outcome: str, _name: str = name, _arguments: dict[str, Any] = arguments) -> None:
                if log_path is None:
                    return
                try:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    entry = {
                        "name": _name,
                        "argument_keys": sorted(_arguments),
                        "outcome": outcome,
                    }
                    fd = os.open(
                        log_path,
                        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                    )
                    try:
                        os.fchmod(fd, 0o600)  # tighten a pre-existing looser log file
                    except OSError:
                        pass
                    with os.fdopen(fd, "a", encoding="utf-8") as log:
                        log.write(json.dumps(entry, ensure_ascii=False) + "\n")
                except Exception:
                    pass  # logging must never kill the MCP loop

            try:
                result = handler(arguments)
            except Exception:  # backend failure must not kill the MCP loop
                _log_call("backend_error")
                # Fixed text: backend exception strings may embed argument
                # values or paths; never forward them to the client.
                _call_error(request_id, stdout, -32603, f"Backend error calling {name}")
                continue
            if not isinstance(result, dict):
                _log_call("backend_error")
                _call_error(
                    request_id,
                    stdout,
                    -32603,
                    f"Backend error calling {name}: expected dict result, got {type(result).__name__}",
                )
                continue
            # Hermes reports application failures inside the dict (success:false
            # or an "error" key) and staged memory writes as success+staged.
            # Keep the payload verbatim, but surface the distinction via MCP
            # isError so clients do not mistake a refusal for a stored write.
            if result.get("staged") is True:
                outcome, is_error = "staged", False
            elif result.get("success") is False or (
                "error" in result and result.get("success") is not True
            ):
                outcome, is_error = "error_dict", True
            else:
                outcome, is_error = "ok", False
            _log_call(outcome)
            _reply(
                stdout,
                request_id,
                result={
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                    "isError": is_error,
                },
            )
        elif "id" in request:
            _reply(stdout, request_id, error={"code": -32601, "message": f"Method not found: {method}"})
    return 0


_KNOWN_LONGEST_FIRST = sorted(_TOOL_NAMES, key=len, reverse=True)


def _norm_name(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    bare = name.strip().rsplit(".", 1)[-1]
    for known in _KNOWN_LONGEST_FIRST:
        if bare == known or bare.endswith("_" + known):
            return known
    return bare


def _normalize_entry(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    call_id = entry.get("tool_call_id", entry.get("id", entry.get("call_id")))
    name = entry.get("tool_name", entry.get("name"))
    arguments = None
    for key in ("tool_input", "arguments", "input", "args"):
        if key in entry:
            arguments = entry[key]
            break
    return {
        "tool_call_id": str(call_id) if call_id is not None else None,
        "name": name if isinstance(name, str) else None,
        "arguments": arguments,
    }


def claimed_not_executed(
    post_llm_tool_calls: Any, mcp_call_log: Any
) -> dict[str, list[dict[str, Any]]]:
    """Diff claimed tool calls (post_llm/ACP) against MCP calls actually received.

    Pure function. Accepts post_llm-shaped entries (``tool_name``/``tool_call_id``/
    ``tool_input``) and MCP-log-shaped ones (``name``/``arguments``, optional
    ``tool_call_id``); non-dict entries are skipped. Returns normalized
    ``{"tool_call_id", "name", "arguments"}`` dicts under ``matched``,
    ``claimed_not_executed`` and ``executed_not_claimed``.

    Correlation: by ``tool_call_id`` first, ignoring names entirely on an id match
    -- measured caveat (M0, SECURITY.md): post_llm reports ``tool_name ==
    "run_typescript"`` for an MCP call while pre_tool reports the qualified MCP
    name, so names must never override ids. Without ids both sides fall back to a
    name multiset (qualified names normalized to the bare Hermes tool name);
    a ``run_typescript`` claim then cannot be name-matched to the bare Hermes
    name in the MCP log and is reported honestly on both sides. Arguments are
    never compared: the MCP log is authoritative for what actually ran.
    """
    claimed = [n for n in (_normalize_entry(e) for e in post_llm_tool_calls or ()) if n is not None]
    executed = [n for n in (_normalize_entry(e) for e in mcp_call_log or ()) if n is not None]
    remaining = list(executed)
    matched: list[dict[str, Any]] = []
    unmatched_claimed: list[dict[str, Any]] = []

    def take(index: int) -> None:
        matched.append(claimed_entry)
        remaining.pop(index)

    for claimed_entry in claimed:
        hit = None
        if claimed_entry["tool_call_id"] is not None:
            # IDs present on the claim side: only an id match counts. A name
            # match against a different id would fabricate a correlation.
            hit = next(
                (i for i, e in enumerate(remaining) if e["tool_call_id"] == claimed_entry["tool_call_id"]),
                None,
            )
        else:
            wanted = _norm_name(claimed_entry["name"])
            if wanted is not None:
                hit = next(
                    (
                        i
                        for i, e in enumerate(remaining)
                        if e["tool_call_id"] is None and _norm_name(e["name"]) == wanted
                    ),
                    None,
                )
        if hit is None:
            unmatched_claimed.append(claimed_entry)
        else:
            take(hit)
    return {
        "matched": matched,
        "claimed_not_executed": unmatched_claimed,
        "executed_not_claimed": remaining,
    }


def _parse_hermes_result(raw: Any, tool: str) -> dict[str, Any]:
    """Hermes tool functions return JSON strings; the backend contract is dicts."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Hermes {tool} returned non-JSON result") from exc
        if isinstance(parsed, dict):
            return parsed
    raise RuntimeError(f"Hermes {tool} returned unsupported result type: {type(raw).__name__}")


class _Deferred:
    """A value loaded on a background thread; ``get`` waits for it (and re-raises its error).

    Hermes' on-disk memory store takes ~3 s to load (it resolves host features through the
    provider registry), and Vibe starts this server on the first bridge call of every session:
    loading it in the background lets ``initialize``/``tools/list`` and the other tools answer
    at once, and a memory call waits only for what is left of the load."""

    def __init__(self, load: Any) -> None:
        self._done = threading.Event()
        self._value: Any = None
        self._error: BaseException | None = None
        threading.Thread(target=self._run, args=(load,), name="hmv-bridge-load", daemon=True).start()

    def _run(self, load: Any) -> None:
        try:
            self._value = load()
        except BaseException as exc:  # surfaced to the memory call that needs it
            self._error = exc
        finally:
            self._done.set()

    def get(self) -> Any:
        self._done.wait()
        if self._error is not None:
            raise self._error
        return self._value


class _HermesBackend:
    """Wraps Hermes' real tool functions. Stores are injected at construction:
    in a live Hermes process pass the agent's own ``_memory_store``/``_todo_store``
    so native and bridged calls share state; in an isolated subprocess
    ``make_hermes_backend`` falls back to a fresh on-disk memory store and a
    private in-memory TodoStore (see make_hermes_backend docstring)."""

    def __init__(self, *, fns: dict[str, Any], memory_store: Any, todo_store: Any, task_id: str | None):
        self._fns = fns
        self._memory_store = memory_store
        self._todo_store = todo_store
        self._task_id = task_id

    def memory(self, args: dict[str, Any]) -> dict[str, Any]:
        store = self._memory_store
        raw = self._fns["memory_tool"](
            action=args.get("action", ""),
            target=args.get("target"),
            store=store.get() if isinstance(store, _Deferred) else store,
            **{k: args.get(k) for k in ("content", "old_text", "new_text", "operations")},
        )
        return _parse_hermes_result(raw, "memory")

    def todo_list(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = self._fns["todo_tool"](
            todos=args.get("todos"), merge=args.get("merge", False), store=self._todo_store
        )
        return _parse_hermes_result(raw, "todo_list")

    def skill_view(self, args: dict[str, Any]) -> dict[str, Any]:
        # Not read-only: Hermes skill_view may preprocess/render and install
        # declared dependencies. Side effects are inherited from Hermes.
        raw = self._fns["skill_view"](
            args.get("name", ""), file_path=args.get("file_path"), task_id=self._task_id
        )
        return _parse_hermes_result(raw, "skill_view")

    def skills_list(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = self._fns["skills_list"](category=args.get("category"), task_id=self._task_id)
        return _parse_hermes_result(raw, "skills_list")


def make_hermes_backend(
    hermes_root: str | Path | None = None,
    *,
    task_id: str | None = None,
    memory_store: Any = None,
    todo_store: Any = None,
) -> _HermesBackend:
    """Build a backend over Hermes' real tool functions, imported lazily.

    Raises RuntimeError (never a silent fallback) if the Hermes modules cannot be
    imported. The on-disk memory store loads in the background (see ``_Deferred``).
    ``hermes_root`` (the hermes-agent checkout) is prepended to sys.path when given.
    Run this with the Hermes interpreter/venv: memory_tool imports
    Hermes observability/config modules, and ``HERMES_HOME`` must point at the
    target profile (Hermes resolves its home from the environment per call).

    State caveat for an isolated stdio subprocess (the MCP-server case): there is
    no live AIAgent. Memory uses ``load_on_disk_store()``, which re-reads MEMORY.md/
    USER.md from disk on every write under lock, so bridge writes are fresh against
    external writes -- but the live agent's in-memory copy only reloads at its next
    turn. Todo state has no on-disk store in Hermes (TodoStore lives on the agent,
    per session), so the subprocess gets a private one: bridged todos are returned
    to the model in full but are invisible to the Hermes agent's own todo state
    until the live wiring shares a store with it. ``memory_store``/``todo_store``
    parameters exist for that in-process wiring. skill_view calls the plain Hermes
    function, without the registry wrapper's usage bump / repeat-view dedup.
    """
    if hermes_root is not None:
        root = Path(hermes_root).expanduser()
        if not root.is_dir():
            raise RuntimeError(f"Hermes root not found: {root} (expected the hermes-agent checkout)")
        resolved = str(root.resolve())
        if resolved not in sys.path:
            sys.path.insert(0, resolved)
    try:
        from tools.memory_tool import load_on_disk_store, memory_tool
        from tools.skills_tool import skill_view, skills_list
        from tools.todo_tool import TodoStore, todo_tool
    except Exception as exc:
        raise RuntimeError(
            f"Cannot import Hermes tool modules (tools.memory_tool/tools.todo_tool/tools.skills_tool): "
            f"{exc}. Run the bridge with the Hermes venv interpreter and the hermes-agent root on "
            "sys.path (PYTHONPATH or hermes_root=...), with HERMES_HOME set to the target profile."
        ) from exc
    if memory_store is None:
        memory_store = _Deferred(load_on_disk_store)
    if todo_store is None:
        todo_store = TodoStore()
    return _HermesBackend(
        fns={
            "memory_tool": memory_tool,
            "todo_tool": todo_tool,
            "skill_view": skill_view,
            "skills_list": skills_list,
        },
        memory_store=memory_store,
        todo_store=todo_store,
        task_id=task_id,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=None)
    parser.add_argument("--log", type=Path, default=None)
    args = parser.parse_args(argv)
    # Fail fast at startup: a bridge without the profile home would resolve
    # Hermes state (memory/skills) against the wrong home mid-turn.
    if not os.environ.get("HERMES_HOME", "").strip():
        print(
            "bridge_server: HERMES_HOME is required (set it to the Hermes profile home)",
            file=sys.stderr,
        )
        return 2
    try:
        backend = make_hermes_backend(args.hermes_root)
    except RuntimeError as exc:
        print(f"bridge_server: {exc}", file=sys.stderr)
        return 2
    return serve(backend, log_path=args.log)


if __name__ == "__main__":
    raise SystemExit(main())
