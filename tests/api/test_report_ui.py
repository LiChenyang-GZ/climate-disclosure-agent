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


async def test_exact_legacy_file_is_available_for_immediate_review(api):
    from cda.db.models import CheckSet

    rid = (await run(api))["id"]
    fid = await finding(api, rid)
    async with api[1].begin() as conn:
        await conn.execute(update(CheckSet).values(snapshot=None))
    rows = (await api[0].get(f"/runs/{rid}/findings")).json()
    assert len(rows) == 15 and rows[0]["title"] != "G1" and rows[0]["source"] == "AASB S2"
    response = await api[0].post(
        f"/findings/{fid}/reviews",
        json={
            "decision": "change",
            "new_status": "partial_evidence",
            "version": 1,
            "note": "Verified original report",
        },
    )
    assert response.status_code == 200 and response.json()["status"] == "partial_evidence"


async def test_legacy_element_without_matching_snapshot_is_never_relabelled(api, monkeypatch):
    from sqlalchemy import select

    from cda.checks.loader import default_check_set
    from cda.db.models import CheckSet, FindingElement

    rid = (await run(api))["id"]
    fid = await finding(api, rid)
    async with api[1].begin() as conn:
        rules = await conn.scalar(select(CheckSet.snapshot))
        assert rules["version"] and rules["checks"]
        await conn.execute(update(CheckSet).values(snapshot=None))
        await conn.execute(
            insert(FindingElement).values(
                finding_id=fid, element_id="G1.1", required=True, answer="present"
            )
        )
    changed = default_check_set().model_copy(update={"sha256": "f" * 64})
    monkeypatch.setattr("cda.agent.store.default_check_set", lambda: changed)
    detail = (await api[0].get(f"/findings/{fid}")).json()
    assert detail["elements"][0]["text"] == "G1.1"
    assert detail["elements"][0]["answer"] == "present"
    rows = (await api[0].get(f"/runs/{rid}/findings")).json()
    assert rows[0]["title"] == "G1" and not rows[0]["source"]
    response = await api[0].post(
        f"/findings/{fid}/reviews",
        json={
            "decision": "change",
            "new_status": "partial_evidence",
            "version": 1,
            "note": "Verified original report",
        },
    )
    assert response.status_code == 409 and response.json()["error"] == "check_set_unavailable"


async def test_element_detail_rows_and_exports(api):
    from sqlalchemy import select

    from cda.db.models import Evidence, FindingElement, Unit

    rid = (await run(api))["id"]
    fid = await finding(api, rid)

    async def row():
        return next(
            r for r in (await api[0].get(f"/runs/{rid}/findings")).json() if r["check_id"] == "G1"
        )

    legacy = await row()
    assert legacy["elements_met"] is legacy["elements_required"] is None
    assert (await api[0].get(f"/findings/{fid}")).json()["elements"] == []
    async with api[1].begin() as conn:
        uid = await conn.scalar(select(Unit.id).limit(1))
        for n in range(6, 0, -1):
            await conn.execute(
                insert(FindingElement).values(
                    finding_id=fid,
                    element_id=f"G1.{n}",
                    required=True,
                    answer="absent" if n == 3 else "present",
                )
            )
        await conn.execute(
            insert(Evidence).values(
                finding_id=fid,
                unit_id=uid,
                quote="oversight",
                role="supports",
                element_id="G1.2",
                verified=True,
            )
        )
    detail = (await api[0].get(f"/findings/{fid}")).json()
    assert [e["id"] for e in detail["elements"]] == [f"G1.{n}" for n in range(1, 7)]
    assert detail["elements"][1]["evidence"] == detail["evidence"]
    assert detail["evidence"][0]["element_id"] == "G1.2"
    current = await row()
    assert (current["elements_met"], current["elements_required"]) == (5, 6)
    md, data, csv_rows = await exports(api, rid)
    assert "5/6" in md and "Elements" in md and "| Absent |" in md
    assert data["findings"][0]["elements"] == detail["elements"]
    header = next(r for r in csv_rows if r[0] == "check_id")
    cells = dict(zip(header, next(r for r in csv_rows if r[0] == "G1")))
    assert (cells["elements_met"], cells["elements_required"]) == ("5", "6")
    assert cells["elements"].startswith("G1.1=present; G1.2=present; G1.3=absent")


async def test_counts_exclude_optional_and_inapplicable_elements(api):
    from cda.db.models import FindingElement

    rid = (await run(api))["id"]
    a4 = await finding(api, rid, "A4")
    m3 = await finding(api, rid, "M3")
    async with api[1].begin() as conn:
        for fid, eid, required, answer in [
            (a4, "A4.1", True, "absent"),
            (a4, "A4.2", False, "present"),
            (a4, "A4.3", False, "present"),
            (m3, "M3.1", True, "relief"),
            (m3, "M3.2", True, "present"),
            (m3, "M3.3", True, "absent"),
            (m3, "M3.4", True, "unclear"),
            (m3, "M3.5", True, "not_applicable"),
            (m3, "M3.6", True, "not_applicable"),
        ]:
            await conn.execute(
                insert(FindingElement).values(
                    finding_id=fid, element_id=eid, required=required, answer=answer
                )
            )
    rows = (await api[0].get(f"/runs/{rid}/findings")).json()
    counts = {r["check_id"]: (r["elements_met"], r["elements_required"]) for r in rows}
    assert counts["A4"] == (0, 1)
    assert counts["M3"] == (2, 4)
    assert counts["G1"] == (None, None)
