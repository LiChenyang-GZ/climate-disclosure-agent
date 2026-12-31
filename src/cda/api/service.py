"""Framework-free services shared by REST and MCP."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationInfo, field_validator
from sqlalchemy import func, insert, select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import Select

from cda.agent.run_settings import RunSettings
from cda.agent.store import pin_rules, run_rules
from cda.api.errors import APIError, run_errors
from cda.checks.loader import default_check_set
from cda.db.models import (
    AuditLog,
    CheckSet,
    Document,
    DocumentPart,
    Evidence,
    Fact,
    Finding,
    FindingElement,
    Inconsistency,
    LLMCall,
    Pack,
    Review,
    Run,
    RunEvent,
    Team,
    TeamMember,
    Unit,
    User,
)
from cda.llm.cost import ModelTable
from cda.methods.scan import run_prompt_sha256
from cda.tools.permissions import visible_pack_clause


@dataclass
class IndexState:
    indexing: set[UUID] = field(default_factory=set)
    index_errors: dict[UUID, str] = field(default_factory=dict)
    document_states: dict[UUID, str] = field(default_factory=dict)


async def load_actor(conn: AsyncConnection, handle: str | None) -> dict[str, Any]:
    if handle not in ("sarah", "alex"):
        raise APIError(401, "unauthorized", "Select a demo user")
    user = (await conn.execute(select(User).where(User.handle == handle))).mappings().first()
    if user is None:
        raise APIError(401, "unauthorized", "Select a demo user")
    return dict(user)


def lead(actor: dict[str, Any]) -> None:
    if actor["role"] != "lead":
        raise APIError(403, "forbidden", "Lead role required")


def visible[*Ts](stmt: Select[*Ts], user_id: UUID) -> Select[*Ts]:
    return stmt.join(TeamMember, visible_pack_clause(user_id))


async def visible_pack(conn: AsyncConnection, actor: dict[str, Any], pid: UUID) -> dict[str, Any]:
    row = (
        (await conn.execute(visible(select(Pack), actor["id"]).where(Pack.id == pid)))
        .mappings()
        .first()
    )
    if row is None:
        raise APIError(404, "not_found", "Resource not found")
    return dict(row)


async def visible_run(
    conn: AsyncConnection, actor: dict[str, Any], rid: UUID, *, lock: bool = False
) -> dict[str, Any]:
    stmt = visible(select(Run).join(Pack, Pack.id == Run.pack_id), actor["id"]).where(Run.id == rid)
    if lock:
        stmt = stmt.with_for_update(of=Run)
    row = (await conn.execute(stmt)).mappings().first()
    if row is None:
        raise APIError(404, "not_found", "Resource not found")
    return run_errors(dict(row))


async def visible_finding(
    conn: AsyncConnection, actor: dict[str, Any], fid: UUID, *, lock: bool = False
) -> dict[str, Any]:
    stmt = visible(
        select(Finding).join(Run, Run.id == Finding.run_id).join(Pack, Pack.id == Run.pack_id),
        actor["id"],
    ).where(Finding.id == fid)
    if lock:
        stmt = stmt.with_for_update(of=Finding)
    row = (await conn.execute(stmt)).mappings().first()
    if row is None:
        raise APIError(404, "not_found", "Resource not found")
    return {k: v for k, v in row.items() if k != "raw_answers"}


async def audit(
    conn: AsyncConnection, actor: dict[str, Any], action: str, target: object, **detail: Any
) -> None:
    await conn.execute(
        insert(AuditLog).values(
            actor=actor["handle"], action=action, target=str(target), detail=detail
        )
    )


class RunInput(BaseModel):
    pack_id: UUID
    method: Literal["A", "B", "C", "S"]
    model_key: str
    budget_usd: Decimal = Field(
        default=Decimal("2.0"), gt=0, le=10, decimal_places=6, allow_inf_nan=False
    )
    # D83: a subset of the check set; None runs every check.
    check_ids: list[str] | None = Field(default=None, validate_default=True)

    @field_validator("check_ids")
    @classmethod
    def known_checks(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        if info.data.get("method") == "S":
            allowed = set(default_check_set().scan_ids())
            if not value or not set(value) <= allowed:
                raise APIError(
                    422, "method_not_supported", "Select only absent or every checks for method S"
                )
        if value is None:
            return None
        known = [c.id for c in default_check_set().checks]
        if not value or len(set(value)) != len(value) or not set(value) <= set(known):
            raise ValueError("check_ids must be distinct ids from the check set")
        # Check-set order, so equal selections compare equal for idempotency.
        return [c for c in known if c in value]


ACTIVE_RUN = ("queued", "running")


async def active_run(conn: AsyncConnection, actor: dict[str, Any], pid: UUID) -> UUID | None:
    return (
        await conn.execute(
            visible(select(Run.id).join(Pack, Pack.id == Run.pack_id), actor["id"])
            .where(Run.pack_id == pid, Run.status.in_(ACTIVE_RUN))
            .order_by(Run.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def document_info(
    index_state: IndexState, conn: AsyncConnection, row: dict[str, Any], actor: dict[str, Any]
) -> dict[str, Any]:
    did = row["id"]
    parts = (
        (
            await conn.execute(
                visible(
                    select(DocumentPart)
                    .join(Document, Document.id == DocumentPart.document_id)
                    .join(Pack, Pack.id == Document.pack_id),
                    actor["id"],
                )
                .where(Document.id == did, Document.deleted_at.is_(None))
                .order_by(DocumentPart.first_pdf_page)
            )
        )
        .mappings()
        .all()
    )
    missing = (
        await conn.execute(
            visible(
                select(func.count())
                .select_from(Unit)
                .join(Document, Document.id == Unit.document_id)
                .join(Pack, Pack.id == Document.pack_id),
                actor["id"],
            ).where(
                Document.id == did,
                Document.deleted_at.is_(None),
                Unit.kind.in_(["paragraph", "table_row"]),
                Unit.embedding.is_(None),
            )
        )
    ).scalar_one()
    count = (
        await conn.execute(
            visible(
                select(func.count())
                .select_from(Unit)
                .join(Document, Document.id == Unit.document_id)
                .join(Pack, Pack.id == Document.pack_id),
                actor["id"],
            ).where(
                Document.id == did, Document.deleted_at.is_(None), Unit.context_header.is_not(None)
            )
        )
    ).scalar_one()
    units = (
        await conn.execute(
            visible(
                select(func.count())
                .select_from(Unit)
                .join(Document, Document.id == Unit.document_id)
                .join(Pack, Pack.id == Document.pack_id),
                actor["id"],
            ).where(Document.id == did, Unit.kind.in_(["paragraph", "table_row"]))
        )
    ).scalar_one()
    with_text = set(
        (
            await conn.execute(
                visible(
                    select(Unit.pdf_page)
                    .distinct()
                    .join(Document, Document.id == Unit.document_id)
                    .join(Pack, Pack.id == Document.pack_id),
                    actor["id"],
                ).where(Document.id == did, Unit.kind.in_(["paragraph", "table_row"]))
            )
        ).scalars()
    )
    state = index_state.document_states.get(did)
    if row["pack_id"] in index_state.indexing:
        status = "indexing"
    elif did in index_state.index_errors:
        status = "failed"
    elif not missing and (count or state == "done"):
        status = "done"
    else:
        status = "pending"
    return {
        **row,
        "parts": [dict(p) for p in parts],
        "index_status": status,
        "unit_count": units,
        # D92: pages (sections / sheets for Office files) with no paragraph or table row.
        "pages_without_text": pages_without_text(row["page_count"], with_text),
    }


async def unreadable_pages(
    conn: AsyncConnection, actor: dict[str, Any], pack_id: UUID
) -> list[dict[str, Any]]:
    """D92: per live document of a pack, the pages with no readable text (for exports)."""
    docs = (
        await conn.execute(
            visible(
                select(Document.id, Document.filename, Document.page_count).join(
                    Pack, Pack.id == Document.pack_id
                ),
                actor["id"],
            )
            .where(Document.pack_id == pack_id, Document.deleted_at.is_(None))
            .order_by(Document.filename, Document.id)
        )
    ).all()
    pages: dict[UUID, set[int]] = {d.id: set() for d in docs}
    if docs:
        for did, page in (
            await conn.execute(
                select(Unit.document_id, Unit.pdf_page)
                .distinct()
                .where(
                    Unit.document_id.in_(list(pages)),
                    Unit.kind.in_(["paragraph", "table_row"]),
                )
            )
        ).all():
            pages[did].add(page)
    return [
        {
            "document": d.filename,
            "pages_without_text": pages_without_text(d.page_count, pages[d.id]),
        }
        for d in docs
    ]


def pages_without_text(page_count: int, with_text: set[int]) -> list[int]:
    return [page for page in range(1, page_count + 1) if page not in with_text]


def page_ranges(pages: list[int]) -> str:
    """Compact page list for people: [3, 7, 12, 13, 14] -> "3, 7, 12–14"."""
    spans: list[list[int]] = []
    for page in sorted(pages):
        if spans and page == spans[-1][1] + 1:
            spans[-1][1] = page
        else:
            spans.append([page, page])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in spans)


def pack_status(index_statuses: list[str]) -> str:
    """Pack status shown in the UI, derived from its documents' index states."""
    if not index_statuses:
        return "empty"
    if "indexing" in index_statuses:
        return "parsing"
    if all(s == "done" for s in index_statuses):
        return "parsed"
    if all(s in ("done", "failed") for s in index_statuses):
        return "parse_failed" if "done" not in index_statuses else "parsed_with_issues"
    return "uploaded"


