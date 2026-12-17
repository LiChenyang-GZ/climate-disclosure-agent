"""Shorten old searches in the prompt while preserving evidence (D15, D59, D98).

keep_tool_results controls how many of the newest searches and failed reads
stay in full. All list_documents results and successful read_unit results stay
in full so the model can still see document and part ids and the evidence it read.
"""

import json
from collections.abc import Iterator
from typing import Any

from pydantic import ValidationError

from cda.llm.types import Message, ToolCall
from cda.tools.envelope import ToolResult

MAX_UNIT_IDS = 20
NOTE = "Older search result shortened. Units you opened with read_unit stay in full above."


def _tool_result(message: Message) -> ToolResult | None:
    """A tool message holding a ToolResult envelope; feedback messages are plain text."""
    if message.role != "tool" or not message.content:
        return None
    try:
        return ToolResult.model_validate_json(message.content)
    except ValidationError:
        return None


def _unit_ids(value: Any, out: list[str]) -> None:
    if isinstance(value, dict):
        uid = value.get("unit_id")
        if isinstance(uid, str) and uid not in out:
            out.append(uid)
        for child in value.values():
            _unit_ids(child, out)
    elif isinstance(value, list):
        for child in value:
            _unit_ids(child, out)


def unit_ids_of(value: Any, limit: int = MAX_UNIT_IDS) -> list[str]:
    """Unit ids in a tool result's data, in order, without repeats (T32 events)."""
    out: list[str] = []
    _unit_ids(value, out)
    return out[:limit]


def _arguments(call: ToolCall | None) -> Any:
    if call is None:
        return None
    try:
        return json.loads(call.arguments)
    except ValueError:
        return call.arguments


def shorten(result: ToolResult, call: ToolCall | None) -> str:
    summary = {
        "shortened": True,
        "tool": call.name if call else None,
        "args": _arguments(call),
        "category": result.category,
        "unit_ids": unit_ids_of(result.data),
        "note": NOTE,
    }
    hits = result.data.get("hits")
    if isinstance(hits, list):
        summary["hits"] = len(hits)
    return json.dumps(summary, ensure_ascii=False)


def _tool_messages(history: list[Message]) -> Iterator[tuple[int, ToolCall | None]]:
    calls: dict[str, ToolCall] = {}
    for i, message in enumerate(history):
        if message.role == "assistant":
            calls.update((call.id, call) for call in message.tool_calls)
        elif message.role == "tool":
            yield i, calls.get(message.tool_call_id or "")


def _successful_read(call: ToolCall | None, result: ToolResult) -> bool:
    # A not_found envelope is also ok, but it supplied no evidence.
    return call is not None and call.name == "read_unit" and result.category == "found"


def units_already_read(history: list[Message]) -> list[str]:
    """Requested unit ids ordered by last successful read, excluding incidental neighbours."""
    read: dict[str, None] = {}
    for i, call in _tool_messages(history):
        if call is None or call.name != "read_unit":
            continue
        result = _tool_result(history[i])
        if result is None or not _successful_read(call, result):
            continue
        args = _arguments(call)
        uid = args.get("unit_id") if isinstance(args, dict) else None
        if isinstance(uid, str):
            read.pop(uid, None)
            read[uid] = None
    return list(read)[-MAX_UNIT_IDS:]


def shorten_history(history: list[Message], keep: int) -> list[Message]:
    """Shorten only searches and failed reads older than the newest `keep` of those results."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    results = []
    for i, call in _tool_messages(history):
        if call is not None and call.name == "list_documents":
            continue
        result = _tool_result(history[i])
        if result is not None and not _successful_read(call, result):
            results.append((i, call, result))
    out = list(history)
    for i, call, result in results[:-keep]:
        out[i] = Message("tool", shorten(result, call), tool_call_id=history[i].tool_call_id)
    return out
