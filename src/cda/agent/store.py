"""Store a finding and its children atomically in a savepoint."""

from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cda.agent.state import WorkerResult
from cda.checks.loader import default_check_set
from cda.checks.models import CheckSet
from cda.db.models import CheckSet as StoredRules
from cda.db.models import Evidence, Fact, Finding, FindingElement, Run


async def pin_rules(conn: AsyncConnection, checks: CheckSet) -> bool:
    """Fill a missing snapshot only from the exact registered file. Never replace one."""
    snapshot = checks.model_dump(mode="json")
    match = (StoredRules.version == checks.version) & (StoredRules.yaml_sha256 == checks.sha256)
    await conn.execute(
        update(StoredRules).where(match, StoredRules.snapshot.is_(None)).values(snapshot=snapshot)
    )
    return bool(
        await conn.scalar(
            select(StoredRules.version).where(match, StoredRules.snapshot == snapshot)
        )
    )


async def run_rules(conn: AsyncConnection, run_id: UUID) -> CheckSet | None:
    row = (
        (
            await conn.execute(
                select(StoredRules)
                .join(Run, Run.check_set_version == StoredRules.version)
                .where(Run.id == run_id)
            )
        )
        .mappings()
        .one()
    )
    # Pre-migration runs pinned the source bytes. Recover only an exact match,
    # without creating or replacing a snapshot during a read-only request.
    if row.snapshot is None:
        checks = default_check_set()
    else:
        try:
            checks = CheckSet.model_validate(row.snapshot)
        except ValidationError:
            return None
    if checks.version != row.version or checks.sha256 != row.yaml_sha256:
        return None
    return checks


async def store_finding(conn: AsyncConnection, run_id: UUID, result: WorkerResult) -> UUID:
    async with conn.begin_nested():
        fid: UUID = (
            await conn.execute(
                insert(Finding)
                .values(
                    run_id=run_id,
                    check_id=result.check_id,
                    status=result.status,
                    confidence=result.confidence,
                    rationale=result.rationale,
                    missing_aspects=result.missing_aspects,
                    relief_applied=result.relief_applied,
                    needs_review_reason=result.needs_review_reason,
                    review_reasons=result.review_reasons,
                    raw_answers=result.raw_answers,
                    proposed_status=result.proposed_status,
                    steps=result.steps,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cost_usd=result.cost_usd,
                )
                .returning(Finding.id)
            )
        ).scalar_one()
        answers = [(uuid4(), e) for e in result.elements]
        if answers:
            await conn.execute(
                insert(FindingElement),
                [
                    {
                        "finding_id": fid,
                        "id": answer_id,
                        "element_id": e.id,
                        "question_key": e.question_key,
                        "object_id": e.object_id,
                        "required": e.required,
                        "answer": e.answer,
                        "relief_id": e.relief_id,
                        "note": e.note,
                    }
                    for answer_id, e in answers
                ],
            )
        quotes = [(None, None, e) for e in result.evidence] + [
            (answer_id, element.id, e)
            for answer_id, element in answers
            for e in (*element.evidence, *element.rejected_evidence)
        ]
        rows = [
            {
                "finding_id": fid,
                "unit_id": e.unit_id,
                "quote": e.quote,
                "role": e.role,
                "verified": e.ok,
                "element_id": element_id,
                "finding_element_id": answer_id,
            }
            for answer_id, element_id, e in quotes
            if e.reason != "unit_not_found"
        ]
        if rows:
            await conn.execute(insert(Evidence), rows)
        visible_ids = {row["unit_id"] for row in rows}
        for f in result.facts:
            if UUID(f.unit_id) in visible_ids:
                await conn.execute(
                    insert(Fact).values(
                        finding_id=fid,
                        unit_id=UUID(f.unit_id),
                        name=f.name,
                        value_num=f.value,
                        unit=f.unit or "",
                        scope=f.scope or "",
                        year=f.year,
                        raw=f.raw,
                    )
                )
        return fid
