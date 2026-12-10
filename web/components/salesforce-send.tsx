"use client";

import { useCallback, useState } from "react";

import {
  ApiError,
  api,
  type SalesforceCase,
  type SalesforceCases,
  type SalesforcePushResult,
} from "@/lib/api";

/** POST /runs/{id}/salesforce/cases; the API only creates the Cases that are missing (D85). */
export function useSalesforcePush(runId: string, onDone: () => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, SalesforcePushResult>>({});

  const push = useCallback(async () => {
    setBusy(true);
    setError(null);
    let list: SalesforcePushResult[] = [];
    try {
      list = (await api<{ results: SalesforcePushResult[] }>(`/runs/${runId}/salesforce/cases`, {
        method: "POST",
      })).results;
    } catch (failure) {
      const e = failure instanceof ApiError ? failure : null;
      if (e && Array.isArray(e.body.results)) list = e.body.results as SalesforcePushResult[];
      if (e?.code === "salesforce_limit") setError("Salesforce API limit reached. Try again later.");
      else setError(e && e.status !== 0 ? e.message : "Couldn't reach Salesforce. Try again.");
    }
    setResults(Object.fromEntries(list.map((r) => [r.finding_id, r])));
    setBusy(false);
    onDone();
  }, [runId, onDone]);

  return { busy, error, results, push };
}

function disabledReason(cases: SalesforceCases): string | null {
  if (cases.ready) return null;
  if (cases.reason === "not_configured") return "Connect Salesforce in Settings first";
  if (cases.reason === "not_linked") return "Link this pack to a Salesforce account first";
  if (cases.findings.length === 0) return "No findings need a case";
  return "Every follow-up already has a case";
}

/** Send to Salesforce (PRD 6.10): lead only; confirm lists how many Cases will be created. */
export function SalesforceButton({
  cases,
  accountName,
  busy,
  onConfirm,
}: {
  cases: SalesforceCases;
  accountName: string | null;
  busy: boolean;
  onConfirm: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const reason = disabledReason(cases);
  const missing = cases.findings.filter((f) => !f.case_id).length;

  return (
    <div className="relative">
      {/* A disabled button gets no hover events, so the tooltip sits on a wrapper. */}
      <span title={reason ?? undefined} data-testid="salesforce-send-wrap">
        <button
          onClick={() => setConfirming(true)}
          disabled={reason !== null || busy}
          className="rounded border border-slate-300 px-4 py-2 text-sm disabled:cursor-not-allowed disabled:opacity-50"
        >
          {busy ? "Sending…" : "Send to Salesforce"}
        </button>
      </span>
      {confirming && (
        <div
          role="alertdialog"
          aria-labelledby="sf-confirm"
          className="absolute right-0 z-10 mt-1 w-72 rounded border border-slate-300 bg-white p-4 text-sm shadow"
        >
          <p id="sf-confirm">
            Create {missing} case{missing === 1 ? "" : "s"} on {accountName ?? "the linked account"}?
          </p>
          <div className="mt-2 flex gap-3">
            <button
              className="rounded bg-slate-900 px-3 py-1 font-medium text-white"
              onClick={() => {
                setConfirming(false);
                onConfirm();
              }}
            >
              Create cases
            </button>
            <button className="underline" onClick={() => setConfirming(false)}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

/** The Salesforce cell of one report row: the Case number, or a failure with Retry. */
export function CaseCell({
  found,
  result,
  canRetry,
  busy,
  onRetry,
}: {
  found: SalesforceCase | undefined;
  result: SalesforcePushResult | undefined;
  canRetry: boolean;
  busy: boolean;
  onRetry: () => void;
}) {
  const created = found?.case_id ? found : result?.case_id ? result : undefined;
  if (created) {
    const label = created.case_number ?? "Case";
    return created.case_url ? (
      <a href={created.case_url} target="_blank" rel="noreferrer" className="underline">
        {label}
      </a>
    ) : (
      <span>{label}</span>
    );
  }
  if (result?.result === "failed") {
    return (
      <span className="text-red-800">
        Failed to create case
        {canRetry && (
          <button className="ml-2 underline disabled:opacity-50" onClick={onRetry} disabled={busy}>
            Retry
          </button>
        )}
      </span>
    );
  }
  return <span className="text-slate-400">—</span>;
}
