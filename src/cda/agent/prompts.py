"""Packaged, versioned prompts."""

import hashlib
import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from cda.checks.models import Check, CheckSet

_NAMES = (
    "worker_system.md",
    "worker_check.md",
    "method_b_system.md",
    "method_b_check.md",
    "lc_system.md",
    "lc_check.md",
)


def _read(name: str, directory: Path | None = None) -> bytes:
    if directory is not None:
        override = directory / name
        if override.exists():
            return override.read_bytes()
    return files("cda.agent").joinpath("prompts", name).read_bytes()


def prompt_sha256(directory: Path | None = None, *, checks: CheckSet | None = None) -> str:
    digest = hashlib.sha256(b"".join(_read(n, directory) for n in _NAMES))
    if checks and any(e.questions for c in checks.checks for e in c.elements):
        digest.update(_QUESTION_SUBMISSION.encode())
    return digest.hexdigest()


_QUESTION_SUBMISSION = """## What to submit
Call submit_finding once. Answer the question table by element ID, question key and object.
Group answers in objects by object_id. Use single for static questions. For each dynamic
object use its report name with facility and period where relevant, never a list number.
Include all targets separately, including regulatory baselines. Cite each object's source.
Give each verbatim quote a unique integer id in evidence, with unit_id, quote and role.
Use supports unless recording two sides of a discrepancy. Reuse ids in refs (up to five
per answer). Cite facts only from these units and use the listed fact names.
Use present for a direct answer with evidence, absent only after adequate search, and
unclear for unreadable diagrams, missing references, uncertain scope or insufficient input.
Explain gaps and uncertainty in note. Use relief only with a listed relief_id and evidence.
Use not_applicable only with evidence that the question's condition fails. Use null for
unused note and relief_id. Give a short rationale and proposed overall status. A gap
remains a gap even when another question for the same element has supporting evidence.
"""


def _system(check: Check, template: str) -> str:
    text = _read(template).decode()
    if not check.elements or not check.elements[0].questions:
        return text
    prefix = text.split("## What to submit", 1)[0]
    if template == "lc_system.md":
        prefix = prefix.replace("The whole pack", "The supplied report text")
    return prefix + _QUESTION_SUBMISSION


def _check_values(check: Check) -> dict[str, Any]:
    values = {
        k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
        for k, v in check.model_dump(exclude={"elements"}).items()
    }
    if not check.elements:
        values["elements"] = "Elements: none (answer the check as a whole)"
    elif check.elements[0].questions:
        lines = [
            "Questions:",
            "| ID | Key | Per | Required | Condition | Reliefs | Text |",
            "|---|---|---|---|---|---|---|",
        ]
        for e in check.elements:
            for q in e.questions or ():
                lines.append(
                    f"| {e.id} | {q.key} | {q.per or 'single'} | {e.required} | "
                    f"{q.condition or 'none'} | {', '.join(q.reliefs) or 'none'} | {q.text} |"
                )
        values["elements"] = "\n".join(lines)
    else:
        lines = [
            "Elements:",
            "| ID | Required or optional | Text | Precondition | Reliefs |",
            "|---|---|---|---|---|",
        ]
        for e in check.elements:
            flag = "required" if e.required else "optional"
            reliefs = ", ".join(e.reliefs) or "none"
            lines.append(f"| {e.id} | {flag} | {e.text} | {e.precondition or 'none'} | {reliefs} |")
        values["elements"] = "\n".join(lines)
    return values


def render(check: Check, min_searches: int) -> tuple[str, str]:
    values = _check_values(check)
    values["min_searches"] = min_searches
    return _system(check, _NAMES[0]), _read(_NAMES[1]).decode().format(**values)


def render_method_b(check: Check, context: list[dict[str, Any]]) -> tuple[str, str]:
    values = _check_values(check)
    blocks = []
    for number, unit in enumerate(context, 1):
        blocks.append(
            f"{number}. unit_id: {unit['unit_id']}; filename: {unit['filename']}; "
            f"part: {unit['part_kind']} / {unit.get('part_label') or ''}; "
            f"pdf page: {unit['pdf_page']}; section path: {unit['section_path']}\n" + unit["text"]
        )
    values["context"] = "\n\n".join(blocks)
    return _system(check, "method_b_system.md"), _read("method_b_check.md").decode().format(
        **values
    )


def render_lc(check: Check, pack_text: str) -> tuple[str, str, str]:
    values = _check_values(check)
    return (
        _system(check, "lc_system.md"),
        pack_text,
        _read("lc_check.md").decode().format(**values),
    )
