from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "hermes_plugin" / "mistral_vibe_min" / "bridge_server.py"
EXPECTED_TOOLS = ["memory", "todo_list", "skill_view", "skills_list"]


@pytest.fixture(scope="module")
def bridge() -> object:
    spec = importlib.util.spec_from_file_location("_hmv_bridge_server_test", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_tool_specs_match_saved_harness_for_memory_and_todo(bridge) -> None:
    """Offline drift guard: bridge memory/todo schemas copy the Phase 0 harness,
    which was itself transcribed from Hermes (d3_tools.json)."""
    definitions = json.loads((ROOT / "tests/fixtures/d3_tools.json").read_text(encoding="utf-8"))
    expected = {}
    for tool in definitions:
        fn = tool["function"]
        expected[fn["name"]] = {"description": fn.get("description", ""), "inputSchema": fn["parameters"]}
    specs = {tool["name"]: tool for tool in bridge.TOOL_SPECS}
    assert [tool["name"] for tool in bridge.TOOL_SPECS] == EXPECTED_TOOLS
    for name, want in expected.items():
        assert specs[name]["description"] == want["description"], name
        assert specs[name]["inputSchema"] == want["inputSchema"], name
    assert specs["skill_view"]["inputSchema"]["required"] == ["name"]
    assert specs["skills_list"]["inputSchema"]["required"] == []


_FAKE_RUNNER = textwrap.dedent(
    """
    import importlib.util
    import json
    import sys

    spec = importlib.util.spec_from_file_location("bridge_under_test", __SERVER_REPR__)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    STATUSES = ("pending", "in_progress", "completed", "cancelled")
    LIMITS = {"memory": 2200, "user": 1375}


    class FakeBackend:
        def __init__(self):
            self.state = {"memory": ["Deployments freeze on Monday."], "user": [], "todos": []}
            self.revision = 0

        def memory(self, args):
            target = args["target"]
            entries = list(self.state[target])
            for op in args["operations"]:
                action = op.get("action")
                if action == "add":
                    entries.append(op["content"])
                elif action == "patch":
                    hits = [i for i, e in enumerate(entries) if op["old_text"] in e]
                    if len(hits) != 1:
                        return {"success": False, "error": "No unique entry matches old_text"}
                    entries[hits[0]] = entries[hits[0]].replace(op["old_text"], op["content"], 1)
                elif action == "remove":
                    hits = [i for i, e in enumerate(entries) if op["old_text"] in e]
                    if len(hits) != 1:
                        return {"success": False, "error": "No unique entry matches old_text"}
                    entries.pop(hits[0])
                else:
                    return {"success": False, "error": "Invalid memory operation"}
            self.state[target] = entries
            chars = len("\\n§\\n".join(entries))
            limit = LIMITS[target]
            usage = f"{min(100, int(chars / limit * 100))}% — {chars:,}/{limit:,} chars"
            return {
                "success": True,
                "done": True,
                "target": target,
                "usage": usage,
                "entry_count": len(entries),
                "message": f"Applied {len(args['operations'])} operation(s).",
                "note": "Write saved. This update is complete — do not repeat it.",
            }

        def todo_list(self, args):
            if "todos" in args:
                todos = [dict(t) for t in args["todos"]]
                if args.get("merge"):
                    merged = {t["id"]: t for t in self.state["todos"]}
                    order = [t["id"] for t in self.state["todos"]]
                    for todo in todos:
                        if todo["id"] not in merged:
                            order.append(todo["id"])
                        merged[todo["id"]] = todo
                    self.state["todos"] = [merged[i] for i in order]
                else:
                    self.state["todos"] = todos
                if self.state["todos"] != args.get("_before"):
                    self.revision += 1
            items = [dict(t) for t in self.state["todos"]]
            summary = {"total": len(items)}
            for status in STATUSES:
                summary[status] = sum(1 for t in items if t["status"] == status)
            return {"todos": items, "revision": self.revision, "summary": summary}

        def skills_list(self, args):
            skills = [{"name": "demo", "description": "Demo skill", "category": "demo"}]
            if args.get("category") and args["category"] != "demo":
                skills = []
            return {
                "success": True,
                "skills": skills,
                "categories": sorted({s["category"] for s in skills}),
                "count": len(skills),
                "hint": "Use skill_view(name) to see full content, tags, and linked files",
            }

        def skill_view(self, args):
            if args.get("name") != "demo":
                return {"success": False, "error": f"Skill '{args.get('name')}' not found."}
            return {
                "success": True,
                "name": "demo",
                "description": "Demo skill",
                "tags": [],
                "related_skills": [],
                "content": "# demo",
                "path": "demo/SKILL.md",
                "skill_dir": None,
                "linked_files": None,
                "usage_hint": None,
            }


    from pathlib import Path
    log_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    raise SystemExit(module.serve(FakeBackend(), log_path=log_path))
    """
)


def _spawn_server(tmp_path: Path) -> subprocess.Popen:
    runner = tmp_path / "fake_bridge_runner.py"
    runner.write_text(
        _FAKE_RUNNER.replace("__SERVER_REPR__", repr(str(SERVER))),
        encoding="utf-8",
    )
    return subprocess.Popen(
        [sys.executable, "-I", str(runner), str(tmp_path / "calls.jsonl")],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _request(process: subprocess.Popen, value: object) -> dict:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(json.dumps(value) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def _call(process: subprocess.Popen, request_id: int, name: str, arguments: object) -> dict:
    return _request(
        process,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def _text(response: dict) -> dict:
    return json.loads(response["result"]["content"][0]["text"])


def _finish(process: subprocess.Popen) -> None:
    assert process.stdin is not None
    process.stdin.close()
    assert process.wait(timeout=5) == 0


def test_bridge_server_subprocess_happy_path(tmp_path) -> None:
    process = _spawn_server(tmp_path)
    try:
        initialized = _request(process, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert initialized["result"]["capabilities"] == {"tools": {}}
        assert initialized["result"]["serverInfo"]["name"] == "hmv-mcp-hermes-bridge"

        listed = _request(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert [tool["name"] for tool in listed["result"]["tools"]] == EXPECTED_TOOLS

        added = _text(
            _call(
                process,
                3,
                "memory",
                {
                    "target": "memory",
                    "operations": [{"action": "add", "content": "Staging starts Tuesday."}],
                },
            )
        )
        assert set(added) == {"success", "done", "target", "usage", "entry_count", "message", "note"}
        assert added["success"] is True and added["done"] is True and added["entry_count"] == 2
        chars = len("\n§\n".join(["Deployments freeze on Monday.", "Staging starts Tuesday."]))
        assert added["usage"] == f"{int(chars / 2200 * 100)}% — {chars:,}/2,200 chars"

        patched = _text(
            _call(
                process,
                4,
                "memory",
                {
                    "target": "user",
                    "operations": [{"action": "add", "content": "Prefers brief summaries."}],
                },
            )
        )
        assert patched["target"] == "user" and patched["entry_count"] == 1

        written = _text(
            _call(
                process,
                5,
                "todo_list",
                {
                    "todos": [
                        {"id": "a", "content": "First task", "status": "in_progress"},
                        {"id": "b", "content": "Second task", "status": "pending"},
                    ]
                },
            )
        )
        # Hermes shape: full list on every call, plus revision and summary.
        assert written["todos"][0]["id"] == "a" and len(written["todos"]) == 2
        assert written["revision"] == 1
        assert written["summary"] == {
            "total": 2,
            "pending": 1,
            "in_progress": 1,
            "completed": 0,
            "cancelled": 0,
        }
        assert _text(_call(process, 6, "todo_list", {})) == written

        listed_skills = _text(_call(process, 7, "skills_list", {}))
        assert listed_skills["success"] is True and listed_skills["count"] == 1
        viewed = _text(_call(process, 8, "skill_view", {"name": "demo"}))
        assert viewed["success"] is True and viewed["name"] == "demo" and viewed["content"] == "# demo"
    finally:
        _finish(process)

    logged = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert [row["name"] for row in logged] == [
        "memory",
        "memory",
        "todo_list",
        "todo_list",
        "skills_list",
        "skill_view",
    ]


def test_bridge_server_validation_and_dispatch_semantics(tmp_path) -> None:
    process = _spawn_server(tmp_path)
    try:
        unknown = _call(process, 1, "shell", {})
        assert unknown["error"]["code"] == -32602 and "Unknown tool: shell" in unknown["error"]["message"]

        non_dict = _call(process, 2, "todo_list", ["not", "an", "object"])
        assert non_dict["error"]["code"] == -32602
        assert "arguments must be an object" in non_dict["error"]["message"]

        # Schema-level problems are the backend's job (Hermes validates and
        # answers with error dicts; legacy compat shapes included): the
        # bridge dispatches and surfaces the result instead of rejecting.
        missing = _call(process, 3, "memory", {"target": "memory"})
        # Dispatched (not bridge-rejected): the fake backend itself raises on
        # the missing operations, surfacing as a backend error.
        assert missing["error"]["code"] == -32603

        missing_name = _call(process, 4, "skill_view", {"file_path": "references/a.md"})
        assert "error" not in missing_name and missing_name["result"]["isError"] is True

        assert process.stdin is not None and process.stdout is not None
        process.stdin.write("not json\n")
        process.stdin.flush()
        parse_error = json.loads(process.stdout.readline())
        assert parse_error["error"]["code"] == -32700

        # The loop survives all of the above and still dispatches a valid call.
        assert _text(_call(process, 5, "todo_list", {}))["todos"] == []
    finally:
        _finish(process)

    logged = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert logged == [
        {"name": "memory", "argument_keys": ["target"], "outcome": "backend_error"},
        {"name": "skill_view", "argument_keys": ["file_path"], "outcome": "error_dict"},
        {"name": "todo_list", "argument_keys": [], "outcome": "ok"},
    ]


def test_bridge_server_main_rejects_missing_hermes_root(tmp_path) -> None:
    completed = subprocess.run(
        [sys.executable, "-I", str(SERVER), "--hermes-root", str(tmp_path / "missing-root")],
        cwd=ROOT,
        env={**os.environ, "HERMES_HOME": str(tmp_path)},
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 2
    assert completed.stdout == ""
    assert "Hermes root not found" in completed.stderr


def test_bridge_serve_backend_exception_is_mcp_error_not_crash(bridge) -> None:
    class Exploding:
        def memory(self, args):
            raise RuntimeError("boom")

        def todo_list(self, args):
            return {"todos": []}

        def skill_view(self, args):
            return "not a dict"

        def skills_list(self, args):
            return {"success": True, "skills": []}

    def call(cid, name, arguments):
        return {
            "jsonrpc": "2.0",
            "id": cid,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

    requests = [
        call(1, "memory", {"target": "memory", "operations": []}),
        call(2, "skill_view", {"name": "demo"}),
        call(3, "todo_list", {}),
    ]
    out = io.StringIO()
    stdin = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    rc = bridge.serve(Exploding(), stdin=stdin, stdout=out)
    assert rc == 0
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies[0]["error"]["code"] == -32603 and "boom" not in replies[0]["error"]["message"]
    assert replies[1]["error"]["code"] == -32603 and "expected dict" in replies[1]["error"]["message"]
    assert replies[2]["result"]["content"][0]["text"] == '{"todos": []}'
    assert replies[2]["result"]["isError"] is False


def test_bridge_serve_marks_hermes_error_dicts_and_staged(bridge) -> None:
    class Mixed:
        def memory(self, args):
            return {"success": False, "error": "boom"}

        def todo_list(self, args):
            return {"error": "TodoStore not initialized"}

        def skill_view(self, args):
            return {"success": True, "staged": True, "pending_id": "p1"}

        def skills_list(self, args):
            return {"success": True, "skills": []}

    def call(cid, name, arguments):
        return {
            "jsonrpc": "2.0",
            "id": cid,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

    requests = [
        call(1, "memory", {"target": "memory", "operations": []}),
        call(2, "todo_list", {}),
        call(3, "skill_view", {"name": "demo"}),
        call(4, "skills_list", {}),
    ]
    out = io.StringIO()
    stdin = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    assert bridge.serve(Mixed(), stdin=stdin, stdout=out) == 0
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["result"]["isError"] for r in replies] == [True, True, False, False]
    # Payloads stay verbatim; only the MCP-level flag is added.
    assert json.loads(replies[0]["result"]["content"][0]["text"]) == {"success": False, "error": "boom"}


def test_make_hermes_backend_wraps_lazy_imports_and_parses_json_strings(bridge, monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []
    loaded_store = object()

    class FakeTodoStore:
        pass

    def fake_memory_tool(**kwargs):
        calls.append(("memory", kwargs))
        return json.dumps({"success": True, "done": True, "target": kwargs["target"]})

    def fake_todo_tool(**kwargs):
        calls.append(("todo", kwargs))
        return json.dumps({"todos": [], "revision": 0, "summary": {"total": 0}})

    def fake_skill_view(name, file_path=None, task_id=None):
        calls.append(("view", {"name": name, "file_path": file_path, "task_id": task_id}))
        return json.dumps({"success": True, "name": name})

    def fake_skills_list(category=None, task_id=None):
        calls.append(("list", {"category": category, "task_id": task_id}))
        return json.dumps({"success": True, "skills": [], "count": 0})

    tools_pkg = ModuleType("tools")
    tools_pkg.__path__ = []
    mem_mod = ModuleType("tools.memory_tool")
    mem_mod.memory_tool = fake_memory_tool
    mem_mod.load_on_disk_store = lambda: calls.append(("load_store", {})) or loaded_store
    todo_mod = ModuleType("tools.todo_tool")
    todo_mod.todo_tool = fake_todo_tool
    todo_mod.TodoStore = FakeTodoStore
    skills_mod = ModuleType("tools.skills_tool")
    skills_mod.skill_view = fake_skill_view
    skills_mod.skills_list = fake_skills_list
    for name, mod in {
        "tools": tools_pkg,
        "tools.memory_tool": mem_mod,
        "tools.todo_tool": todo_mod,
        "tools.skills_tool": skills_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    backend = bridge.make_hermes_backend(task_id="task-1")

    assert backend.memory({"target": "user", "operations": [{"action": "add", "content": "x"}]}) == {
        "success": True,
        "done": True,
        "target": "user",
    }
    assert calls[0][0] == "load_store"  # the memory call waited for the background load
    _, mem_kwargs = calls[1]
    assert mem_kwargs["store"] is loaded_store
    assert mem_kwargs["action"] == "" and mem_kwargs["target"] == "user"
    assert mem_kwargs["operations"] == [{"action": "add", "content": "x"}]

    assert backend.todo_list({})["revision"] == 0
    _, todo_kwargs = calls[2]
    assert isinstance(todo_kwargs["store"], FakeTodoStore)
    assert todo_kwargs["todos"] is None and todo_kwargs["merge"] is False

    assert backend.skill_view({"name": "demo", "file_path": "references/a.md"}) == {
        "success": True,
        "name": "demo",
    }
    assert calls[3] == ("view", {"name": "demo", "file_path": "references/a.md", "task_id": "task-1"})
    assert backend.skills_list({"category": "demo"})["count"] == 0
    assert calls[4] == ("list", {"category": "demo", "task_id": "task-1"})

    # Injected live-agent stores must be honoured (the M5 shared-state wiring point):
    # no fresh on-disk store / TodoStore is created behind the caller's back.
    load_count = sum(1 for kind, _ in calls if kind == "load_store")
    shared_memory, shared_todo = object(), object()
    shared = bridge.make_hermes_backend(memory_store=shared_memory, todo_store=shared_todo)
    assert sum(1 for kind, _ in calls if kind == "load_store") == load_count
    shared.todo_list({})
    assert calls[-1][1]["store"] is shared_todo
    shared.memory({"target": "memory", "operations": []})
    assert calls[-1][1]["store"] is shared_memory


def test_make_hermes_backend_import_failure_is_clear_error(bridge, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "tools.memory_tool", None)
    with pytest.raises(RuntimeError, match="Cannot import Hermes tool modules"):
        bridge.make_hermes_backend()


def test_claimed_match_by_id_despite_run_typescript_name(bridge) -> None:
    claimed = [{"tool_name": "run_typescript", "tool_call_id": "call-1", "tool_input": {"code": "..."}}]
    executed = [{"name": "memory", "arguments": {"target": "memory"}, "tool_call_id": "call-1"}]
    snapshot = copy.deepcopy((claimed, executed))

    result = bridge.claimed_not_executed(claimed, executed)

    assert result["claimed_not_executed"] == []
    assert result["executed_not_claimed"] == []
    assert result["matched"] == [
        {"tool_call_id": "call-1", "name": "run_typescript", "arguments": {"code": "..."}}
    ]
    assert (claimed, executed) == snapshot


def test_claimed_match_by_name_without_ids_uses_multiset(bridge) -> None:
    claimed = [
        {"tool_name": "mcp_hmv_bridge.memory", "tool_input": {"target": "memory"}},
        {"name": "memory", "arguments": {"target": "memory"}},
    ]
    executed = [{"name": "memory", "arguments": {"target": "user"}}]

    result = bridge.claimed_not_executed(claimed, executed)

    assert len(result["matched"]) == 1
    assert len(result["claimed_not_executed"]) == 1
    assert result["executed_not_claimed"] == []


def test_claimed_not_executed_run_typescript_without_id_is_honest(bridge) -> None:
    # M0 caveat: without a tool_call_id in the MCP log, a run_typescript claim
    # cannot be name-matched to the bare Hermes tool that actually executed.
    claimed = [{"tool_name": "run_typescript", "tool_input": {"code": "await tools.memory(...)"}}]
    executed = [{"name": "memory", "arguments": {"target": "memory", "operations": []}}]

    result = bridge.claimed_not_executed(claimed, executed)

    assert [e["name"] for e in result["claimed_not_executed"]] == ["run_typescript"]
    assert [e["name"] for e in result["executed_not_claimed"]] == ["memory"]
    assert result["matched"] == []


def test_executed_not_claimed_and_non_dict_entries_skipped(bridge) -> None:
    result = bridge.claimed_not_executed(
        ["garbage", None],
        [{"name": "todo_list", "arguments": {}}, 42],
    )
    assert result["matched"] == []
    assert result["claimed_not_executed"] == []
    assert result["executed_not_claimed"] == [
        {"tool_call_id": None, "name": "todo_list", "arguments": {}}
    ]


def test_claimed_with_id_never_name_matched_to_different_id(bridge) -> None:
    claimed = [{"tool_call_id": "call-a", "tool_name": "memory", "tool_input": {}}]
    executed = [{"name": "memory", "arguments": {}, "tool_call_id": "call-b"}]

    result = bridge.claimed_not_executed(claimed, executed)

    assert result["matched"] == []
    assert len(result["claimed_not_executed"]) == 1
    assert len(result["executed_not_claimed"]) == 1


def test_make_hermes_backend_loads_the_memory_store_in_the_background(bridge, monkeypatch) -> None:
    release = threading.Event()
    store = object()
    seen: list[object] = []
    tools_pkg = ModuleType("tools")
    tools_pkg.__path__ = []
    mem_mod = ModuleType("tools.memory_tool")
    mem_mod.load_on_disk_store = lambda: release.wait(5) and store
    mem_mod.memory_tool = lambda **kw: seen.append(kw["store"]) or json.dumps({"success": True})
    todo_mod = ModuleType("tools.todo_tool")
    todo_mod.TodoStore = object
    todo_mod.todo_tool = lambda **kw: json.dumps({"todos": [], "revision": 0})
    skills_mod = ModuleType("tools.skills_tool")
    skills_mod.skill_view = skills_mod.skills_list = lambda *a, **k: json.dumps({"success": True})
    for name, mod in {"tools": tools_pkg, "tools.memory_tool": mem_mod,
                      "tools.todo_tool": todo_mod, "tools.skills_tool": skills_mod}.items():
        monkeypatch.setitem(sys.modules, name, mod)

    backend = bridge.make_hermes_backend()  # returns while the store is still loading
    assert backend.todo_list({})["revision"] == 0  # other tools do not wait for it
    threading.Timer(0.1, release.set).start()
    assert backend.memory({"target": "memory", "operations": []}) == {"success": True}
    assert seen == [store]

    def broken():
        raise OSError("disk")

    mem_mod.load_on_disk_store = broken
    with pytest.raises(OSError):
        bridge.make_hermes_backend().memory({"target": "memory"})
