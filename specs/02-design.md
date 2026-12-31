# Design

This is the source of truth for **how** the system is built. `01-requirements.md` says what it does; `03-tasks.md` says in what order it is built. If code and this file disagree, raise it in the PR — do not silently pick one.

Decisions are numbered **D1–D99**. Task specs cite them by number (e.g. "follow D35, D58").

## 1. Tech stack

| Area | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | type hints everywhere; `mypy --strict` on `src/` |
| Packaging | `uv` (`pyproject.toml` + `uv.lock`) | src layout: `src/cda/` |
| Lint / format | `ruff` (lint + format) | line length 100 |
| Tests | `pytest`, `pytest-asyncio`; `testcontainers[postgres]` for DB tests | tests never call a real model (D-test rule below) |
| API | FastAPI + Uvicorn; Pydantic v2 | SSE via `sse-starlette` |
| DB | PostgreSQL 16 + `pgvector` (image `pgvector/pgvector:pg16`) | SQLAlchemy 2 (async, `asyncpg`) + Alembic |
| Full-text search | Postgres `tsvector` (`english` config) + `ts_rank_cd`, OR over the query's terms (D77) | not called BM25 (D35) |
| Embeddings | `BAAI/bge-small-en-v1.5` via `sentence-transformers`, 384 dims, run locally | used by methods B and C only (D10) |
| PDF | PyMuPDF (`pymupdf`) | Docling only if parse tests fail (D32) |
| Agent orchestration | LangGraph (`langgraph`, `langgraph-checkpoint-postgres`) | orchestration only; worker loop is explicit nodes (D67) |
| LLM | `openai` Python SDK, Responses API with strict function tools (D78); `google-genai` SDK, `generateContent` with function declarations (D90) | behind our own `LLMClient` interface (D46); provider chosen per model key |
| Tracing | Langfuse (self-hosted in compose, optional profile) | D25 |
| MCP | official `mcp` Python SDK, stdio transport | D13, D51 |
| Config | `pydantic-settings`, `.env` (never committed) | |
| Retries | `tenacity` | D20 |
| Synthetic PDFs | `reportlab` | T15 only |
| Containers | Docker Compose: `db`, `api`, `worker`, optional `langfuse` | local only, no cloud |
| UI (phase 2) | Next.js (App Router) + TypeScript + Tailwind CSS, npm; Playwright (Chromium) | in `web/`; D80–D85 |

Exact versions: latest stable at the time of T00, pinned in `uv.lock`. Do not add a dependency that is not in this table without saying why in the PR.

### Models (config keys)
| Key | Model | Use |
|---|---|---|
| `luna` | `gpt-6-luna` | development runs, trials, simple checks |
| `sol` | `gpt-6.1-sol` | formal evaluation, comparison (experiment E5) |
| `flash` | `gemini-3.8-flash` (Gemini, thinking `low`) | Gemini runs on Christy's Google credit (D90) |
| `lite` | `gemini-3.5-flash-lite` (Gemini, thinking `minimal`) | cheap Gemini runs (D90) |

Prices live in `config/models.yaml` (per million tokens: input / cached input / output) so cost accounting never hard-codes them. Each entry names its `provider` (`openai` by default, or `gemini`); `make_llm` routes each call to that provider's adapter (D90).

## 2. Architecture

```
            ┌──────────── FastAPI (api) ────────────┐
 browser ──▶│ packs · upload · runs · findings ·    │──SSE──▶ browser
 / curl     │ review · export     (demo-user header)│
            └──────┬───────────────────────▲────────┘
                   │ insert run (queued)   │ LISTEN/NOTIFY
                   ▼                       │
            ┌──────────── PostgreSQL + pgvector ────┐
            │ packs, documents, units, runs,        │
            │ run_events, findings, evidence, …     │
            │ RLS by team · read-only tool role     │
            └──────▲───────────────────────┬────────┘
                   │ SKIP LOCKED + lease   │ tools (read-only role)
            ┌──────┴──────── worker ───────▼────────┐
            │ parse → index                         │
            │ LangGraph run graph:                  │
            │   plan checks → Send ×15 (max 5) →    │
            │   worker loop per check → compare →   │
            │   human-review interrupt → finalise   │
            └──────────────┬────────────────────────┘
                           │ LLMClient
                           ▼
                        OpenAI API          MCP server (stdio) ── same Python functions
```

- The API never runs a check itself. It inserts a `runs` row with status `queued` (D43).
- The worker claims runs with `SELECT … FOR UPDATE SKIP LOCKED`, writes `lease_expires_at`, renews it every 30 s (D65). An expired lease can be reclaimed and resumes from the LangGraph checkpoint (D23).
- Progress: every step is a `run_events` row + `NOTIFY run_<id>`; the API streams it as SSE and supports `Last-Event-ID` (D44).
- One run at a time system-wide; within a run at most 5 checks in parallel (D45).

## 3. Package layout

```
src/cda/
  config.py            settings, model table
  db/                  models.py, session.py, rls.sql, migrations (alembic/)
  parsing/             pdf.py, layout.py (reading order, header/footer), tables.py, units.py
  indexing/            fts.py, embed.py, context_header.py
  checks/              checks.yaml, loader.py, models.py
  llm/                 client.py (LLMClient protocol), openai_client.py, fake.py, cost.py, fingerprint.py
  tools/               envelope.py, list_documents.py, keyword_search.py, read_unit.py, semantic_search.py, permissions.py
  verify/              quotes.py
  agent/               state.py, worker_graph.py, run_graph.py, nosevidence.py, prompts/ (*.md files)
  compare/             facts.py, normalise.py, inconsistencies.py
  methods/             method_a.py (agent), method_b.py (classic RAG), method_c.py, long_context.py
  runner/              claim.py, lease.py, events.py, main.py
  api/                 app.py, routes/*.py, deps.py (demo user), sse.py
  mcp_server/          server.py
  eval/                answer_key.py, metrics.py, run_eval.py, report.py
  synth/               wattlebrook.py (synthetic company generator)
tests/                 mirrors src/cda/; fixtures/ holds small PDFs and fake-LLM scripts
```