async def pack_documents(
    index_state: IndexState, conn: AsyncConnection, actor: dict[str, Any], pid: UUID
) -> list[dict[str, Any]]:
    docs = (
        (
            await conn.execute(
                visible(select(Document).join(Pack, Pack.id == Document.pack_id), actor["id"])
                .where(Document.pack_id == pid, Document.deleted_at.is_(None))
                .order_by(Document.filename, Document.id)
            )
        )
        .mappings()
        .all()
    )
    return [await document_info(index_state, conn, dict(d), actor) for d in docs]


async def list_packs(
    conn: AsyncConnection, actor: dict[str, Any], index_state: IndexState | None = None
) -> list[dict[str, Any]]:
    count = (
        select(func.count())
        .select_from(Document)
        .where(Document.pack_id == Pack.id, Document.deleted_at.is_(None))
        .correlate(Pack)
        .scalar_subquery()
    )
    rows = (
        (
            await conn.execute(
                visible(
                    select(Pack, count.label("document_count"), Team.name.label("team_name")).join(
                        Team, Team.id == Pack.team_id
                    ),
                    actor["id"],
                ).order_by(Pack.created_at, Pack.id)
            )
        )
        .mappings()
        .all()
    )
    latest = (
        select(Run.id, Run.pack_id, Run.status, Run.created_at)
        .ext(distinct_on(Run.pack_id))
        .where(Run.pack_id.in_([r["id"] for r in rows]))
        .order_by(Run.pack_id, Run.created_at.desc(), Run.id.desc())
        .subquery()
    )
    runs = {r["pack_id"]: dict(r) for r in (await conn.execute(select(latest))).mappings()}
    counts: dict[UUID, dict[str, int]] = {}
    for rid, status, n in await conn.execute(
        select(Finding.run_id, Finding.status, func.count())
        .where(Finding.run_id.in_([r["id"] for r in runs.values()]))
        .group_by(Finding.run_id, Finding.status)
    ):
        counts.setdefault(rid, {})[status] = n
    result = []
    for r in rows:
        run = runs.get(r["id"])
        summary = None
        if run is not None:
            summary = {
                "id": run["id"],
                "status": run["status"],
                "created_at": run["created_at"],
                "counts": counts.get(run["id"], {}),
            }
        row = {**r, "latest_run": summary}
        if index_state is not None:
            docs = await pack_documents(index_state, conn, actor, r["id"])
            row["status"] = pack_status([d["index_status"] for d in docs])
        result.append(row)
    return result


