"""Method S: exhaustive term matching followed by verified, batched classifications."""

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from itertools import batched, islice
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncConnection

from cda.agent.prompts import _read, prompt_sha256
from cda.agent.state import WorkerResult
from cda.agent.worker_graph import WorkerDeps
from cda.checks.models import Check
from cda.db.models import Document, Unit
from cda.llm.calls import record_call
from cda.llm.client import parse_tool_call
from cda.llm.cost import cost_usd, estimate_tokens, max_cost_usd
from cda.llm.types import LLMAuthError, LLMRetryExhausted, Message, ToolArgsError, ToolSpec
from cda.tools.context import ToolContext
from cda.tools.parts_sql import inventory, part_kind, unit_query
from cda.tools.rls import tool_scope
from cda.verify.evidence import EvidenceCheck, Role
from cda.verify.quotes import match_quote, normalise


def scan_prompt_sha256(directory: Path | None = None) -> str:
    return hashlib.sha256(
        _read("scan_system.md", directory) + _read("scan_check.md", directory)
    ).hexdigest()


def run_prompt_sha256(method: str) -> str:
    return scan_prompt_sha256() if method == "S" else prompt_sha256()


@cache
def _pattern(term: str) -> re.Pattern[str]:
    prefix = term.endswith("*")
    stem = normalise(term.removesuffix("*"))
    pattern = re.escape(stem)
    if stem.lower() not in ("www.", "http"):
        if stem[0].isalnum():
            pattern = r"\b" + pattern
        if prefix:
            pattern += r"(?:[^\W\d_]|-)*"
        if stem[-1].isalnum():
            pattern += r"\b"
    return re.compile(pattern, re.IGNORECASE)


def matched_terms(text: str, terms: list[str]) -> list[str]:
    text = normalise(text)
    return [term for term in terms if _pattern(term).search(text)]


@dataclass(frozen=True)
class Candidate:
    unit_id: UUID
    document_id: UUID
    filename: str
    part_kind: str
    pdf_page: int
    text: str
    matched_terms: list[str]

    def evidence(self, quote: str, role: Role) -> EvidenceCheck:
        return EvidenceCheck(
            self.unit_id, quote, role, True, "ok", False, self.pdf_page, self.document_id
        )


async def _load_pack(ctx: ToolContext) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    stmt = (
        unit_query(ctx)
        .with_only_columns(
            Unit.id, Unit.document_id, Document.filename, part_kind, Unit.pdf_page, Unit.text
        )
        .where(Unit.kind.in_(("paragraph", "table_row")))
        .order_by(Document.filename, Document.id, Unit.seq)
    )
    async with tool_scope(ctx.conn, ctx.user_id, ctx.timeout_s):
        docs = await inventory(ctx)
        rows = (await ctx.conn.execute(stmt)).mappings()
        return docs, [dict(row) for row in rows]


Hazard = Literal["flood", "bushfire", "storm", "cyclone", "hail", "drought", "heat", "other"]
_HAZARD_TERMS = {
    "flood": {
        "flood*",
        "inundation",
        "sea level",
        "sea-level",
        "rainfall",
        "riverine",
        "coastal",
        "storm surge",
    },
    "bushfire": {"bushfire*", "wildfire*", "fire weather", "fire season*", "fire danger"},
    "storm": {"storm*", "wind*", "east coast low", "severe weather"},
    "cyclone": {"cyclone*", "tropical", "typhoon*", "hurricane*"},
    "hail": {"hail*"},
    "drought": {"drought*", "water scarcity", "water stress", "rainfall"},
    "heat": {"heatwave*", "heat", "extreme heat", "temperature*"},
}
_HAZARD_TERMS["other"] = {"physical risk*", "acute", "chronic", "extreme weather"}.union(
    *_HAZARD_TERMS.values()
)
# Match the union once per sustainability unit, before the effects are classified.
_RISK_TERMS = sorted(_HAZARD_TERMS["other"])


