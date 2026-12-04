# Climate Disclosure Agent

[![ci](https://github.com/LiChenyang-GZ/climate-disclosure-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/LiChenyang-GZ/climate-disclosure-agent/actions/workflows/ci.yml)

Since 2025, large Australian companies must publish climate disclosures under the AASB S2 standard. Reviewing one means reading a 200-page annual report against dozens of requirements, and the relevant facts can sit anywhere in it. It is slow, manual work: even the regulator, ASIC, reviewed only 40 of the first 312 reports.

Climate Disclosure Agent does the first pass. It finds the evidence for each requirement, cites the file, page and exact quote, and sends anything uncertain to a person, so reviewers spend their time on judgement instead of searching. One run of all 15 checks over a company's annual report takes about two minutes and costs about $0.30 in model fees. It supports a review and never says whether a company is compliant.

<!-- Screenshot goes here once the report page is built. -->

## How it works

1. **Upload** a company's published annual report and any supporting documents (PDF, Word, Excel).
2. **Parse.** Pages are split into paragraphs and table rows that keep their page number and section, then indexed for keyword and vector search.
3. **Check.** [15 checks](src/cda/checks/checks.yaml) from AASB S2 and ASIC's 2026 review run in parallel. Each is a small agent that searches, reads, and submits a finding with quotes.
4. **Verify.** Code checks every quote against the source, sets the final status, and flags figures that differ between documents.
5. **Review.** A person reviews the uncertain findings. Results export to Markdown, JSON or CSV.

An MCP server exposes the same functions, so Claude Desktop or Claude Code can search a pack and run checks.

## Design highlights

- **The model finds evidence; code decides.** A quote that is not word for word in the cited text is rejected. "No evidence found" is only accepted after enough distinct searches across every document; otherwise the finding goes to a person.
- **Access control the model can't bypass.** Each user only sees their own team's packs. This is enforced by Postgres row-level security and a read-only database role for the agent's tools, not by instructions in the prompt.
- **Document text is data.** The agent's tools are read-only and every finding must pass quote verification, which limits what instructions hidden in a report can do.
- **Bounded cost.** Step and token caps per check and a budget per run.
- **Reproducible runs.** Each run records its model, retrieval method, check-set version and prompt hash, and model responses can be replayed offline.

## Architecture

```mermaid
flowchart LR
    B["Browser<br/>Next.js"] --> API["FastAPI"]
    C["Claude Desktop / Code"] --> MCP["MCP server"]
    API --> DB[("PostgreSQL + pgvector")]
    MCP --> DB
    DB -->|"queued runs"| W["Worker<br/>LangGraph"]
    W -->|"progress events"| DB
    W --> L["OpenAI / Gemini"]
    API -.->|"live progress (SSE)"| B
```

The API only queues a run; a background worker picks it up, runs the checks (at most 5 at a time) and streams progress back through Postgres. If the worker stops, the run resumes from its last checkpoint. Postgres holds everything: document text, search indexes, vectors, findings and reviews. More detail in [`specs/02-design.md`](specs/02-design.md).

## Tech stack

Python 3.12 · FastAPI · PostgreSQL 16 + pgvector · SQLAlchemy · LangGraph · OpenAI and Gemini APIs · PyMuPDF · Next.js · TypeScript · Tailwind CSS · MCP · Docker Compose · GitHub Actions

Checked with mypy `--strict`, ruff, 1,200+ pytest tests and Playwright. Tests never call a real model.

## Run it locally

You need Docker, [uv](https://docs.astral.sh/uv/) and Node.js.

```bash
cp .env.example .env
# In .env set DATABASE_URL=postgresql+asyncpg://cda:cda@localhost:5433/cda
# and OPENAI_API_KEY, or CDA_FAKE_LLM=1 to use a scripted fake model

docker compose up -d db migrate       # Postgres on port 5433, with migrations
uv sync
uv run python -m cda.api.seed         # demo users
uv run uvicorn cda.api.app:app --port 8000
uv run python -m cda.runner.main      # second terminal
cd web && npm ci && npm run dev       # third terminal: http://localhost:3000
```

Switch between the demo users `sarah` (lead) and `alex` (analyst) in the top bar. There is no real login.

## Status

Backend, checks, API, MCP server and evaluation harness are done. The web UI covers packs, upload, starting a check and live progress; the report and review pages are in progress. Local only, no cloud deployment.
