"""Plain report data with context-specific export escaping."""

import csv
import io
import json
import re
from datetime import date
from typing import Any, Literal

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response

from cda.api import deps
from cda.api.deps import Actor, Conn
from cda.api.routes.findings import finding_detail, finding_rows
from cda.api.service import page_ranges, unreadable_pages
from cda.llm.cost import ModelTable

# PRD 6.6: shown on the report page and carried by every export.
DISCLAIMER = (
    "Climate Disclosure Agent locates evidence to support review. "
    "'No evidence found' is not a compliance conclusion."
)

_ESCAPE = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>])")


def markdown(value: object) -> str:
    return (
        _ESCAPE.sub(r"\\\1", str(value)).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    )


def settings_line(run: dict[str, Any]) -> str:
    """D87: what the run executed with; older runs did not record it."""
    settings = run.get("settings")
    if not settings:
        return "**Settings:** not recorded"
    line = f"**Settings:** step cap {settings['step_cap']} · token cap {settings['token_cap']:,}"
    if run["method"] == "LC":
        scope = (
            "sustainability part only" if settings["lc_scope"] == "sustainability" else "whole pack"
        )
        line += f" · LC scope: {scope}"
    return line


def status_label(status: str) -> str:
    return status.replace("_", " ").capitalize()


def status_cell(row: dict[str, Any]) -> str:
    """D88: show the model's own status when code overrode it."""
    label = status_label(row["status"])
    if row.get("proposed_status"):
        label += f" (model: {status_label(row['proposed_status'])})"
    return label


def awaiting_review(rows: list[dict[str, Any]]) -> int:
    """Findings a reviewer still has to look at: the rule that keeps a run from Final."""
    return sum(
        1
        for r in rows
        if (r["status"] == "needs_review" or r.get("review_reasons"))
        and r.get("review_state") != "reviewed"
    )


def draft_notice(final: bool, pending: int) -> str | None:
    if final:
        return None
    if pending == 0:
        return "DRAFT"
    return f"DRAFT \u00b7 {pending} item{'' if pending == 1 else 's'} awaiting review"


def csv_cell(value: object) -> str:
    value = str(value)
    return "'" + value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