def _partition(rows: list[dict[str, Any]], check: Check) -> tuple[list[Candidate], list[Candidate]]:
    candidates: list[Candidate] = []
    risks: list[Candidate] = []
    for row in rows:
        sustainability = row["part_kind"] == "sustainability"
        if check.id == "A3" and not sustainability:
            continue
        risk_side = check.id == "A2" and sustainability
        terms = matched_terms(row["text"], _RISK_TERMS if risk_side else check.terms)
        if terms:
            target = risks if risk_side else candidates
            target.append(
                Candidate(
                    row["id"],
                    row["document_id"],
                    row["filename"],
                    row["part_kind"],
                    row["pdf_page"],
                    row["text"],
                    terms,
                )
            )
    return candidates, risks


async def scan_candidates(
    conn: AsyncConnection,
    user: UUID,
    pack: UUID,
    check: Check,
    *,
    excluded_documents: frozenset[UUID] = frozenset(),
) -> list[Candidate]:
    """Return all visible candidates before the classification cap, excluding A2 risk units."""
    _, rows = await _load_pack(ToolContext(conn, user, pack, excluded_documents=excluded_documents))
    return _partition(rows, check)[0]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Answer(_Strict):
    unit_id: str
    quote: str
    reason: str


class _Disclaimer(_Answer):
    label: Literal[
        "not_a_disclaimer",
        "out_of_scope",
        "acceptable",
        "issue_do_not_rely",
        "issue_no_responsibility",
    ]


class _Effect(_Answer):
    label: Literal["not_weather_effect", "weather_effect"]
    hazard: Hazard | None = None


class _Reference(_Answer):
    label: Literal[
        "not_cross_reference",
        "cross_reference_ok",
        "issue_no_location",
        "issue_third_party",
        "issue_not_in_pack_or_not_entity",
    ]


_Classification = _Disclaimer | _Effect | _Reference


class _Batch[T: _Answer](_Strict):
    classifications: list[T]


class _Risk(_Strict):
    hazard: Hazard
    matched: StrictBool
    unit_id: str | None
    quote: str | None


_SCHEMAS: dict[str, type[BaseModel]] = {
    "A1": _Batch[_Disclaimer],
    "A2": _Batch[_Effect],
    "A3": _Batch[_Reference],
}
_RISK_TOOL = ToolSpec(
    "match_physical_risk", "Match the requested climate-related physical risk.", _Risk
)


class _StopScan(Exception):
    """A terminal finding reason."""


def _verify(unit: Candidate, quote: str) -> None:
    match = match_quote(quote, unit.text)
    if not match.ok:
        raise ValueError(f"Invalid quote for unit_id {unit.unit_id}: {match.reason}")


def _validate_batch(output: BaseModel, units: tuple[Candidate, ...]) -> list[_Classification]:
    assert isinstance(output, _Batch)
    by_id = {a.unit_id: a for a in output.classifications}
    if len(by_id) != len(output.classifications):
        raise ValueError("Duplicate unit_id")
    expected = {str(u.unit_id) for u in units}
    if expected != by_id.keys():
        raise ValueError(
            f"Missing or extra unit_id. Expected exactly {', '.join(sorted(expected))}"
        )
    ordered = []
    for unit in units:
        answer = by_id[str(unit.unit_id)]
        _verify(unit, answer.quote)
        if isinstance(answer, _Effect) and (answer.label == "weather_effect") != (
            answer.hazard is not None
        ):
            raise ValueError("Supply a hazard only for each weather_effect")
        ordered.append(answer)
    return ordered


