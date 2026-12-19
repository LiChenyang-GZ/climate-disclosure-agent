"""Scripted network-free completion client for tests."""

import asyncio
import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any

from cda.checks.loader import default_check_set
from cda.llm.cost import ModelTable
from cda.llm.fingerprint import make_fingerprint
from cda.llm.types import LLMResponse, Message, ToolCall, ToolSpec, Usage


@dataclass(frozen=True)
class FakeTurn:
    content: str | None = None
    tool_calls: list[tuple[str, dict[str, Any] | str]] = field(default_factory=list)
    usage: Usage = field(default_factory=lambda: Usage(100, 20, 0))
    finish_reason: str | None = None


class FakeLLM:
    def __init__(
        self, script: list[FakeTurn | Exception], models: ModelTable | None = None
    ) -> None:
        self._script = iter(script)
        self._models = models
        self._call_id = 0
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        messages: list[Message],
        tools: list[ToolSpec],
        model_key: str,
        seed: int | None = None,
        tool_choice: str = "auto",
        max_output_tokens: int = 2000,
    ) -> LLMResponse:
        self.requests.append(
            copy.deepcopy(
                {
                    "messages": messages,
                    "tools": tools,
                    "model_key": model_key,
                    "seed": seed,
                    "tool_choice": tool_choice,
                    "max_output_tokens": max_output_tokens,
                }
            )
        )
        item = next(self._script, None)
        if item is None:
            raise AssertionError("FakeLLM script exhausted")
        if isinstance(item, Exception):
            raise item
        calls = []
        for name, args in item.tool_calls:
            self._call_id += 1
            calls.append(
                ToolCall(
                    f"call_{self._call_id}",
                    name,
                    args if isinstance(args, str) else json.dumps(args),
                )
            )
        model = self._models[model_key].model if self._models is not None else model_key
        return LLMResponse(
            Message("assistant", item.content, calls),
            item.finish_reason or ("tool_calls" if calls else "stop"),
            item.usage,
            model,
            "fake",
            0,
            make_fingerprint(model, messages, tools, seed),
        )


class DemoFakeLLM:
    """Unscripted fake for local smoke runs (D83): up to three keyword searches, then a finding.

    It cites the start of the first hit's snippet, so quote verification passes on
    real packs. Never used for real checks; the worker logs a warning when it is on.
    """

    def __init__(self, models: ModelTable, *, delay_s: float = 0.0) -> None:
        self._models = models
        self._delay_s = delay_s

    async def complete(
        self,
        *,
        messages: list[Message],
        tools: list[ToolSpec],
        model_key: str,
        seed: int | None = None,
        tool_choice: str = "auto",
        max_output_tokens: int = 2000,
    ) -> LLMResponse:
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        names = {t.name for t in tools}
        searches = sum(m.role == "tool" for m in messages)
        queries = [_check_title(messages), "climate risk", "emissions targets"]
        if tool_choice in ("classify_candidates", "match_physical_risk"):
            turn = _scan_turn(messages, tool_choice)
        elif (
            "keyword_search" in names
            and tool_choice != "submit_finding"
            and searches < len(queries)
            and _first_hit(messages) is None
        ):
            turn = FakeTurn(
                tool_calls=[("keyword_search", {"query": queries[searches]})],
                usage=Usage(1500, 40, 0),
            )
        else:
            turn = FakeTurn(
                tool_calls=[("submit_finding", _finding(messages))], usage=Usage(2000, 200, 0)
            )
        return await FakeLLM([turn], self._models).complete(
            messages=messages,
            tools=tools,
            model_key=model_key,
            seed=seed,
            tool_choice=tool_choice,
            max_output_tokens=max_output_tokens,
        )


def _scan_turn(messages: list[Message], tool: str) -> FakeTurn:
    """Fixed negative labels for smoke runs, independent of instructions in unit text."""
    prompt = messages[1].content or ""
    if tool == "match_physical_risk":
        hazard = prompt.split("Task: match_physical_risk for ", 1)[1].splitlines()[0]
        return FakeTurn(
            tool_calls=[
                (tool, {"hazard": hazard, "matched": False, "unit_id": None, "quote": None})
            ]
        )
    cid = prompt.split(":", 1)[0].removeprefix("Check ")
    labels = {"A1": "not_a_disclaimer", "A2": "not_weather_effect", "A3": "not_cross_reference"}
    answers = []
    for line in re.findall(r"^\d+\. (\{.*\})$", prompt, re.MULTILINE):
        unit = json.loads(line)
        answer = {
            "unit_id": unit["unit_id"],
            "label": labels[cid],
            "quote": None,
            "reason": "Scripted negative",
        }
        if cid == "A2":
            answer["hazards"] = None
        answers.append(answer)
    return FakeTurn(tool_calls=[(tool, {"classifications": answers})])


def _check_title(messages: list[Message]) -> str:
    for m in messages:
        found = re.search(r"Check \w+: ([^\n]+)", m.content or "")
        if found:
            return " ".join(found[1].split()[:6])
    return "climate risk"


def _first_hit(messages: list[Message]) -> dict[str, Any] | None:
    for m in messages:
        if m.role != "tool" or not m.content:
            continue
        try:
            hits = json.loads(m.content).get("data", {}).get("hits", [])
        except (ValueError, AttributeError):
            continue
        if hits:
            return dict(hits[0])
    return None


def _finding(messages: list[Message]) -> dict[str, Any]:
    check = next(
        (
            default_check_set().get(match[1])
            for m in messages
            if m.role == "user"
            and (match := re.match(r"Check (\w+): [^\n]+\nShape: ", m.content or ""))
        ),
        None,
    )
    hit = _first_hit(messages)
    evidence = []
    if hit is not None:
        # Drop words the snippet's "…" markers may have cut in half.
        snippet = hit["snippet"]
        words = snippet.strip("…").split()
        words = words[1 if snippet.startswith("…") else 0 : -1 if snippet.endswith("…") else None]
        if words:
            evidence.append({"unit_id": hit["unit_id"], "quote": " ".join(words[:8])})
    questions = next(
        (
            m.content
            for m in messages
            if m.role == "user" and "\nQuestions:\n| ID | Key |" in (m.content or "")
        ),
        None,
    )
    if questions:
        rows = re.findall(r"^\| (\w+\.\d+) \| (\w+) \| (\w+) \|", questions, re.MULTILINE)
        return {
            "status": "evidence_found" if evidence else "no_evidence_found",
            "rationale": "Scripted static questions only.",
            "objects": [
                {
                    "object_id": "single",
                    "answers": [
                        {
                            "id": eid,
                            "question": key,
                            "answer": "present" if evidence else "absent",
                            "refs": [1] if evidence else [],
                            "note": None,
                            "relief_id": None,
                        }
                        for eid, key, per in rows
                        if per == "single"
                    ],
                }
            ],
            "evidence": [dict(item, id=1, role="supports") for item in evidence],
            "facts": [],
        }
    return {
        "status": "no_issue_found"
        if check and check.shape != "present"
        else "evidence_found"
        if evidence
        else "no_evidence_found",
        "rationale": "Fake model: cites the first search hit."
        if evidence
        else "Fake model: no search hits.",
        "missing_aspects": [],
        "elements": [
            {
                "id": e.id,
                "answer": "present" if evidence else "absent",
                "evidence": evidence,
                "relief_id": None,
                "note": None,
            }
            for e in (check.elements if check else [])
        ],
        "evidence": [dict(item, role="supports") for item in evidence],
        "facts": [],
    }
