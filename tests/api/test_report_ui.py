"""U4: what the report page needs from the API, and the export notice and disclaimer."""

import csv
import io
from uuid import UUID

from sqlalchemy import insert, update
from test_api import finding, indexed, run

from cda.api.export import DISCLAIMER
from cda.db.models import Finding, Review, Run, User


async def test_run_has_header_facts(api):
    rid = (await run(api))["id"]
    body = (await api[0].get(f"/runs/{rid}")).json()
    assert body["created_by_handle"] == "sarah"
    assert body["created_by_name"] == "Sarah Chen"
    assert body["model"] == "gpt-6-luna"


async def test_findings_carry_source(api):
    rid = (await run(api))["id"]
    rows = {r["check_id"]: r for r in (await api[0].get(f"/runs/{rid}/findings")).json()}
    assert rows["G1"]["source"] == "AASB S2"
    assert rows["A1"]["source"] == "ASIC 2026 early observations and REP 839"
    assert rows["A3"]["source"] == "ASIC RG 280"


async def test_subset_run_lists_only_its_checks(api):
    pid = await indexed(api)
    response = await api[0].post(
        "/runs",
        json={"pack_id": pid, "method": "A", "model_key": "luna", "check_ids": ["S1", "G1"]},
        headers={"Idempotency-Key": "subset-report"},
    )
    assert response.status_code == 201, response.text
    rid = response.json()["id"]
    await finding(api, rid)  # G1
    rows = (await api[0].get(f"/runs/{rid}/findings")).json()
    assert [(r["check_id"], r["status"]) for r in rows] == [
        ("G1", "needs_review"),
        ("S1", "not_checked"),
    ]
    data = (await api[0].get(f"/runs/{rid}/export", params={"format": "json"})).json()
    assert [r["check_id"] for r in data["findings"]] == ["G1", "S1"]


async def exports(api, rid):
    md = (await api[0].get(f"/runs/{rid}/export", params={"format": "md"})).text
    data = (await api[0].get(f"/runs/{rid}/export", params={"format": "json"})).json()
    text = (await api[0].get(f"/runs/{rid}/export", params={"format": "csv"})).text
    return md, data, list(csv.reader(io.StringIO(text)))


async def test_draft_export_notice_and_disclaimer(api):
    rid = (await run(api))["id"]
    await finding(api, rid)  # G1 needs review, not reviewed yet
    md, data, rows = await exports(api, rid)
    assert md.startswith("DRAFT · 1 item awaiting review\n\n# Climate disclosure")
    assert f"_{DISCLAIMER}_\n" in md
    assert data["header"]["notice"] == "DRAFT · 1 item awaiting review"
    assert data["header"]["awaiting_review"] == 1
    assert data["header"]["disclaimer"] == DISCLAIMER
    assert rows[0] == ["field", "value"]
    assert rows[1] == ["notice", "DRAFT · 1 item awaiting review"]
    assert rows[2] == ["disclaimer", DISCLAIMER]


async def test_reviewed_finding_no_longer_awaits_review(api):
    rid = (await run(api))["id"]
    fid = await finding(api, rid)
    async with api[1].begin() as conn:
        sarah = (await conn.execute(User.__table__.select().where(User.handle == "sarah"))).first()
        assert sarah is not None
        await conn.execute(
            insert(Review).values(
                finding_id=fid, reviewer_id=sarah.id, decision="confirm", note="Looked at it."
            )
        )
    md, data, _ = await exports(api, rid)
    assert md.startswith("DRAFT\n\n# Climate disclosure")
    assert data["header"]["notice"] == "DRAFT"
    assert data["header"]["awaiting_review"] == 0


async def test_two_items_plural(api):
    rid = (await run(api))["id"]
    await finding(api, rid)
    async with api[1].begin() as conn:
        await conn.execute(
            insert(Finding).values(
                run_id=UUID(rid),
                check_id="G2",
                status="needs_review",
                rationale="x",
                steps=0,
                cost_usd=0,
            )
        )
    md, _, _ = await exports(api, rid)
    assert md.startswith("DRAFT · 2 items awaiting review\n")


async def test_final_export_has_disclaimer_but_no_notice(api):
    rid = (await run(api))["id"]
    await finding(api, rid)
    async with api[1].begin() as conn:
        await conn.execute(update(Run).where(Run.id == UUID(rid)).values(status="final"))
    md, data, rows = await exports(api, rid)
    assert md.startswith("# Climate disclosure")
    assert f"_{DISCLAIMER}_\n" in md
    assert data["header"]["notice"] is None
    assert data["header"]["disclaimer"] == DISCLAIMER
    assert rows[1] == ["disclaimer", DISCLAIMER]
    assert all(row[0] != "notice" for row in rows)