class _Scanner:
    def __init__(self, deps: WorkerDeps, check: Check, filenames: list[str]) -> None:
        self.deps = deps
        self.check = check
        self.filenames = filenames
        self.result = WorkerResult(
            check.id, "no_issue_found", None, "", [], False, None, [], [], 0, 0, 0, Decimal(0)
        )
        self.batches = 0
        self.retries = 0
        self.classified = 0

    def messages(self, units: tuple[Candidate, ...], task: str) -> list[Message]:
        # One JSON object per line keeps quoted text separate from the numbering.
        lines = []
        for index, unit in enumerate(units, 1):
            data = {
                "unit_id": str(unit.unit_id),
                "filename": unit.filename,
                "part_kind": unit.part_kind,
                "pdf_page": unit.pdf_page,
                "text": unit.text,
            }
            lines.append(f"{index}. {json.dumps(data, ensure_ascii=False)}")
        prompt = (
            _read("scan_check.md")
            .decode()
            .format(
                id=self.check.id,
                title=self.check.title,
                requirement=self.check.requirement,
                filenames=json.dumps(self.filenames, ensure_ascii=False),
                task=task,
                batch="\n".join(lines),
            )
        )
        return [Message("system", _read("scan_system.md").decode()), Message("user", prompt)]

    async def call(self, messages: list[Message], tool: ToolSpec) -> BaseModel:
        deps, result = self.deps, self.result
        price = deps.models[deps.model_key]
        estimate = max_cost_usd(
            price,
            prompt_tokens=estimate_tokens(messages, [tool]),
            max_output_tokens=deps.max_output_tokens,
        )
        if not await deps.budget.reserve(estimate):
            raise _StopScan("budget_exhausted")
        result.steps += 1
        try:
            response = await deps.llm.complete(
                messages=messages,
                tools=[tool],
                model_key=deps.model_key,
                seed=deps.seed,
                tool_choice=tool.name,
                max_output_tokens=deps.max_output_tokens,
            )
        except ToolArgsError:
            result.cost_usd += estimate
            await deps.budget.settle(estimate, estimate)
            raise
        except LLMAuthError:
            await deps.budget.settle(estimate, Decimal(0))
            raise
        except LLMRetryExhausted as exc:
            await deps.budget.settle(estimate, Decimal(0))
            raise _StopScan("llm_unavailable") from exc
        except Exception as exc:
            await deps.budget.settle(estimate, Decimal(0))
            raise _StopScan("invalid_output") from exc
        cost = cost_usd(price, response.usage)
        await deps.budget.settle(estimate, cost)
        result.cost_usd += cost
        result.tokens_in += response.usage.tokens_in
        result.tokens_out += response.usage.tokens_out
        await record_call(
            deps.conn,
            run_id=deps.run_id,
            check_id=self.check.id,
            step=result.steps,
            response=response,
            cost=cost,
        )
        calls = response.message.tool_calls
        if len(calls) != 1 or calls[0].name != tool.name:
            raise ValueError(f"Expected one {tool.name} call")
        return parse_tool_call(calls[0], [tool])

    async def classify(self, units: tuple[Candidate, ...]) -> list[_Classification]:
        self.batches += 1
        tool = ToolSpec(
            "classify_candidates", "Classify every candidate exactly once.", _SCHEMAS[self.check.id]
        )
        messages = self.messages(units, "classify_candidates")
        for attempt in range(2):
            try:
                answers = _validate_batch(await self.call(messages, tool), units)
            except (ToolArgsError, ValueError) as exc:
                if attempt:
                    raise _StopScan("invalid_output") from exc
                self.retries += 1
                messages.append(
                    Message("user", f"Validation error: {exc}. Return the entire corrected batch.")
                )
            else:
                self.classified += len(answers)
                return answers
        raise AssertionError("unreachable")

    async def match_risk(
        self, hazard: Hazard, units: tuple[Candidate, ...]
    ) -> EvidenceCheck | None:
        messages = self.messages(units, f"match_physical_risk for {hazard}")
        try:
            output = await self.call(messages, _RISK_TOOL)
            assert isinstance(output, _Risk)
            if output.hazard != hazard:
                raise ValueError("Different hazard")
            if not output.matched and output.unit_id is None and output.quote is None:
                return None
            unit = next((u for u in units if str(u.unit_id) == output.unit_id), None)
            if not output.matched or unit is None or output.quote is None:
                raise ValueError("Invalid risk evidence")
            _verify(unit, output.quote)
            return unit.evidence(output.quote, "side_b")
        except (ToolArgsError, ValueError) as exc:
            raise _StopScan("invalid_output") from exc

    async def assess_effects(
        self, effects: dict[Hazard, EvidenceCheck], risks: list[Candidate]
    ) -> None:
        result = self.result
        if not effects:
            result.status = "not_applicable"
            result.rationale = (
                f"{self.classified} candidates checked, none was a weather-related financial effect"
            )
            return
        pairs: list[EvidenceCheck] = []
        for hazard, effect in effects.items():
            terms = _HAZARD_TERMS[hazard]
            eligible = (u for u in risks if not terms.isdisjoint(u.matched_terms))
            units = tuple(islice(eligible, 30))
            match = await self.match_risk(hazard, units) if units else None
            if match is None:
                result.status = "issue_found"
                result.missing_aspects.append(
                    f"No matching physical risk for {hazard}"
                    if units
                    else f"No sustainability text names the {hazard} hazard"
                )
                result.evidence.append(effect)
            elif len(pairs) < 10:
                pairs.extend([effect, match])
        if not result.missing_aspects:
            result.evidence = pairs

    async def assess(
        self, candidates: list[Candidate], risks: list[Candidate], batch_size: int
    ) -> None:
        effects: dict[Hazard, EvidenceCheck] = {}
        issues = []
        acceptable = []
        result = self.result
        for units in batched(candidates, batch_size):
            answers = await self.classify(units)
            for unit, answer in zip(units, answers, strict=True):
                if isinstance(answer, _Effect):
                    if answer.hazard is not None:
                        effects.setdefault(answer.hazard, unit.evidence(answer.quote, "side_a"))
                elif answer.label.startswith("issue_"):
                    issues.append(unit.evidence(answer.quote, "supports"))
                    if answer.label not in result.missing_aspects:
                        result.missing_aspects.append(answer.label)
                elif answer.label in ("acceptable", "cross_reference_ok"):
                    acceptable.append(unit.evidence(answer.quote, "supports"))
        if self.check.id == "A2":
            await self.assess_effects(effects, risks)
        elif issues:
            result.status = "issue_found"
            result.evidence = issues[:10] if self.check.id == "A1" else issues
        else:
            result.evidence = acceptable[:10]