async def list_teams(
    conn: AsyncConnection, actor: dict[str, Any], team_id: UUID | None = None
) -> list[dict[str, Any]]:
    mine = select(TeamMember.team_id).where(TeamMember.user_id == actor["id"])
    if team_id is not None:
        mine = mine.where(TeamMember.team_id == team_id)
    rows = (
        await conn.execute(
            select(Team.id, Team.name, User.handle, User.display_name)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .join(User, User.id == TeamMember.user_id)
            .where(Team.id.in_(mine))
            .order_by(Team.name, User.role.desc(), User.handle)
        )
    ).all()
    teams: dict[UUID, dict[str, Any]] = {}
    for tid, name, handle, display_name in rows:
        team = teams.setdefault(tid, {"id": tid, "name": name, "members": []})
        team["members"].append({"handle": handle, "display_name": display_name})
    return list(teams.values())


async def wake(conn: AsyncConnection) -> None:
    await conn.execute(text("SELECT pg_notify('cda_runs', '')"))


async def create_run(
    conn: AsyncConnection,
    actor: dict[str, Any],
    body: RunInput,
    idempotency_key: str | None,
    index_state: IndexState,
    **audit_detail: Any,
) -> tuple[dict[str, Any], bool]:
    if idempotency_key is None or not 1 <= len(idempotency_key) <= 200:
        raise APIError(
            400, "invalid_idempotency_key", "Idempotency-Key is required (1-200 characters)"
        )
    if body.model_key not in ModelTable.load().root:
        raise APIError(422, "invalid_model", "Unknown model key")
    await visible_pack(conn, actor, body.pack_id)
    # Serialize equal keys before checking, so concurrent retries cannot race the unique index.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": idempotency_key}
    )
    old = (
        (
            await conn.execute(
                visible(select(Run).join(Pack, Pack.id == Run.pack_id), actor["id"]).where(
                    Run.idempotency_key == idempotency_key
                )
            )
        )
        .mappings()
        .first()
    )
    if old:
        if any(old[k] != value for k, value in body.model_dump().items()):
            raise APIError(409, "idempotency_conflict", "Key already used with a different request")
        return run_errors(dict(old)), False
    await conn.execute(
        visible(select(Pack.id), actor["id"])
        .where(Pack.id == body.pack_id)
        .with_for_update(of=Pack)
    )
    docs = (
        (
            await conn.execute(
                visible(
                    select(Document).join(Pack, Pack.id == Document.pack_id), actor["id"]
                ).where(Document.pack_id == body.pack_id, Document.deleted_at.is_(None))
            )
        )
        .mappings()
        .all()
    )
    running = await active_run(conn, actor, body.pack_id)
    if running is not None:
        raise APIError(
            409, "run_active", "A check is already running on this pack", run_id=str(running)
        )
    # D83: documents whose index failed are skipped and recorded; others must be indexed.
    statuses = [
        (d, (await document_info(index_state, conn, dict(d), actor))["index_status"]) for d in docs
    ]
    if not any(s == "done" for _, s in statuses) or any(
        s not in ("done", "failed") for _, s in statuses
    ):
        raise APIError(409, "pack_not_indexed", "Index every document before starting a run")
    skipped = [
        {"id": str(d["id"]), "filename": d["filename"]} for d, s in statuses if s == "failed"
    ]
    checks = default_check_set()
    await conn.execute(
        pg_insert(CheckSet)
        .values(
            version=checks.version,
            yaml_sha256=checks.sha256,
            snapshot=checks.model_dump(mode="json"),
        )
        .on_conflict_do_nothing(index_elements=["version"])
    )
    if not await pin_rules(conn, checks):
        raise APIError(
            409, "check_set_changed", "This check set version already has different rules"
        )
    row = (
        (
            await conn.execute(
                pg_insert(Run)
                .values(
                    **body.model_dump(),
                    skipped_documents=skipped,
                    status="queued",
                    check_set_version=checks.version,
                    prompt_sha256=run_prompt_sha256(body.method, checks),
                    created_by=actor["id"],
                    idempotency_key=idempotency_key,
                    # D87: a queued run already says what it will run with.
                    settings=RunSettings.defaults().model_dump(mode="json"),
                )
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
                .returning(Run)
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise APIError(409, "idempotency_conflict", "Idempotency key unavailable")
    await audit(conn, actor, "create_run", row["id"], **audit_detail)
    await wake(conn)
    return dict(row), True


# Rough tokens per check (input, output) for the New check estimate. Agent methods: a
# few searches up to the 300k token cap (D79); one QBE luna run cost about $0.28 for
# 15 checks. Method B is one call over 20 retrieved units.
_ESTIMATE_TOKENS = {
    "A": ((40_000, 1_500), (300_000, 10_000)),
    "B": ((8_000, 800), (20_000, 2_000)),
    "C": ((40_000, 1_500), (300_000, 10_000)),
    "S": ((8_000, 800), (400_000, 40_000)),
}


def run_options() -> dict[str, Any]:
    models = ModelTable.load().root
    estimates: dict[str, dict[str, list[float]]] = {}
    for method, bounds in _ESTIMATE_TOKENS.items():
        estimates[method] = {
            key: [
                round((tin * float(m.input) + tout * float(m.output)) / 1_000_000, 4)
                for tin, tout in bounds
            ]
            for key, m in models.items()
        }
    return {
        "checks": [{"id": c.id, "title": c.title} for c in default_check_set().checks],
        "models": [{"key": key, "model": m.model} for key, m in models.items()],
        "methods": list(_ESTIMATE_TOKENS),
        "estimate_per_check_usd": estimates,
        "max_budget_usd": 10,
    }


async def get_run(conn: AsyncConnection, actor: dict[str, Any], rid: UUID) -> dict[str, Any]:
    row = await visible_run(conn, actor, rid)
    counts = (
        (
            await conn.execute(
                visible(
                    select(Finding.status, func.count().label("count"))
                    .join(Run, Run.id == Finding.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                )
                .where(Run.id == rid)
                .group_by(Finding.status)
            )
        )
        .mappings()
        .all()
    )
    totals = (
        (
            await conn.execute(
                visible(
                    select(
                        func.coalesce(func.sum(LLMCall.tokens_in), 0).label("tokens_in"),
                        func.coalesce(func.sum(LLMCall.tokens_out), 0).label("tokens_out"),
                        func.coalesce(func.sum(LLMCall.latency_ms), 0).label("latency_ms"),
                    )
                    .join(Run, Run.id == LLMCall.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                ).where(Run.id == rid)
            )
        )
        .mappings()
        .one()
    )
    creator = (
        (
            await conn.execute(
                select(User.handle, User.display_name).where(User.id == row["created_by"])
            )
        )
        .mappings()
        .first()
    )
    model = ModelTable.load().root.get(row["model_key"])
    return {
        **row,
        **dict(totals),
        "counts": {c["status"]: c["count"] for c in counts},
        "timings": {"started_at": row["started_at"], "finished_at": row["finished_at"]},
        # U4: report header facts.
        "created_by_handle": creator["handle"] if creator else None,
        "created_by_name": creator["display_name"] if creator else None,
        "model": model.model if model else None,
    }


async def finding_rows(
    conn: AsyncConnection, actor: dict[str, Any], rid: UUID
) -> list[dict[str, Any]]:
    run = await visible_run(conn, actor, rid)
    evidence_count = (
        select(func.count())
        .select_from(Evidence)
        .where(
            Evidence.finding_id == Finding.id,
            Finding.raw_answers.is_(None) | Evidence.verified,
        )
        .correlate(Finding)
        .scalar_subquery()
    )
    applicable = FindingElement.required & (FindingElement.answer != "not_applicable")
    met = FindingElement.answer.in_(("present", "relief"))
    # Count each ID once. No applicable questions excludes the ID from the denominator.
    per_id = (
        select(
            FindingElement.finding_id,
            func.bool_or(applicable).label("applicable"),
            func.bool_and(~applicable | met).label("met"),
        )
        .join(Finding, Finding.id == FindingElement.finding_id)
        .where(Finding.run_id == rid)
        .group_by(FindingElement.finding_id, FindingElement.element_id)
        .subquery()
    )
    counts = (
        select(
            per_id.c.finding_id,
            func.count().filter(per_id.c.applicable & per_id.c.met).label("elements_met"),
            func.count().filter(per_id.c.applicable).label("elements_required"),
        )
        .group_by(per_id.c.finding_id)
        .subquery()
    )
    reviewed = select(Review.id).where(Review.finding_id == Finding.id).correlate(Finding).exists()
    rows = (
        (
            await conn.execute(
                visible(
                    select(
                        Finding,
                        evidence_count.label("evidence_count"),
                        reviewed.label("reviewed"),
                        counts.c.elements_met,
                        counts.c.elements_required,
                    )
                    .outerjoin(counts, counts.c.finding_id == Finding.id)
                    .join(Run, Run.id == Finding.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                ).where(Run.id == rid)
            )
        )
        .mappings()
        .all()
    )
    by_check = {row["check_id"]: dict(row) for row in rows}
    result: list[dict[str, Any]] = []
    rules = await run_rules(conn, rid)
    catalogue = {c.id: c for c in rules.checks} if rules else {}
    selected = run["check_ids"]
    ids = list(catalogue) or selected or sorted(by_check)
    for cid in ids:
        if selected and cid not in selected:
            continue
        check = catalogue.get(cid)
        title = check.title if check else cid
        source = check.source.standard if check else ""
        row = by_check.get(cid)
        if row is None:
            result.append(
                {
                    "id": None,
                    "check_id": cid,
                    "title": title,
                    "source": source,
                    "review_reasons": [],
                    "status": "not_checked",
                    "confidence": None,
                    "needs_review_reason": None,
                    "proposed_status": None,
                    "relief_applied": False,
                    "evidence_count": 0,
                    "elements_met": None,
                    "elements_required": None,
                    "review_state": "none",
                    "version": None,
                }
            )
        else:
            row.pop("raw_answers")
            row["title"] = title
            row["source"] = source
            row["review_state"] = "reviewed" if row.pop("reviewed") else "none"
            result.append(row)
    return result


async def finding_detail(conn: AsyncConnection, actor: dict[str, Any], fid: UUID) -> dict[str, Any]:
    row = await visible_finding(conn, actor, fid)
    evidence = (
        (
            await conn.execute(
                visible(
                    select(
                        Evidence,
                        Document.filename,
                        Document.id.label("document_id"),
                        Document.kind.label("document_kind"),
                        Unit.pdf_page,
                        Unit.printed_page,
                        Pack.id.label("pack_id"),
                        DocumentPart.kind.label("part_kind"),
                        DocumentPart.label.label("part_label"),
                    )
                    .join(Finding, Finding.id == Evidence.finding_id)
                    .join(Run, Run.id == Finding.run_id)
                    .join(Unit, Unit.id == Evidence.unit_id)
                    .join(Document, Document.id == Unit.document_id)
                    .join(Pack, Pack.id == Document.pack_id)
                    .outerjoin(
                        DocumentPart,
                        (DocumentPart.document_id == Document.id)
                        & (DocumentPart.first_pdf_page <= Unit.pdf_page)
                        & (DocumentPart.last_pdf_page >= Unit.pdf_page),
                    ),
                    actor["id"],
                )
                .where(
                    Finding.id == fid,
                    Document.pack_id == Run.pack_id,
                    Document.deleted_at.is_(None),
                )
                .order_by(Unit.seq, Evidence.id)
            )
        )
        .mappings()
        .all()
    )
    cards = []
    for e in evidence:
        card = dict(e)
        card["part_kind"] = card["part_kind"] or card.pop("document_kind")
        card["link"] = (
            f"/packs/{card['pack_id']}/documents/{card['document_id']}/file#page={card['pdf_page']}"
        )
        cards.append(card)
    stored = (
        (
            await conn.execute(
                select(FindingElement, Finding.raw_answers.is_not(None).label("question_format"))
                .join(Finding, Finding.id == FindingElement.finding_id)
                .where(FindingElement.finding_id == fid)
                .order_by(
                    FindingElement.element_id, FindingElement.question_key, FindingElement.object_id
                )
            )
        )
        .mappings()
        .all()
    )
    groups: dict[str, dict[str, Any]] = {}
    if stored:
        rules = await run_rules(conn, row["run_id"])
        specs = {e.id: e for e in rules.get(row["check_id"]).elements} if rules else {}
        for item in stored:
            eid = item["element_id"]
            spec = specs.get(eid)
            group = groups.setdefault(
                eid,
                {
                    "id": eid,
                    "text": spec.text if spec else eid,
                    "required": item["required"],
                    "precondition": spec.precondition if spec else None,
                },
            )
            answer = {k: item[k] for k in ("answer", "relief_id", "note")}
            answer["evidence"] = [
                card
                for card in cards
                if card["finding_element_id"] == item["id"]
                or (
                    not item["question_format"]
                    and card["finding_element_id"] is None
                    and card["element_id"] == eid
                )
            ]
            if item["question_format"]:
                q = item["question_key"]
                texts = (
                    {question.key: question.text for question in spec.questions or ()}
                    if spec
                    else {}
                )
                group.setdefault("questions", []).append(
                    {
                        "question_key": q,
                        "text": texts.get(q, q),
                        "object_id": item["object_id"],
                        **answer,
                    }
                )
            else:
                group.update(answer)
        for eid, group in groups.items():
            spec = specs.get(eid)
            if "questions" in group and spec and spec.questions:
                order = {q.key: i for i, q in enumerate(spec.questions)}
                group["questions"].sort(
                    key=lambda item: order.get(item["question_key"], len(order))
                )
    if stored and stored[0]["question_format"]:
        # Rejected quotations remain visible only under the question that cited them.
        cards = [card for card in cards if card["verified"]]
    facts = (
        (
            await conn.execute(
                visible(
                    select(Fact)
                    .join(Finding, Finding.id == Fact.finding_id)
                    .join(Run, Run.id == Finding.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                ).where(Finding.id == fid)
            )
        )
        .mappings()
        .all()
    )
    inconsistencies = (
        (
            await conn.execute(
                visible(
                    select(Inconsistency)
                    .join(Run, Run.id == Inconsistency.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                ).where(Inconsistency.run_id == row["run_id"])
            )
        )
        .mappings()
        .all()
    )
    # Compare can reference another finding in its structured detail (T3/T4/T6).
    related = [
        dict(i)
        for i in inconsistencies
        if i["finding_id"] == fid or str(fid) in _references(i["detail"])
    ]
    reviews = (
        (
            await conn.execute(
                visible(
                    select(Review)
                    .join(Finding, Finding.id == Review.finding_id)
                    .join(Run, Run.id == Finding.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                )
                .where(Finding.id == fid)
                .order_by(Review.created_at, Review.id)
            )
        )
        .mappings()
        .all()
    )
    calls = (
        (
            await conn.execute(
                visible(
                    select(LLMCall)
                    .join(Run, Run.id == LLMCall.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                )
                .where(LLMCall.run_id == row["run_id"], LLMCall.check_id == row["check_id"])
                .order_by(LLMCall.step, LLMCall.created_at)
            )
        )
        .mappings()
        .all()
    )
    events = (
        (
            await conn.execute(
                visible(
                    select(RunEvent)
                    .join(Run, Run.id == RunEvent.run_id)
                    .join(Pack, Pack.id == Run.pack_id),
                    actor["id"],
                )
                .where(
                    RunEvent.run_id == row["run_id"],
                    RunEvent.check_id == row["check_id"],
                    RunEvent.type == "tool_called",
                )
                .order_by(RunEvent.id)
            )
        )
        .mappings()
        .all()
    )
    return {
        **row,
        "evidence": cards,
        "elements": list(groups.values()),
        "facts": [dict(f) for f in facts],
        "inconsistencies": related,
        "reviews": [
            {**dict(r), "decision": "accept" if r["decision"] == "confirm" else "change"}
            for r in reviews
        ],
        # D89: the stored model response is for replay only; the trace keeps accounting fields.
        "trace": {
            "llm_calls": [{k: v for k, v in c.items() if k != "response"} for c in calls],
            "tool_called": [dict(e) for e in events],
        },
    }


def _references(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [ref for v in value.values() for ref in _references(v)]
    if isinstance(value, list):
        return [ref for v in value for ref in _references(v)]
    return [str(value)]
