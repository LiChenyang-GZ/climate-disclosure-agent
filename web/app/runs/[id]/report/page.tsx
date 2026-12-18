"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { ExportMenu } from "@/components/export-menu";
import { CaseCell, SalesforceButton, useSalesforcePush } from "@/components/salesforce-send";
import { useUser } from "@/components/user-context";
import type { FindingRow, PackDetail, RunDetail, SalesforceCases } from "@/lib/api";
import { METHOD, elapsed, fy, usd } from "@/lib/format";
import {
  DISCLAIMER,
  findingLabel,
  reportStatus,
  reviewLabel,
  runRows,
  sourceLabel,
  summary,
} from "@/lib/report";
import { runError, stoppedByBudget } from "@/lib/run-progress";
import { useLoad } from "@/lib/use-load";

const POLL_MS = 5000;

export default function ReportPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const { handle, setFlash } = useUser();
  const run = useLoad<RunDetail>(`/runs/${id}`, handle);
  const findings = useLoad<FindingRow[]>(`/runs/${id}/findings`, handle);

  const denied =
    (run.state === "error" && run.error.status === 404) ||
    (findings.state === "error" && findings.error.status === 404);
  useEffect(() => {
    if (denied) {
      setFlash(`You don't have access to that page as ${handle}.`);
      router.replace("/");
    }
  }, [denied, handle, router, setFlash]);

  const reloadRun = run.reload;
  const reloadFindings = findings.reload;
  const refresh = useCallback(() => {
    reloadRun();
    reloadFindings();
  }, [reloadRun, reloadFindings]);

  // PRD 6.6: while the check runs, show what has finished and keep it current.
  const status = run.state === "ok" ? run.data.status : null;
  const inProgress = status === "queued" || status === "running";
  useEffect(() => {
    if (!inProgress) return;
    const timer = setInterval(refresh, POLL_MS);
    return () => clearInterval(timer);
  }, [inProgress, refresh]);

  if (run.state === "loading" || findings.state === "loading" || denied) {
    return <div aria-busy="true" className="h-24 animate-pulse rounded bg-slate-200" />;
  }
  if (run.state === "error" || findings.state === "error") {
    return (
      <div role="alert" className="rounded border border-red-200 bg-red-50 p-4 text-red-900">
        <p>Couldn&apos;t load this report.</p>
        <button className="mt-2 underline" onClick={refresh}>
          Retry
        </button>
      </div>
    );
  }
  return <Report run={run.data} findings={findings.data} />;
}

