"use client";

// "N documents wait to be read, about $x": reading costs money, so it never starts on its own.
// One click shows what it will cost; a second starts it (above confirm_above_usd the button
// says the amount). Exactly the documents counted here are read, at no more than this cost.

import { useCallback, useEffect, useRef, useState } from "react";
import { ACTIVE, api, ApiError, JOBS_CHANGED, jobStarted, type Estimate } from "@/lib/api";

function money(usd: number): string {
  if (usd === 0) return "nothing (read before)";
  return `$${usd.toFixed(usd < 0.1 ? 4 : 2)}`;
}

export default function ReadPrompt() {
  const [est, setEst] = useState<Estimate | null>(null);
  const [reading, setReading] = useState(false); // a read is queued or running
  const [asking, setAsking] = useState(false);
  const [starting, setStarting] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const shown = useRef<string | null>(null); // the estimate on screen, to see if it changed

  const load = useCallback(async () => {
    try {
      const [e, jobs] = await Promise.all([api.estimate(), api.jobs(10)]);
      const key = `${e.doc_ids.join(",")}|${e.usd}`;
      if (shown.current !== null && shown.current !== key) {
        // Other documents or another cost now: "Start" must be asked again, for the new one.
        setAsking(false);
      }
      shown.current = key;
      setEst(e);
      setReading(jobs.some((j) => j.kind === "extract" && ACTIVE(j)));
    } catch {
      setEst(null); // the page says when the backend can't be reached
    }
  }, []);

  useEffect(() => {
    void load();
    const reload = () => {
      setProblem(null);
      void load();
    };
    window.addEventListener(JOBS_CHANGED, reload);
    return () => window.removeEventListener(JOBS_CHANGED, reload);
  }, [load]);

  async function start() {
    if (!est || starting) return;
    setStarting(true);
    setProblem(null);
    try {
      jobStarted(await api.startRead(est, est.needs_confirm));
      setAsking(false);
    } catch (e) {
      // 409: the cost went up, or a read is already running: show it and the new estimate.
      setProblem(e instanceof ApiError && e.detail ? e.detail : String(e));
      setAsking(false);
      void load();
    } finally {
      setStarting(false);
    }
  }

  if (!est || est.count === 0 || reading) {
    return problem ? <p className="mt-3 text-sm text-red-600">{problem}</p> : null;
  }
  return (
    <div className="mt-3 rounded-md border border-amber-200 bg-amber-50 p-3 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <span>
          <strong>{est.count}</strong> document{est.count === 1 ? "" : "s"} wait
          {est.count === 1 ? "s" : ""} to be read by Claude, about <strong>{money(est.usd)}</strong>.
        </span>
        {!asking && (
          <button
            onClick={() => setAsking(true)}
            className="rounded-md bg-blue-600 px-3 py-1 font-medium text-white hover:bg-blue-700"
          >
            Read them
          </button>
        )}
      </div>
      {asking && (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {est.needs_confirm && (
            <span className="text-amber-800">
              That&apos;s above your confirm limit of {money(est.confirm_above_usd)}.
            </span>
          )}
          <button
            onClick={() => void start()}
            disabled={starting}
            className="rounded-md bg-blue-600 px-3 py-1 font-medium text-white hover:bg-blue-700 disabled:opacity-60"
          >
            {starting
              ? "Starting…"
              : est.needs_confirm
                ? `Yes, spend about ${money(est.usd)}`
                : `Start reading (about ${money(est.usd)})`}
          </button>
          <button onClick={() => setAsking(false)} className="text-zinc-600 hover:underline">
            Cancel
          </button>
        </div>
      )}
      {problem && <p className="mt-2 text-red-600">{problem}</p>}
    </div>
  );
}