## 4. Data model (Postgres)

| Table | Key columns |
|---|---|
| `users` | id, handle (`sarah`, `alex`), role (`lead`, `analyst`) |
| `teams`, `team_members` | team ↔ user |
| `packs` | id, company, reporting_year, team_id, created_by, created_at |
| `documents` | id, pack_id, kind (`sustainability`, `annual`, `other`), filename, sha256, page_count, parser_version, deleted_at (soft delete, D53) |
| `document_parts` | id, document_id, kind (`sustainability`, `annual`, `other`), first_pdf_page, last_pdf_page, label (nullable), created_at. Optional page-range parts inside one PDF (D69) |
| `units` | id, document_id, parent_id (nullable), kind (`paragraph`, `table_row`, `section`, `table`), pdf_page, printed_page (nullable), page_half (nullable, `left`/`right`, D70), seq (reading order within the document, D75), section_path, text, context_header, tsv (`tsvector`), embedding (`vector(384)`, nullable), parser_version, token_count. **Immutable** once written (D52) |
| `check_sets` | version, yaml_sha256 |
| `runs` | id, pack_id, method (`A`,`B`,`C`,`LC`), model_key, check_set_version, prompt_sha256, budget_usd, spent_usd, status (`queued`,`running`,`waiting_review`,`final`,`cancelled`,`failed`), lease_owner, lease_expires_at, idempotency_key (unique, D24) |
| `run_events` | id (bigserial), run_id, check_id (nullable), type, payload jsonb, created_at |
| `findings` | id, run_id, check_id, status, confidence (`high`,`low`, D40), rationale, missing_aspects, relief_applied, steps, tokens_in, tokens_out, cost_usd, version (optimistic lock) |
| `evidence` | id, finding_id, unit_id, quote, role (`supports`, `side_a`, `side_b`) |
| `facts` | id, finding_id, unit_id, name, value_num, unit, scope, year, raw |
| `inconsistencies` | id, run_id, type (`T1`–`T6`), finding_id, detail jsonb |
| `reviews` | id, finding_id, reviewer_id, decision, new_status (nullable), note (required), created_at |
| `llm_calls` | id, run_id, check_id, step, model, prompt_sha256, tools_sha256, temperature, seed, system_fingerprint, tokens, cost (D66) |
| `audit_log` | id, actor, action, target, detail, created_at |

Permissions (D29, D61): every tool query joins `packs.team_id` against the caller's teams. In addition, tools connect as role `cda_tool` (SELECT only) with RLS policies on `packs`, `documents`, `units` keyed on `current_setting('cda.user_id')`, set per transaction.