async def run_scan(
    deps: WorkerDeps, check: Check, *, scan_cap: int = 400, scan_batch: int = 20
) -> WorkerResult:
    if check.shape == "present" or check.id not in _SCHEMAS:
        raise ValueError("method_not_supported")
    ctx = ToolContext(
        deps.conn,
        deps.user_id,
        deps.pack_id,
        timeout_s=deps.tool_timeout_s,
        excluded_documents=deps.excluded_documents,
    )
    docs, rows = await _load_pack(ctx)
    parts = {p["part_id"] for d in docs or [] for p in d["parts"]}
    candidates, risks = _partition(rows, check)
    scanner = _Scanner(deps, check, [d["filename"] for d in docs or []])
    result = scanner.result
    capped = len(candidates) > scan_cap
    try:
        if docs is None:
            raise _StopScan("retrieval_forbidden")
        ctx.coverage.record("scan", check.id, parts)
        await scanner.assess(candidates[:scan_cap], risks, scan_batch)
    except _StopScan as exc:
        result.needs_review_reason = str(exc)
        result.status = "not_checked" if str(exc) == "budget_exhausted" else "error"
        result.evidence = []
        result.missing_aspects = []
        result.rationale = str(exc)
    else:
        result.confidence = "low" if capped else "high"
        if capped and result.status in ("no_issue_found", "not_applicable"):
            result.proposed_status = result.status
            result.status = "needs_review"
            result.needs_review_reason = "candidate_cap"
    prefix = f"Scanned {len(parts)} parts: {len(candidates)} candidates found, {scanner.classified} classified."
    if capped:
        prefix += f" Candidate cap of {scan_cap} reached."
    result.rationale = f"{prefix} {result.rationale}".rstrip()
    await deps.emit(
        deps.run_id,
        check.id,
        "scan_finished",
        {
            "check_id": check.id,
            "candidates": len(candidates),
            "classified": scanner.classified,
            "capped": capped,
            "batches": scanner.batches,
            "retries": scanner.retries,
        },
    )
    return result
