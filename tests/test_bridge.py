import json
from pathlib import Path

from vibe_core.bridge import parse_reply, render_prompt

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_PREAMBLE = (
    "You are being used as the active ACP agent backend for Hermes.",
    "Use ACP capabilities to complete tasks.",
    "IMPORTANT: If you take an action with a tool, you MUST output tool calls using <tool_call>{...}</tool_call> blocks with JSON exactly in OpenAI function-call shape.",  # noqa: E501 (verbatim Hermes wire string)
    "If no tool is needed, answer normally.",
)
REFERENCE_TOOL_CALL_CONTRACT = (
    "Available tools (OpenAI function schema). "
    "When using a tool, emit ONLY <tool_call>{...}</tool_call> with one JSON object "
    "containing id/type/function{name,arguments}. arguments must be a JSON string."
)


def test_render_prompt_matches_hermes_v0236_reference():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "memory",
                "description": "Write a note.",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                },
            },
        },
        None,
        {"type": "function", "function": {"name": "  "}},
    ]
    tool_choice = {"type": "function", "function": {"name": "memory"}}
    messages = [
        {"role": "system", "content": "  Keep the note.  "},
        {
            "role": "developer",
            "content": [
                {"type": "text", "text": "Use local context. "},
                "Then save it.",
                {"type": "image", "url": "ignored"},
            ],
        },
        {"role": "user", "content": {"text": "  Save café. "}},
        {"role": "mystery", "content": "  Go.  "},
    ]
    specs = [
        {
            "name": "memory",
            "description": "Write a note.",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        }
    ]
    transcript = (
        "Conversation transcript:\n\n"
        "System:\nKeep the note.\n\n"
        "Context:\nUse local context.\nThen save it.\n\n"
        "User:\nSave café.\n\n"
        "Context:\nGo."
    )
    sections = [
        *REFERENCE_PREAMBLE,
        REFERENCE_TOOL_CALL_CONTRACT + "\n" + json.dumps(specs, ensure_ascii=False),
        f"Tool choice hint: {json.dumps(tool_choice, ensure_ascii=False)}",
        transcript,
        "Continue the conversation from the latest user request.",
    ]
    expected = "\n\n".join(section.strip() for section in sections if section and section.strip())

    assert render_prompt(tools, messages, tool_choice) == expected


def _wire_call(name, arguments, call_id="call-1"):
    value = {"type": "function", "function": {"name": name, "arguments": arguments}}
    if call_id is not None:
        value["id"] = call_id
    return "<tool_call>" + json.dumps(value, ensure_ascii=False) + "</tool_call>"


def test_parse_one_tool_call_with_json_string_arguments():
    block = _wire_call(" memory ", '{"action":"add","content":"café"}', "msg-1")

    assert parse_reply("Before\n" + block + "\nAfter", set()) == (
        [{"id": "msg-1", "name": "memory", "arguments": {"action": "add", "content": "café"}}],
        "Before\nAfter",
        [],
    )


def test_parse_two_blocks_with_dict_and_string_arguments_and_missing_id():
    first = _wire_call("todo", {"action": "list"}, None)
    second = _wire_call("memory", '{"action":"remove"}', "msg-2")

    calls, text, errors = parse_reply(first + "\n" + second, {"todo", "memory"})

    assert calls == [
        {"id": "acp_call_1", "name": "todo", "arguments": {"action": "list"}},
        {"id": "msg-2", "name": "memory", "arguments": {"action": "remove"}},
    ]
    assert text == ""
    assert errors == []


def test_bare_json_fallback_runs_only_when_no_tool_call_block():
    bare = json.dumps(
        {
            "id": "bare-1",
            "type": "function",
            "function": {"name": "memory", "arguments": '{"action":"add"}'},
        }
    )

    calls, text, errors = parse_reply("Before " + bare + " After", set())
    assert calls == [{"id": "bare-1", "name": "memory", "arguments": {"action": "add"}}]
    assert text == "Before\nAfter"
    assert errors == []

    block = _wire_call("todo", '{"action":"list"}', "block-1")
    calls, text, errors = parse_reply(block + " " + bare, set())
    assert [call["id"] for call in calls] == ["block-1"]
    assert text == bare
    assert errors == []


def test_malformed_block_is_reported_and_removed():
    calls, text, errors = parse_reply("Before <tool_call>{nope}</tool_call> After", {"memory"})

    assert calls == []
    assert text == "Before\nAfter"
    assert errors == ["malformed tool_call block"]


def test_unknown_tool_is_returned_and_non_json_arguments_are_preserved():
    block = _wire_call("shell", "not-json", "unknown-1")

    calls, text, errors = parse_reply(block, {"memory"})

    assert calls == [
        {"id": "unknown-1", "name": "shell", "arguments": {"_raw": "not-json"}}
    ]
    assert text == ""
    assert errors == []


def test_fenced_tool_call_formats_are_plain_text():
    for fence in ("tool_call", "json"):
        marker = chr(96) * 3
        text = f"{marker}{fence}\n{{\"name\":\"memory\",\"arguments\":{{}}}}\n{marker}"
        assert parse_reply(text, {"memory"}) == ([], text, [])


def test_d3_cases_have_required_distribution_and_unique_ids():
    cases = [
        json.loads(line)
        for line in (ROOT / "tests/fixtures/d3_cases.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(cases) == 100
    assert len({case["id"] for case in cases}) == 100
    assert sum(bool(case["expect"]) for case in cases) == 70
    assert sum(bool(case["expect"]) and case["expect"][0]["name"] == "memory" for case in cases) == 40
    assert sum(bool(case["expect"]) and case["expect"][0]["name"] == "todo_list" for case in cases) == 30
