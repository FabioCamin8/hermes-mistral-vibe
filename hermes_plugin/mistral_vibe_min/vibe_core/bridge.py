"""Text bridge for routing selected Hermes tools through an ACP agent."""

from __future__ import annotations

import json
import re
from typing import Any

_PROMPT_PREAMBLE = (
    "You are being used as the active ACP agent backend for Hermes.",
    "Use ACP capabilities to complete tasks.",
    "IMPORTANT: If you take an action with a tool, you MUST output tool calls using <tool_call>{...}</tool_call> blocks with JSON exactly in OpenAI function-call shape.",  # noqa: E501 (verbatim Hermes wire string)
    "If no tool is needed, answer normally.",
)
_ROLE_LABELS = {
    "system": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "context": "Context",
}
_TOOL_CALL_CONTRACT = (
    "Available tools (OpenAI function schema). "
    "When using a tool, emit ONLY <tool_call>{...}</tool_call> with one JSON object "
    "containing id/type/function{name,arguments}. arguments must be a JSON string."
)
_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_TOOL_CALL_JSON_RE = re.compile(
    r'\{\s*"id"\s*:\s*"[^"]+"\s*,\s*"type"\s*:\s*"function"\s*,\s*"function"\s*:\s*\{.*?\}\s*\}',
    re.DOTALL,
)


def _named_function(value: Any) -> tuple[dict[str, Any], str] | None:
    function = value.get("function") if isinstance(value, dict) else None
    name = function.get("name") if isinstance(function, dict) else None
    return (function, name.strip()) if isinstance(name, str) and name.strip() else None


def _render_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        return (
            content["content"].strip()
            if isinstance(content.get("content"), str)
            else json.dumps(content, ensure_ascii=True)
        )
    if isinstance(content, list):
        parts = [
            item if isinstance(item, str) else item["text"].strip()
            for item in content
            if isinstance(item, str)
            or (isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip())
        ]
        return "\n".join(parts).strip()
    if isinstance(content, str):
        return content.strip()
    return str(content).strip()


def render_prompt(
    tools: list[dict[str, Any]], messages: list[dict[str, Any]], tool_choice: Any = None
) -> str:
    """Render Hermes' OpenAI tool bridge and transcript as one ACP prompt."""
    sections = list(_PROMPT_PREAMBLE)
    specs = []
    for tool in tools:
        named = _named_function(tool)
        if named is not None:
            function, name = named
            specs.append(
                {
                    "name": name,
                    "description": function.get("description", ""),
                    "parameters": function.get("parameters", {}),
                }
            )
    if specs:
        sections.append(_TOOL_CALL_CONTRACT + "\n" + json.dumps(specs, ensure_ascii=False))
    if tool_choice is not None:
        sections.append(f"Tool choice hint: {json.dumps(tool_choice, ensure_ascii=False)}")

    transcript = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "unknown").strip().lower()
        if content := _render_message_content(message.get("content")):
            transcript.append(f"{_ROLE_LABELS.get(role, 'Context')}:\n{content}")
    if transcript:
        sections.append("Conversation transcript:\n\n" + "\n\n".join(transcript))
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


def _parse_tool_call(raw_json: str, ordinal: int) -> dict[str, Any] | None:
    try:
        value = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return None
    named = _named_function(value)
    if named is None:
        return None
    function, name = named
    arguments = function.get("arguments", "{}")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    call_id = value.get("id")
    if not isinstance(call_id, str) or not call_id.strip():
        call_id = f"acp_call_{ordinal}"
    try:
        parsed_arguments = json.loads(arguments)
    except json.JSONDecodeError:
        parsed_arguments = {"_raw": arguments}
    if not isinstance(parsed_arguments, dict):
        parsed_arguments = {"_raw": arguments}
    return {"id": call_id, "name": name, "arguments": parsed_arguments}


def parse_reply(
    text: str, tool_names: set[str]
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Extract Hermes-style tool calls, preserving other text and reporting malformed blocks."""
    calls = []
    errors = []
    consumed_spans = []

    for match in _TOOL_CALL_BLOCK_RE.finditer(text):
        call = _parse_tool_call(match.group(1), len(calls) + 1)
        if call is None:
            errors.append("malformed tool_call block")
        else:
            calls.append(call)
        consumed_spans.append((match.start(), match.end()))

    if not calls:
        for match in _TOOL_CALL_JSON_RE.finditer(text):
            if call := _parse_tool_call(match.group(0), len(calls) + 1):
                calls.append(call)
            consumed_spans.append((match.start(), match.end()))

    if not consumed_spans:
        return calls, text.strip(), errors

    consumed_spans.sort()
    merged = []
    for start, end in consumed_spans:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    parts = []
    cursor = 0
    for start, end in merged:
        if cursor < start:
            parts.append(text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(text):
        parts.append(text[cursor:])
    remaining = "\n".join(part.strip() for part in parts if part and part.strip()).strip()
    return calls, remaining, errors