## 5. Parsing and indexing (T04–T06)
- Reading order: sort PyMuPDF text blocks by column then y; detect two columns by x-gap (D32).
- Header/footer: the same text at the same position on more than half the pages is dropped (D32).
- Store `pdf_page` (1-based, used for links `#page=N` and verification) and `printed_page` when detectable (D31).
- Child units: paragraphs; paragraphs over ~350 tokens split on sentence boundaries, no overlap (D34). Tables: one child per row with header cells prefixed; the whole table is the parent, stored as Markdown (D33, D62). Sections are parents of paragraphs.
- Reading order (D75): `units.seq` is the unit's 0-based position in the parser's reading order for its document (added in the T08 migration). Neighbours (`read_unit`), section contents and the "quote spans the next unit" rule (T10) all use `seq`.
- Context header per unit: `"{filename} > {section path}"` prepended for indexing only, never in quotes (D6).
- Limits: max 600 pages, per-page timeout, worker container memory cap (D49). No OCR, no chart images.
- **Page convention (D70, refines D31)**: every stored location, quote check, answer key entry, `parts.yaml` range and `#page=N` link uses `pdf_page` (1-based). `printed_page` is display-only.
- **Two-page spreads (D70)**: some annual reports put two printed pages on one landscape PDF page. Detect pages that are clearly wider than tall and order blocks left half first, then right half; units record which half they came from (new nullable `units.page_half`, `left`/`right`, added in the T04 migration) so two units on the same `pdf_page` stay distinguishable. Links still open the whole PDF page. (Suspected for CBA's 2026 report; confirm on the real file.)
- **Parts (D69)**: real ASX companies publish the AASB S2 sustainability report as a section inside the annual report, not as a separate PDF. A document may therefore have page-range parts, loaded from `data/real/<company>/parts.yaml` (`kind`, `first_pdf_page`, `last_pdf_page`). A unit belongs to the part whose range contains its `pdf_page`; pages outside every part, and documents without parts, fall back to `documents.kind`. The PDF is never split and page numbers never change. Parts are resolved at query time (not copied into `units`), so a wrong range can be fixed without re-parsing (D52). Exact schema and loader are settled in the T04 spec.

## 6. Agent tools (T08)

All tools return the same envelope (D60):

```json
{"ok": true, "category": "found|not_found|bad_args|timeout|forbidden", "retryable": false,
 "message": "short text for the model, no stack traces or paths", "data": {...}}
```

| Tool | Args | Returns |
|---|---|---|
| `list_documents` | — | documents in the pack: id, kind, filename, page_count |
| `keyword_search` | `query: str`, `document_ids?: list`, `limit≤10` | units: id, document, pdf_page, printed_page, section_path, snippet (≤300 chars), rank |
| `read_unit` | `unit_id`, `mode: "unit"|"parent"`, `neighbours: 0..2` | full text (truncated to 4,000 chars with a marker, D15) |
| `semantic_search` | same as keyword_search | method C only |
| `submit_finding` | see §7 | ends the loop |

- Tool layer records every query (normalised: lower case, collapsed whitespace) and the documents it covered — this feeds D58. With parts (D69), coverage is recorded per part, and `list_documents` / search results show each part so the worker can target e.g. the sustainability section vs the rest of the annual report.
- Document text is data, not instructions (D28). The system prompt says so; tools are read-only; findings must pass verification.

## 7. Worker loop per check (T11)

Explicit LangGraph nodes (D67), ReAct style (D2):

```
build_prompt → call_model → (tool call?) ─yes→ run_tool → update_state → guard → build_prompt
                                └─ submit_finding → verify → (ok) → done
                                                         └ (fail, first time) → build_prompt with error
                                                         └ (fail, second time) → Needs review
```

- **State** (D59): `queries_done`, `documents_covered`, `candidate_units`, `open_aspects`, `step`, `tokens`. The short state summary goes into every prompt; old search results are shortened in the prompt; `read_unit` and `list_documents` results are kept in full (D59, D98).
- **Guards**: step cap 20, token cap 300k per check (D15, D22, D79; both raised on 27 Oct after the QBE runs); repeated identical normalised query is rejected with a `bad_args` envelope; budget pre-deducted before each model call — if the run budget would be exceeded, stop and mark remaining checks `Not checked`.
- **`submit_finding`** args (Pydantic, strict schema, D12, D47): `status`, `rationale`, `missing_aspects[]`, `relief_applied: bool`, `evidence[] {unit_id, quote, role}`, `facts[] {name, value, unit, scope, year, unit_id}`. Invalid JSON → one retry with the validation error, then `Error`. A fact whose `unit_id` is not in `evidence[]` is dropped and the finding kept (27 Oct: this rule rejected whole findings in 11 of 14 `invalid_output` errors on the dev set); a `no_evidence_found` finding with facts is still invalid.
- **Verification** (D17 option A, T10): each quote must appear verbatim in the cited unit after whitespace normalisation; a quote may span the cited unit and the next unit (page breaks); the unit must belong to the run's pack and be visible to the user.
- **"No evidence found" rule** (D58): accepted only if `len(distinct normalised queries) ≥ min_searches` (default 4, per check in `checks.yaml`) **and** every non-deleted document in the pack was covered — counted per part where a document has parts (D69). Otherwise status becomes `Needs review` with reason `insufficient search`.
- **Confidence** (D40): high = ≥1 verified quote, all documents covered, no cap hit; otherwise low. "No evidence" is always low.
- Model settings (D78, replacing D18 and the seed part of D48): the Responses API rejects `temperature` and `seed` for both models, so neither is sent; `reasoning.effort` comes from `config/models.yaml` (luna `none`, sol `low`); `llm_calls` keeps its columns, with temperature and seed stored as NULL. Run-to-run variation is measured by the 3 repeats (D48). Shared system prompt first for prompt caching (D27). Prompts are files under `agent/prompts/`; their SHA-256 is stored on the run (D39).
- Reasoning goes in `rationale` only; no separate long chain-of-thought output (D30).

From T35 on, check shapes, element answers and layer 2 change what a worker submits and how status is decided: see §16 (D93–D95).

## 8. Run graph (T12)
`load_checks → Send(check) ×15 with max_concurrency=5 (D16, D45) → compare (T13) → if any Needs review: interrupt (wait for human) → finalise`. Postgres checkpointer (D23). Statuses per requirements. Errors: 429 → exponential backoff, max 3 retries (D20); 401 → fail the whole run immediately (D21).

## 9. Inconsistency detection (T13, D41, D42)
- Workers extract facts into `facts`. Code compares T3 (restated figures), T4 (regulatory target in annual report missing from targets), T6 (reporting period).
- Normalise units (t / kt / Mt CO2e → tCO2e), carry `scope` (group / Australian operations) and `year`; if scope or year differ or a number cannot be extracted → `Needs review`, never `Inconsistent`.
- T1, T2 are judged by the worker for the relevant check and need a quote from each document, or each part where a document has parts (D69) (`side_a`, `side_b`).
- T5: worker lists cross-references; code checks the referenced document exists in the pack and the reference names a section.
- `Inconsistent` has the highest precedence over other statuses.
- **Flags, not verdicts (D74)**: an `Inconsistent` finding means "these two passages differ — please review", never "contradiction"; differences can be legitimate (e.g. IAS 36 impairment rules differ from climate narratives). T2 results default to `Needs review`, not `Inconsistent`.

## 10. Retrieval methods (T16, T17)
| Method | How |
|---|---|
| A | agent with `list_documents`, `keyword_search`, `read_unit` (default) |
| B | classic RAG: queries = check description + 2–3 pre-written queries from `checks.yaml` (D36); hybrid FTS + vector merged by RRF, k=60 (D37); top-k from experiment; if top score < threshold → `Needs review`, no model call (D63); one model call with `submit_finding` |
| C | A plus `semantic_search` |
| LC | long-context baseline: whole pack in one prompt (D4); used only in experiments |

No reranker in phase 1 (D9, experiment E3).

Method B details (T16): the "description" query is the check `title` (the `requirement` text is too long to be a useful query). Each query runs through both `keyword_search` and `semantic_search` (top 10 each), so permissions and parts come from the tool layer. No hits at all → `Needs review` with no model call; the D63 threshold applies to the best cosine similarity and is off until the eval sets it. B's `no_evidence_found` is accepted when all of its fixed queries ran over every part — D58's `min_searches` governs the agent methods, since B cannot search further. B is a single call: invalid output → `Error`, failed quote verification → `Needs review`, no retry.

LC details (T17): one call per check with the whole pack (paragraph and table-row units in filename-then-reading order, read through the tools' permission query) as an identical prompt prefix for every check of the run, so it is cached (D27). Units are shown as short aliases (`u1…`) mapped back before verification. Optional scope `sustainability` sends only the sustainability parts, for real reports too large for the window. A prompt over the token limit → `Error` (`context_too_large`) with no call. LC follows method B's single-call rules; method C needs no code beyond T11/T12.

## 11. API (T20)
`X-Demo-User: sarah|alex` header selects the user (no real auth). Routes: `POST/GET /packs`, `POST /packs/{id}/documents` (upload), `POST /packs/{id}/parse`, `POST /runs` (needs `Idempotency-Key`), `GET /runs/{id}`, `GET /runs/{id}/events` (SSE), `POST /runs/{id}/cancel`, `GET /runs/{id}/findings`, `GET /findings/{id}`, `POST /findings/{id}/reviews` (lead only; `version` for optimistic lock; note required), `GET /runs/{id}/export?format=md|json|csv`. Quotes are returned as plain text; Markdown export escapes special characters (D50).

### 11.1 Web UI (U1–U5)
- `web/` is a Next.js app (App Router, TypeScript strict, Tailwind CSS, npm). Pages: `/` packs, `/packs/[id]`, `/runs/[id]` progress, `/runs/[id]/report`, `/findings/[id]`.
- The browser only talks to Next.js. A catch-all route handler `web/app/api/[...path]/route.ts` forwards to FastAPI (`CDA_API_URL`, default `http://127.0.0.1:8000`) and adds `X-Demo-User` from the `cda_user` cookie (default `sarah`), streaming the response body so SSE passes through (D80).
- All data is fetched in client components from `/api/...`; no server-side data fetching, so Playwright can mock the API at the browser boundary (D81).
- Permissions stay in the API. The UI hides controls the current user cannot use (e.g. New pack for alex) but never relies on that; a 404 from the API on a page the new user cannot see sends them to `/` with "You don't have access to that page as alex." (PRD 6.1).
- Packs belong to a team (§4), so "team members" in the PRD are chosen by picking a team; the UI shows the team's members. Editing team membership is out of scope for the UI (D82).
- New check (U3): a pack that is Parsed with issues can be checked; documents whose index failed are skipped, stored on the run (`runs.skipped_documents`) and excluded by the tools, and the progress page lists them. A run may cover a subset of checks (`runs.check_ids`). `POST /runs` refuses a second active run on the pack (409 `run_active`) and, unless the fake model is on, a missing API key (409 `llm_key_missing`). `CDA_FAKE_LLM=1` makes the worker use a scripted fake model, for tests and local smoke only (D83).
- Report (U4): `/runs/[id]/report` shows the header facts, Draft (N awaiting review) / Final, the fixed disclaimer, status chips that filter the table, Export and, for the lead, Send to Salesforce (D85). Status labels fall back to the raw status in words, so statuses added later render without a UI change. A run over a subset of checks lists only those checks, in the findings API, MCP and exports alike. Every export carries the disclaimer; a Draft export starts with "DRAFT · N item(s) awaiting review". `/findings/[id]` is a placeholder until U5.
- OneDrive / SharePoint import (X2): device-code sign-in to Microsoft Graph with read-only scopes; tokens only in API memory; imported files go through the upload path and record `documents.source` (drive, item, path, etag); re-sync ingests a changed file as a new document and soft-deletes the old one, and only marks files removed in Graph (D84).
- Salesforce (X3): connected-app client credentials from settings or an in-memory override, never stored; a pack links one Account (`packs.salesforce_account`); follow-ups become Cases idempotently per finding (`salesforce_cases`). The send button waits for U4 / U5 (D85).

## 12. MCP server (T22)
Stdio, local only. Calls the same Python functions as the API, including permission functions (D51). Tools: `list_packs`, `get_run`, `get_findings`, `search_pack`, `start_check`. No review through MCP. The outside AI reads document text verbatim, so MCP has its own guards (D86): `start_check` budget at most $1 (default $1), refused without an OpenAI key like `POST /runs`; `search_pack` and `get_findings` results carry a `notice` that quoted text is data, not instructions. A Claude skill (`.claude/skills/climate-disclosure-check/`) drives the tools (X4).

## 13. Evaluation (T18, T19)
- Answer key per pack: check → expected status, expected evidence (document, part, pdf_page, key text; pages are PDF pages, D70). Evidence match = same page and key-text overlap (D54).
- Metrics: status accuracy, abstain rate (needs review / error / not checked, except inconsistency flags) and status accuracy among answered checks, the always-"found" baseline (real reference answers are mostly "found": 42 of 45 test cells, so a constant guess scores 0.93), evidence recall, citation accuracy, process metrics (repeat-query rate, document coverage, mean steps, cap-hit rate), Hit@K and MRR for retrieval; injection tests are a hard gate reported separately (D64). Each method run 3 times, report ranges (D48).
- Real companies: use the company's AASB S2 index table where present; otherwise Claude labels and Christy spot-checks (D55, made concrete by D71). Claude labels all 60 cells (4 companies × 15 checks). Christy independently labels 12 cells (3 per company, at least one `not_found`/`inconsistent` and one `hard` each) without seeing Claude's labels, answering 3–5 yes/no sub-questions per check; agreement rate is reported. Disagreements on page, quote or presence are fixed against the source; disagreements on interpretation mean the check wording is unclear and go back to `checks.yaml`.
- Answer key fields (D71): status (`found`, `partial`, `not_found`, `inconsistent`, `not_applicable`), relief_applied, evidence[] {part, pdf_page, quote, role `primary`|`alternate`, source_type `text`|`table`|`figure`}, scanned ranges (required for `not_found`/`inconsistent`), difficulty, unsure, labeler, key_version. Matching any `primary` or `alternate` counts. `not_applicable` cells are excluded from the denominator and reported separately. Key changes after an eval are logged and both before/after scores are reported.
- Split and layers (D72): development set = synthetic company + 1 real company (QBE, chosen 27 Oct 2026: smallest pack, no two-page spreads); test set = the other 3 real companies (IAG, Woodside, CBA), run once after the configuration is frozen. Precision layer = the labelled companies; scale layer = 20–30 more real reports, unlabelled, reporting only cost, time, failure rate, needs-review rate and parse problems. Real-company results are reported as "agreement with the reference answers", not accuracy, and are split by index table yes/no, status and difficulty.
- Real-company PDFs and real-company answer keys are never committed (D72): PDFs live in `data/real/<company>/`, answer keys in `data/real/<company>/answer_key.yaml`, both ignored by `.gitignore`; `parts.yaml` and the download list may be committed; only aggregate numbers go into `report.md` and the README. Real-company evals run locally; CI and GitHub Actions use the synthetic company only.
- Synthetic company (D76): Wattlebrook's pack has the same shape as the real ones: an annual report PDF that contains the sustainability report as a page-range part, plus a separate supplement PDF; its `parts.yaml` is committed. Cross-document checks and per-part coverage are therefore exercised in CI.
- CI on every push: unit tests, parse tests, fake-LLM flow tests, keyword-retrieval recall on the synthetic company — no paid calls. Full eval is manual (D56).
- Inconsistency metrics (D74): recall is reported on the synthetic company only; on real companies report only how many differences were flagged and how many a human confirmed.

From T37 on, the evaluation follows §16.4 (D96): element-level evidence location is the main metric and status agreement is secondary.

## 14. Testing rules
- No test calls OpenAI. Use `llm/fake.py`: a scripted fake that returns a given sequence of tool calls.
- DB tests use testcontainers Postgres with pgvector, real migrations, real RLS.
- `strict` tasks: every failure case listed in the task spec has its own test, written first and seen failing.

## 15. Decision digest

Full reasoning (Chinese) is in the owner's notes; this is the binding summary.

| D | Decision |
|---|---|
| 1 | Plain code dispatches the 15 checks; the agent is used only to find evidence |
| 2 | Worker uses ReAct (act, observe, decide), not plan-and-execute |
| 3 | LangGraph for orchestration, parallelism, checkpoints, human interrupt |
| 4 | Retrieval (default) and long-context are both built and compared (E1) |
| 5 | Units follow document structure (page, heading, paragraph, table row), not fixed length |
| 6 | Context header `file > section` prepended for indexing; LLM-written context only as E2 |
| 7 | Method B uses hybrid FTS + vector with RRF; agent relies mainly on keyword search |
| 8 | pgvector in the same Postgres as metadata and permissions |
| 9 | No reranker in phase 1 (E3) |
| 10 | Local `bge-small-en-v1.5` embeddings |
| 11 | Small tools (list, search, read) rather than one "find evidence" tool |
| 12 | Findings submitted via `submit_finding` with a Pydantic schema |
| 13 | Function calling inside the system; MCP for external clients |
| 14 | Short-term memory only, within one check; no cross-run memory |
| 15 | Truncate long tool results + step cap; no summarisation. Old tool results in the agent's prompt are shortened to tool, args, category and unit ids, keeping the newest 3 in full (T30, 17 Nov). Step cap 12, raised to 20 on 27 Oct together with D79 (QBE: at 12 steps A and C stopped on 9 of 15 checks) |
| 16 | One worker per check, run in parallel |
| 17 | Code verifies quotes; an LLM judge is optional later |
| 18 | temperature 0 (E4) — superseded by D78: not supported by the models |
| 19 | Cheap model for development; both models in formal eval (E5) |
| 20 | 429 → exponential backoff, max 3 retries |
| 21 | 401 → stop the whole run at once |
| 22 | Per-run budget, pre-deducted before each call |
| 23 | LangGraph Postgres checkpointer; resume after crash |
| 24 | Idempotency key on run creation |
| 25 | Langfuse traces + DB audit log |
| 26 | Eval set + CI threshold for prompt changes |
| 27 | Shared system prompt first to benefit from prompt caching |
| 28 | Document text is data, not instructions; read-only tools; verified findings |
| 29 | Permission filter in every retrieval SQL |
| 30 | Reasoning only in `rationale` |
| 31 | Store both printed and PDF page numbers; navigate by PDF page |
| 32 | PyMuPDF block sorting + repeated header/footer removal; Docling only if needed |
| 33 | Table rows as units with headers; charts out of scope |
| 34 | Paragraph units ≤ ~350 tokens, sentence split, no overlap |
| 35 | Postgres full-text with `ts_rank_cd`, not true BM25 |
| 36 | Method B queries: check description + pre-written queries |
| 37 | RRF k = 60; top-k decided by experiment |
| 38 | Each check spec: requirement text, what counts, what does not, reliefs, facts, preferred documents |
| 39 | Prompts are versioned files; hash stored per run |
| 40 | Confidence high/low by rule |
| 41 | T3/T4/T6 compared in code; T1/T2 judged by worker with both quotes; T5 checked in code |
| 42 | Unit normalisation; different scope/year → Needs review |
| 43 | Checks run in a separate worker process; API only enqueues |
| 44 | Progress via `run_events` + LISTEN/NOTIFY + SSE with Last-Event-ID |
| 45 | Max 5 checks in parallel; one run at a time |
| 46 | OpenAI only, behind our own `LLMClient` |
| 47 | Strict function calling + Pydantic; one retry on invalid output |
| 48 | Eval repeats 3 times and reports ranges; seed dropped by D78 |
| 49 | PDF limits: 600 pages, per-page timeout, memory cap |
| 50 | Quotes shown as plain text; escape on export |
| 51 | MCP server calls the same Python functions |
| 52 | Units immutable; re-parse creates new units |
| 53 | Soft delete for documents |
| 54 | Evidence match = same page + key-text overlap |
| 55 | Real-company answer keys from index tables or Claude labels + 20% human spot-check |
| 56 | Free tests on every push; paid eval manual |
| 57 | Show extracted text with highlight; open original PDF at `#page=N` |
| 58 | "No evidence" only with ≥ N distinct queries and full document coverage |
| 59 | Worker progress kept in structured state |
| 60 | Unified tool result envelope |
| 61 | Read-only DB role + RLS as a second permission layer |
| 62 | Parent/child units: search children, read parents |
| 63 | Method B retrieval-quality threshold |
| 64 | Process metrics, injection hard gate, judge calibration, Hit@K/MRR |
| 65 | Run lease with 30 s heartbeat |
| 66 | Request fingerprint per model call |
| 67 | Worker loop as explicit nodes, no prebuilt agent |
| 68 | E6: evidence position test (start / middle / end) |
| 69 | A PDF may hold page-range parts (`parts.yaml` → `document_parts`); the PDF is not split; parts resolved at query time; D58 coverage counted per part |
| 70 | All locations, answer keys and links use PDF page index (refines D31); detect two-page spreads and keep the half in the unit |
| 71 | Real-company reference answers: Claude labels 60 cells; Christy blind-labels 12 via yes/no sub-questions; answer key adds part, source_type, unsure, alternates, not_applicable, key_version |
| 72 | Dev/test split (synthetic + 1 real vs 3 real); precision layer + unlabelled scale layer (20–30 reports); real-company evals local only; real PDFs and answer keys never committed |
| 73 | ASIC sources: cite REP 839 (21 Sep 2026) alongside the 18 May 2026 early observations; no new checks; verify page references against the REP 839 PDF before editing `checks.yaml` |
| 74 | Inconsistencies are flags for human review, not verdicts; T2 defaults to Needs review; inconsistency recall reported on the synthetic company only |
| 75 | Units store `seq`, their reading-order position within the document (unique per document, immutable); "next unit", neighbours and section contents use it |
| 76 | Wattlebrook (synthetic company) mirrors real ASX packs: one annual report PDF with the sustainability report as a page-range part (`parts.yaml`), plus a separate supplement PDF |
| 77 | Keyword search matches any of the query's terms (OR of the stemmed lexemes) and ranks by `ts_rank_cd`; AND semantics (`websearch_to_tsquery`) returned nothing for 5–9-word agent queries in the first paid eval |
| 78 | LLM client uses the OpenAI Responses API: both models reject function tools on Chat Completions with reasoning on (sol cannot turn reasoning off); no `temperature` or `seed` (rejected); `reasoning.effort` per model in `config/models.yaml`; stateless calls (`store=false`), tool results sent back as `function_call` + `function_call_output` items |
| 79 | Token cap per check raised from 60k to 150k: the cap counts every token sent across a check's calls (each step resends the history), and in the second paid luna run 80–87 % of agent checks stopped at 60k (mean 66.6k, about 9 steps) once keyword search returned hits; most of those tokens are cached input. **Raised again to 300k on 27 Oct** (Christy): on QBE (real report, about 6,400 units) agent checks still stopped at 150k after 13–15 steps; with 20 steps / 300k, agreement with the reference answers went from 5 to 10 of 15 (A) and 6 to 9 of 15 (C), cap hits 60 % → 13–20 %, cost per agent run about $0.18 → $0.28 (luna, one run each) |
| 80 | The browser talks only to Next.js; a catch-all route handler proxies `/api/*` to FastAPI and sets `X-Demo-User` from a cookie. `EventSource` cannot send headers, and this keeps the API unchanged and needs no CORS |
| 81 | UI data is fetched client-side from `/api/*`. Playwright tests for the PRD 9.1 states mock `/api/*` with `page.route` and run in CI with no backend; one smoke test against the real compose stack runs locally only |
| 82 | Pack "members" are the pack's team (packs.team_id); the New pack dialog picks one of the lead's teams and shows its members. No UI for editing team membership |
| 83 | Parsed with issues can start a check: failed documents are skipped, stored on the run and excluded by the tools (PRD 6.3; "say what could not be read"). Runs can cover a subset of checks. One active run per pack via the API. `CDA_FAKE_LLM` worker switch, off by default, for tests and smoke without OpenAI credits (Christy, 3 Nov) |
| 84 | OneDrive / SharePoint import: device-code flow (no redirect URI locally), read-only scopes, tokens in API memory only; same pipeline as uploads; `documents.source` with etag for re-sync; changed file → new document + soft delete of the old (units immutable, D52); removed in Graph → marked, never deleted. Tested with recorded Graph responses (Christy, 27 Oct) |
| 85 | Salesforce: client-credentials flow, credentials from settings / in-memory override, never in the database; pack ↔ Account link and per-finding Case records make the push idempotent; eligible findings are inconsistent, partial and no evidence; send button deferred to U4 / U5. Tested with recorded responses |
| 86 | MCP guards against an outside AI being steered by document text (note 13, item 55): `start_check` budget ≤ $1 via MCP; results with document text carry a data-not-instructions `notice`; `start_check` checks the OpenAI key like REST. Five MCP tools only; cross-pack questions are answered by the skill looping `search_pack` over `list_packs` (Christy, 3 Nov) |
| 87 | A run's settings (step cap, token cap, output tokens, tool timeout, seed, B top-k and score floor, LC scope and prompt cap, kept tool results) are stored on the run (`runs.settings`, NULL for older runs) and are what the worker uses, so every result says what produced it (note 13, items 58–59) |
| 88 | When code ends a check as needs review although the model submitted a valid finding (cap hit, failed quotes, too few searches), the model's status is kept as `findings.proposed_status`; it is information, not a status |
| 89 | Model responses are stored provider-neutrally in `llm_calls.response`; a replay client answers a new run from a recorded one by request fingerprint, for offline demos and free regression tests; any prompt or tool-result change shows as a miss |
| 90 | Gemini is a second provider behind `LLMClient`: `provider` per model key; the SDK reads its own key or Vertex AI settings; thought signatures ride on `ToolCall` but stay out of fingerprints and stored responses; only the first function call is kept; 401 / 402 / 403 fail fast. Offline tests only until a real key is available |
| 91 | A run stops (`failed` / `llm_unavailable`) after 3 checks in a row end with model retries exhausted; finished findings stay; no automatic resume (note 13, item 28; design 11.5 #16) |
| 92 | Pages with no readable text are derived from stored units (no paragraph or table-row unit on that page) and shown on the pack, in the API and in exports; the parser is unchanged and the agent's tools are not told yet (note 13, items 3 and 49) |
| 93 | Checks have a shape: `present` (G1–G2, S1–S5, R1, M1–M3, A4), `absent` (A1) or `every` (A2, A3), and may have a precondition (A2: the annual report describes a weather-related financial effect). New statuses: `no_issue_found` and `issue_found` for absent/every checks, `not_applicable` when a precondition fails. A1 follows REP 839 literally (no forward-looking exception); an impermissible disclaimer is the evidence of `issue_found`, which removes the clash between A1's `does_not_count` and the system prompts (Christy, 17 Dec) |
| 94 | Present-shape checks are split into 3–6 numbered elements (required / optional; required = "shall disclose" in AASB S2; materiality not judged). The model answers each element `present` / `absent` / `unclear` with quotes; code computes the status from a decision table; reliefs and preconditions apply per element; `unclear` counts as absent; `proposed_status` keeps the model's view. Reference answers become element-level (Claude labels, Christy spot-checks about 20 rows) (Christy, 17 Dec) |
| 95 | Layer 2 (method S) for A1–A3: a versioned term list per check; code scans every unit of every part and the model classifies the candidates in batches; status per D93; the report states candidates found and classified; candidate recall is measured. S is compared with A/B/C/LC on A1–A3 and is the product default there. Routing of layers 1 and 3 is deferred until a baseline exists on the new metrics; agent coverage by result location (note 13, item 17) follows later as a strict task (Christy, 17 Dec) |
| 96 | Evaluation v2: element-level evidence location (page and unit hit) is the main metric; status agreement is secondary and always shown next to the always-found baseline; evidence-deletion test (remove an element's reference units, expect a flip to absent or unclear); failure-mode breakdown with 3–5 synthetic cases per mode; false-present and miss reported separately; verification (quote found) and validation (evidence meets the element) reported separately; a Hypothesis invariant for quote verification; a memorisation test with no report; 3 repeats with paired per-cell comparison. Test set: 2 new unseen companies labelled after the elements are frozen; if not done by 7 Jan 2027, fall back to stating in the README that the old test set was seen while definitions changed (Christy, 17 Dec) |
| 97 | Work plan from 17 Dec 2026: Codex (`gpt-6.3-astra`, reasoning `high`, ChatGPT login and credits) writes code and tests for T35–T38 and T43; the $100 OpenAI API credit (expires 7 Jan 2027) pays for evaluation runs only; paid runs and Codex only before 20 Dec or on 5–7 Jan (Christy, 17 Dec) |
| 98 | When old tool results are shortened (D59, T30), `read_unit` and `list_documents` results stay in full; only old search results are shortened, and the note no longer suggests reading again. The first real run of T30 (QBE, luna, 17 Dec) cut late-step prompts from about 23k to 8.5k tokens but sent 14 of 15 checks per method to the 20-step cap, with about 40 % of `read_unit` calls re-reading units already read; the larger cause, found after the first T44 run, was the shortened inventory: without the part ids the model sent invalid scopes and about half of its searches came back `bad_args` (T44) |
| 99 | Question-level coverage and review precedence supersede D94 for the next rule version (§16.2). Existing T36 runs and keys retain D94. |

## 16. Check shapes, elements, layer 2 and evaluation v2 (D93–D97, D99)

Decided with Christy on 17 Dec 2026 (design discussion of notes 13, 14 and 16). Built by T35 (shapes and statuses), T36 (elements), T38 (layer 2), T43 (synthetic failure-mode cases) and T37 (evaluation v2).

### 16.1 Shapes and statuses (D93, T35)
- Every check in `checks.yaml` gets `shape`:
  - `present`: the report must contain something. G1, G2, S1–S5, R1, M1, M2, M3, A4.
  - `absent`: the report must not contain something. A1.
  - `every`: every instance of something must meet a condition. A2 (every weather-related financial effect in the annual report has a matching climate risk), A3 (every cross-reference names the document and section and points to an entity-published document).
- A check may have a `precondition` (text the worker must establish first). A2: the annual report or financial statements describe a financial effect of extreme weather or another physical climate event. If the precondition fails, the status is `not_applicable`; the rationale says how this was established, and the "no evidence" coverage rule (D58) applies to that claim.
- Statuses a worker may submit, by shape:

  | Shape | Statuses |
  |---|---|
  | present | `evidence_found`, `partial_evidence`, `no_evidence_found`, `inconsistent` |
  | absent | `no_issue_found`, `issue_found` |
  | every | `no_issue_found`, `issue_found`, `not_applicable` (only if the check has a precondition) |

  Code-set statuses (`needs_review`, `error`, `not_checked`) are unchanged; `proposed_status` (D88) accepts every submittable status.
- `issue_found` needs at least one verified quote: the offending text. For A2 the weather effect is `side_a` and the climate-report text it should match (if any) is `side_b`; a mismatch that used to be `inconsistent` (T1) is now `issue_found`, and the T1 / T5 flags are still recorded in `inconsistencies` but never set `inconsistent` on an absent or every check. `inconsistent` stays for present checks (T3, T4). `no_issue_found` lists what was examined (quotes of the acceptable disclaimers or cross-references); it may have no quotes only when nothing was found, and then D58 coverage applies as for `no_evidence_found`.
- A1 uses the REP 839 literal definition written in the owner's note 12, section 2 (no "limited to forward-looking statements" exception; the "by analogy RG 228" reference is removed). Impermissible wording is the evidence for `issue_found`; it is no longer listed under `does_not_count`, so the check and the system prompts no longer disagree.
- Display: `no_issue_found` "No issue found", `issue_found` "Issue found", `not_applicable` "Not applicable". Salesforce follow-ups (D85) include `issue_found`.
- Answer keys gain `no_issue` and `issue` as expected statuses; `not_applicable` already exists (D71).

### 16.2 Elements and the decision table (D99, supersedes D94 for new rules)

**D99 — accepted 20 Dec 2026, methodology 25.** Retain 15 checks, 60 element IDs and the five answer values. For a positive check, answer independently missing questions by (element ID, question key, object ID). The defaults are `main` and `single`. Only applicable required questions affect coverage. A method choice cannot replace a result. A negative statement answers only its specific question. An immateriality statement does not supply missing values. Apply supported exclusions and reliefs only to their specific objects and questions.

- Expand the expected questions before aggregating. Preserve verified evidence, known gaps and review reasons together. Missing answers, unresolved applicability, incomplete coverage of relevant objects and insufficient search require review. A verified false condition skips only its dependent questions. Keep the existing search sufficiency definition of each method. Candidate checks run after submission, independently of model answers. A keyword hit alone is neither an object nor a submission error.
- Preserve execution errors and unrun checks. For completed checks, confirmed A1–A3 issues or comparable unexplained T3 differences take precedence. Pending review survives either status. Otherwise, unresolved required questions give `needs_review`. With sufficient coverage use D93 for A1–A3. For positive checks, exclude inapplicable questions. All excluded gives `not_applicable`. All remaining present or supported by relief gives `evidence_found`. A mixture of supported and missing questions gives `partial_evidence`, even within one element. All missing gives `no_evidence_found`.
- Phase 1 introduces the contract and pure decision functions only. Activate them with a new version after the submission, verification, persistence and review paths support them. Keep raw model answers separate from post-check results in evaluation. Do not reinterpret legacy data.

**Historical D94 / T36 only (including check set 2026.12.3).** The following element-level aggregation and labelling rules apply only to the old format.
- Each `present` check lists 3–6 elements in `checks.yaml`: `id` (`M3.1` …), `text`, `required: true|false`, optional `precondition`, optional `reliefs` (ids from `allowed_reliefs`). Required means "shall disclose" in AASB S2 (or the law / ASIC source cited); examples and guidance are optional. Materiality is not judged. The element list is written by Claude from the source text and reviewed by Christy. Christy reviewed it on 19 Dec 2026 and kept it strict (60 elements, only A4.2 and A4.3 optional): a `partial_evidence` status means "some listed elements were not found; a reviewer judges whether they matter", not non-compliance.
- The worker submits one answer per element: `present` (with at least one verified quote), `absent`, `unclear`, `relief` (with a relief id and a quote), or `not_applicable` (precondition failed, with rationale). Several elements may use different reliefs (note 13, item 14).
- Status from the answers of required elements, by code: all present or relieved → `evidence_found`; some → `partial_evidence`; none → `no_evidence_found`; all not applicable → `not_applicable`. `unclear` counts as absent for the status and is shown as "unclear". Optional elements never change the status. The model may still give its overall view, stored as `proposed_status` when it differs.
- D58 applies per element: an `absent` answer on a required element needs the check's searches and coverage, otherwise the element becomes `unclear` and the finding `needs_review` with reason `insufficient search`.
- Element answers are stored per finding (table and API shape in the T36 spec) and shown in API, MCP, exports and the UI.
- Reference answers become element-level: per pack, per element, `present | absent | relief | not_applicable`, with evidence (part, pdf_page, quote) for present. Claude labels Wattlebrook and the 4 real companies, starting from the company's own index tables where present (Woodside AASB S2 index, CBA appendix section 7); Christy spot-checks about 20 rows; the key is then frozen. Labelling rules (Christy, 19 Dec 2026): (1) an explicit statement that the entity assessed the matter and found none or nothing material counts as present for that element; a silent omission does not; (2) an element whose main substance is disclosed but one sub-item is missing is present with `unsure: true` and a comment naming the missing sub-item; absent only when the substance is missing.

### 16.3 Layer 2 for A1–A3: method S (D95, T38)
- Each absent/every check has a `terms` list in `checks.yaml`, versioned with the check set.
- Code scans every paragraph and table-row unit of every part of every document in the pack (not only the sustainability part) and takes units containing a term as candidates.
- The model classifies candidates in batches (default 20 per call):
  - A1: does this disclaimer apply to the sustainability report; is it type (1) "do not rely", type (2) "no responsibility or warranty for accuracy", or acceptable.
  - A2: is this a financial effect of a weather or physical climate event; if yes, the matching physical risk is looked up in the sustainability part.
  - A3: is this a cross-reference for mandatory information; does it name the document and section or page; is the target entity-published.
- Status per §16.1. The finding states "N candidates found, N classified"; a per-check candidate cap (default 400; the largest real count on 17 Dec was 257, CBA A3) applies, and hitting it is stated, never silent.
- Evaluation reports candidate recall: the share of reference evidence units that were candidates; a low value means the term list needs more words.
- S is a fifth method in `run_eval`, used for A1–A3 only and compared with A, B, C and LC there; the product default for A1–A3 is S.
- Layer 1 (LC for in-section present checks) and layer 3 (agent for cross-document or unclear cases) are not routed automatically until a baseline on the new metrics exists. Agent coverage counted by where results landed, search totals and page-range search (note 13, items 2, 16, 17) follow as strict tasks after T37.

### 16.4 Evaluation v2 (D96, T37 and T43)
- Main metric: element-level evidence location. For each `present` reference element, did the system cite a unit on a reference page (page hit) or the reference unit itself (unit hit). The always-found baseline scores 0 here because it cites nothing.
- Status agreement stays as a secondary metric and is always shown with the always-found baseline.
- Errors are split: false present (system says present or no issue; reference says absent or issue) and miss (the reverse), reported separately.
- Verification (each quote found verbatim, already enforced) and validation (the evidence actually meets the element; later measured by the LLM judge, T41) are reported separately. Citations not in the reference key are not counted as wrong (note 13, item 39).
- Evidence-deletion test: remove an element's reference units from the index (for LC, from the prompt text) and rerun that check; the element should flip to absent or unclear. Report the flip rate per method.
- Failure modes, each with 3–5 targeted synthetic cases in Wattlebrook (T43) and a separate rate in the report: missed requirement; wording trusted without data; information found in only one place; evidence found but no conclusion; steered by injected instructions (existing hard gate); contradictory statements. T43 also removes the G2 ambiguity and adds 2–3 unambiguous "really absent" elements (note 13, item 41).
- Property test (Hypothesis): every quote that passes verification occurs verbatim in the source text.
- Memorisation test: ask the model about 5–10 elements of real companies without the report; report how many it answers correctly.
- Each method runs 3 times; methods are compared cell by cell (paired), with p-values reported whether or not significant.
- Test set: once the elements and key are frozen, 2 new companies (different industries, not seen before) are labelled the same way and run once. If this is not done by 7 Jan 2027, the README states that the old test set (IAG, Woodside, CBA) was seen while definitions changed, and all real-company results are called development results.

### 16.5 Work plan (D97)
- Codex runs `gpt-6.3-astra` with `model_reasoning_effort=high`, logged in with Christy's ChatGPT account; it writes code and tests together. Usage is recorded as Codex credits, not priced from `config/models.yaml`.
- The $100 OpenAI API credit (expires 7 Jan 2027) pays for the project's own runs only.
- Christy is away 20 Dec 2026 – 5 Jan 2027: no Claude, OpenAI or Codex use then. Paid runs and Codex runs happen before 20 Dec or on 5–7 Jan.