async def export_response(
    conn: Conn, actor: Actor, run: dict[str, Any], format: Literal["md", "json", "csv"]
) -> Response:
    pack = await deps.visible_pack(conn, actor, run["pack_id"])
    rows = await finding_rows(conn, actor, run["id"])
    final = run["status"] == "final"
    pending = awaiting_review(rows)
    notice = draft_notice(final, pending)
    header: dict[str, Any] = {"notice": notice, "disclaimer": DISCLAIMER}
    header.update(
        {key: run[key] for key in ("method", "model_key", "prompt_sha256", "check_set_version")}
    )
    header.update(
        company=pack["company"],
        reporting_year=pack["reporting_year"],
        status="Final" if final else "Draft",
        awaiting_review=pending,
    )
    review_cells = {}
    for row in rows:
        if row["id"]:
            detail = await finding_detail(conn, actor, row["id"])
            row["elements"] = detail["elements"]
            row["evidence"] = [
                {"document": e["filename"], "pdf_page": e["pdf_page"], "quote": e["quote"]}
                for e in detail["evidence"]
            ]
            review_cells[row["check_id"]] = "; ".join(
                f"{'accepted' if r['decision'] == 'accept' else 'changed'}: {markdown(r['note'])}"
                for r in detail["reviews"]
            )
            row["review_note"] = "\n".join(r["note"] for r in detail["reviews"])
        else:
            row["evidence"], row["review_note"], row["elements"] = [], "", []
    documents = await unreadable_pages(conn, actor, run["pack_id"])
    data = jsonable_encoder({"header": header, "documents": documents, "findings": rows})
    if format == "json":
        return JSONResponse(data)
    if format == "md":
        model = ModelTable.load()[run["model_key"]].model
        content = (
            (f"{notice}\n\n" if notice else "")
            + f"# Climate disclosure evidence report \u2014 {markdown(pack['company'])} "
            f"{pack['reporting_year']}\n"
            f"**Status:** {header['status']} \u00b7 **Method:** {run['method']} \u00b7 "
            f"**Model:** {run['model_key']} ({model}) \u00b7 "
            f"**Check set:** {run['check_set_version']} \u00b7 "
            f"**Prompt:** {run['prompt_sha256'][:12]} \u00b7 **Exported:** {date.today().isoformat()}\n"
            f"{settings_line(run)}\n"
            f"_{DISCLAIMER}_\n"
            + "".join(
                # D92: say which pages could not be read at all.
                f"Pages with no readable text in {markdown(d['document'])}: "
                f"{page_ranges(d['pages_without_text'])}\n"
                for d in documents
                if d["pages_without_text"]
            )
            + "\n| Check | Title | Status | Required elements | Relief | Evidence | Review |\n"
            "|---|---|---|---|---|---|---|\n"
        )
        for row in rows:
            evidence = "; ".join(
                f'{markdown(e["document"])} p.{e["pdf_page"]}: "{markdown(e["quote"])}"'
                for e in row["evidence"]
            )
            cells = [
                markdown(row["check_id"]),
                markdown(row["title"]) if row["title"] else "\u2014",
                status_cell(row),
                f"{row['elements_met']}/{row['elements_required']}"
                if row["elements_required"] is not None
                else "",
                "Relief applied" if row["relief_applied"] else "\u2014",
                evidence or "\u2014",
                review_cells.get(row["check_id"]) or "\u2014",
            ]
            content += "| " + " | ".join(cells) + " |\n"
        for row in rows:
            if row.get("review_reasons"):
                content += f"\n**Review reasons for {row['check_id']}**\n\n"
                content += "".join(f"- {markdown(reason)}\n" for reason in row["review_reasons"])
            if not row["elements"]:
                continue
            content += (
                f"\n## Elements for {row['check_id']}\n\n| ID | Answer | Text |\n|---|---|---|\n"
            )
            for element in row["elements"]:
                for item in element.get("questions", [element]):
                    answer = item["answer"]
                    label = "Relief applied" if answer == "relief" else status_label(answer)
                    key, description = element["id"], markdown(item["text"])
                    if "questions" in element:
                        key += (
                            "/" + markdown(item["question_key"]) + "/" + markdown(item["object_id"])
                        )
                        for field in ("relief_id", "note"):
                            if item[field]:
                                description += " · " + markdown(item[field])
                        for card in item["evidence"]:
                            if not card["verified"]:
                                description += " · Unverified quote"
                            description += (
                                f" · {markdown(card['filename'])} p.{card['pdf_page']} "
                                f"“{markdown(card['quote'])}”"
                            )
                    content += f"| {key} | {label} | {description} |\n"
        return Response(
            content,
            media_type="text/markdown",
            headers={"Content-Disposition": 'attachment; filename="report.md"'},
        )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["field", "value"])
    for key, value in header.items():
        if value is None:
            continue
        writer.writerow([csv_cell(key), csv_cell(value)])
    keys = [
        "check_id",
        "title",
        "status",
        "proposed_status",
        "relief_applied",
        "evidence",
        "review_note",
        "elements_met",
        "elements_required",
        "elements",
        "review_reasons",
    ]
    writer.writerow(keys)
    for row in rows:
        row["review_reasons"] = "; ".join(row.get("review_reasons", []))
        if any("questions" in e for e in row["elements"]):
            row["elements"] = json.dumps(jsonable_encoder(row["elements"]), ensure_ascii=False)
        else:
            row["elements"] = "; ".join(f"{e['id']}={e['answer']}" for e in row["elements"])
        writer.writerow(
            [
                csv_cell(
                    json.dumps(row[key], ensure_ascii=False)
                    if key == "evidence"
                    else ""
                    if row[key] is None
                    else row[key]
                )
                for key in keys
            ]
        )
    return Response(
        output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="report.csv"'},
    )