function Report({ run, findings }: { run: RunDetail; findings: FindingRow[] }) {
  const { handle, me } = useUser();
  const pack = useLoad<PackDetail>(`/packs/${run.pack_id}`, handle);
  const cases = useLoad<SalesforceCases>(`/runs/${run.id}/salesforce/cases`, handle);
  const reloadCases = cases.reload;
  const sf = useSalesforcePush(run.id, reloadCases);
  const [filter, setFilter] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const isLead = me?.role === "lead";
  const running = run.finished_at === null && run.started_at !== null;
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);

  const company = pack.state === "ok" ? `${pack.data.company} · ${fy(pack.data.reporting_year)}` : "";
  const failure = runError(run);

  if (failure) {
    return (
      <section className="space-y-4">
        <h1 className="text-2xl font-semibold">Report</h1>
        {company && <p className="text-slate-600">{company}</p>}
        <div role="alert" className="rounded border border-red-200 bg-red-50 p-4 text-red-900">
          <p className="font-medium">This check failed.</p>
          <p className="mt-1">{failure}</p>
          <Link href={`/packs/${run.pack_id}`} className="mt-3 inline-block font-medium underline">
            Start a new check
          </Link>
        </div>
      </section>
    );
  }

  const rows = runRows(run, findings);
  const chips = summary(rows);
  const shown = filter ? rows.filter((r) => r.status === filter) : rows;
  const inProgress = run.status === "queued" || run.status === "running";
  const started = run.started_at ? Date.parse(run.started_at) : null;
  const finished = run.finished_at ? Date.parse(run.finished_at) : null;
  const caseByFinding = new Map(
    (cases.state === "ok" ? cases.data.findings : []).map((c) => [c.finding_id, c]),
  );
  const showCases =
    caseByFinding.size > 0 &&
    ([...caseByFinding.values()].some((c) => c.case_id) || Object.keys(sf.results).length > 0);

  return (
    <section className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">Report</h1>
          <p className="mt-1 text-slate-600">
            {company && <span data-testid="report-company">{company} · </span>}
            <Link href={`/packs/${run.pack_id}`} className="underline">
              Back to pack
            </Link>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <span
            data-testid="report-status"
            className={`rounded px-2 py-1 text-sm ${run.status === "final" ? "bg-emerald-100 text-emerald-900" : "bg-amber-100 text-amber-900"}`}
          >
            {reportStatus(run, rows)}
          </span>
          {isLead && cases.state === "ok" && (
            <SalesforceButton
              cases={cases.data}
              accountName={pack.state === "ok" ? (pack.data.salesforce_account?.name ?? null) : null}
              busy={sf.busy}
              onConfirm={sf.push}
            />
          )}
          <ExportMenu runId={run.id} />
        </div>
      </div>

      <p data-testid="disclaimer" className="rounded bg-slate-100 p-3 text-sm text-slate-700">
        {DISCLAIMER}
      </p>

      {inProgress && (
        <p role="status" className="rounded bg-sky-50 p-3 text-sm text-sky-900">
          Check in progress. Finished checks are shown below.{" "}
          <Link href={`/runs/${run.id}`} className="font-medium underline">
            Follow the progress
          </Link>
        </p>
      )}
      {run.status === "cancelled" && (
        <p role="status" className="rounded bg-amber-50 p-3 text-sm text-amber-900">
          This check was cancelled. Unfinished checks are marked Not checked.
        </p>
      )}
      {stoppedByBudget(run, findings) && (
        <p role="status" className="rounded bg-amber-50 p-3 text-sm text-amber-900">
          The check reached its budget. Unfinished checks are marked Not checked; finished results are kept.
        </p>
      )}
      {sf.error && (
        <p role="alert" className="rounded bg-red-50 p-3 text-sm text-red-900">
          {sf.error}
        </p>
      )}

      <dl className="grid grid-cols-2 gap-4 rounded border border-slate-200 p-4 text-sm sm:grid-cols-4">
        <Fact label="Check set" value={run.check_set_version ?? "—"} />
        <Fact label="Method" value={run.method in METHOD ? METHOD[run.method as keyof typeof METHOD] : run.method} />
        <Fact label="Model" value={run.model ? `${run.model_key} (${run.model})` : run.model_key} />
        <Fact label="Started by" value={run.created_by_name ?? run.created_by_handle ?? "—"} />
        <Fact
          label="Started"
          value={
            run.started_at
              ? new Date(run.started_at).toLocaleString("en-AU", { dateStyle: "medium", timeStyle: "short" })
              : "Not started"
          }
        />
        <Fact label="Duration" value={started ? elapsed((finished ?? now) - started) : "—"} />
        <Fact label="Tokens" value={(run.tokens_in + run.tokens_out).toLocaleString("en-AU")} />
        <Fact label="Cost" value={usd(run.spent_usd)} testId="report-cost" />
      </dl>

      <div className="flex flex-wrap gap-2" aria-label="Filter by status">
        <button
          aria-pressed={filter === null}
          onClick={() => setFilter(null)}
          className={chipClass(filter === null)}
        >
          All {rows.length}
        </button>
        {chips.map(({ status, count }) => (
          <button
            key={status}
            aria-pressed={filter === status}
            onClick={() => setFilter(filter === status ? null : status)}
            className={chipClass(filter === status)}
          >
            {findingLabel(status)} {count}
          </button>
        ))}
      </div>

      <table className="w-full text-left text-sm">
        <thead className="border-b border-slate-200 text-slate-500">
          <tr>
            <th className="py-2 pr-4">Check</th>
            <th className="py-2 pr-4">Requirement</th>
            <th className="py-2 pr-4">Source</th>
            <th className="py-2 pr-4">Status</th>
            <th className="py-2 pr-4">Evidence</th>
            <th className="py-2 pr-4">Review</th>
            {showCases && <th className="py-2">Salesforce case</th>}
          </tr>
        </thead>
        <tbody>
          {shown.map((row) => (
            <tr key={row.check_id} data-testid="report-row" className="border-b border-slate-100 align-top">
              <td className="py-2 pr-4 font-mono">
                {row.id ? (
                  <Link href={`/findings/${row.id}`} className="underline">
                    {row.check_id}
                  </Link>
                ) : (
                  row.check_id
                )}
              </td>
              <td className="py-2 pr-4">
                {row.id ? (
                  <Link href={`/findings/${row.id}`} className="hover:underline">
                    {row.title}
                  </Link>
                ) : (
                  row.title
                )}
              </td>
              <td className="py-2 pr-4">{sourceLabel(row.source)}</td>
              <td className="py-2 pr-4">
                <span className={row.status === "error" ? "font-medium text-red-800" : undefined}>
                  {findingLabel(row.status)}
                </span>
                {row.elements_required != null && (
                  <span className="ml-2 whitespace-nowrap text-xs text-slate-600" title="Required elements met">
                    {row.elements_met}/{row.elements_required}
                  </span>
                )}
                {row.proposed_status && (
                  <span className="block text-xs text-slate-500">model: {findingLabel(row.proposed_status)}</span>
                )}
                {row.relief_applied && <span className="block text-xs text-slate-500">Relief applied</span>}
              </td>
              <td className="py-2 pr-4">{row.evidence_count ?? 0}</td>
              <td className="py-2 pr-4">{reviewLabel(row)}</td>
              {showCases && (
                <td className="py-2">
                  {row.id && caseByFinding.has(row.id) ? (
                    <CaseCell
                      found={caseByFinding.get(row.id)}
                      result={sf.results[row.id]}
                      canRetry={isLead}
                      busy={sf.busy}
                      onRetry={sf.push}
                    />
                  ) : null}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
      {shown.length === 0 && <p className="text-sm text-slate-500">No checks with this status.</p>}
    </section>
  );
}

function chipClass(active: boolean): string {
  return `rounded-full border px-3 py-1 text-sm ${active ? "border-slate-900 bg-slate-900 text-white" : "border-slate-300"}`;
}

function Fact({ label, value, testId }: { label: string; value: string; testId?: string }) {
  return (
    <div>
      <dt className="text-slate-500">{label}</dt>
      <dd data-testid={testId}>{value}</dd>
    </div>
  );
}
