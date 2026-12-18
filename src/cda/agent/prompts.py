"""Packaged, versioned prompts."""

import hashlib
import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from cda.checks.models import Check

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


def prompt_sha256(directory: Path | None = None) -> str:
    return hashlib.sha256(b"".join(_read(n, directory) for n in _NAMES)).hexdigest()


def _check_values(check: Check) -> dict[str, Any]:
    values = {
        k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
        for k, v in check.model_dump(exclude={"elements"}).items()
    }
    if not check.elements:
        values["elements"] = "Elements: none (answer the check as a whole)"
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
    return _read(_NAMES[0]).decode(), _read(_NAMES[1]).decode().format(**values)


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
    return _read("method_b_system.md").decode(), _read("method_b_check.md").decode().format(
        **values
    )


def render_lc(check: Check, pack_text: str) -> tuple[str, str, str]:
    values = _check_values(check)
    return (
        _read("lc_system.md").decode(),
        pack_text,
        _read("lc_check.md").decode().format(**values),
    )
