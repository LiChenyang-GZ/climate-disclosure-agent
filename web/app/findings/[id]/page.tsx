"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect } from "react";

import { useUser } from "@/components/user-context";
import { findingLabel } from "@/lib/report";
import { useLoad } from "@/lib/use-load";

interface FindingSummary {
  id: string;
  run_id: string;
  check_id: string;
  status: string;
}

// Placeholder until U5 (paused until the design discussion settles the finding shape).
export default function FindingPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const { handle, setFlash } = useUser();
  const finding = useLoad<FindingSummary>(`/findings/${id}`, handle);

  const denied = finding.state === "error" && finding.error.status === 404;
  useEffect(() => {
    if (denied) {
      setFlash(`You don't have access to that page as ${handle}.`);
      router.replace("/");
    }
  }, [denied, handle, router, setFlash]);

  if (finding.state === "loading" || denied) {
    return <div aria-busy="true" className="h-24 animate-pulse rounded bg-slate-200" />;
  }
  if (finding.state === "error") {
    return (
      <div role="alert" className="rounded border border-red-200 bg-red-50 p-4 text-red-900">
        <p>Couldn&apos;t load this finding.</p>
        <button className="mt-2 underline" onClick={finding.reload}>
          Retry
        </button>
      </div>
    );
  }
  const f = finding.data;
  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">
        {f.check_id} · {findingLabel(f.status)}
      </h1>
      <p className="text-slate-600">The finding detail and review page isn&apos;t built yet.</p>
      <Link href={`/runs/${f.run_id}/report`} className="underline">
        Back to the report
      </Link>
    </section>
  );
}
