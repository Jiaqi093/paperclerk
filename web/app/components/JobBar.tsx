"use client";

// Under the nav, on every page: the job running now (a scan, or a read with its cost so far and
// a Stop button), what's queued, and how the last job that ran here ended. Polls quickly while
// something runs, slowly otherwise (a read started from the command line shows up too).

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  ACTIVE,
  api,
  ApiError,
  JOBS_CHANGED,
  REVIEW_CHANGED,
  type Job,
  type ReadResult,
} from "@/lib/api";

const FAST_MS = 1000;
const SLOW_MS = 5000;

function verb(job: Job): string {
  return job.kind === "extract" ? "Read" : "Scan";
}

function money(usd: number | null | undefined): string {
  return `$${(usd ?? 0).toFixed(usd != null && usd < 0.1 ? 4 : 2)}`;
}

const SHOW_WAIT_S = 5; // a read usually takes a few seconds: say so only past this
const SLOW_S = 30;

// How long a read has been on its file: a model call can take a minute when the API is slow,
// and a bar that doesn't move looks stuck. Ticks every second on its own.
function Waiting({ since }: { since: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);
  const started = Date.parse(since);
  if (Number.isNaN(started)) return null;
  const s = Math.max(0, Math.round((now - started) / 1000));
  if (s < SHOW_WAIT_S) return null;
  return (
    <span className={s >= SLOW_S ? "text-amber-700" : "text-zinc-500"}>
      waiting for Claude {s} s{s >= SLOW_S ? " (Claude is slow right now; it carries on)" : ""}
    </span>
  );
}

function Running({ job, onStop }: { job: Job; onStop: (job: Job) => void }) {
  const queued = job.status === "queued";
  const read = job.kind === "extract";
  const pct = job.total ? Math.round((job.done / job.total) * 100) : null;
  return (
    <div className="flex flex-wrap items-center gap-3">
      <span className="font-medium">
        {queued ? "Waiting to " : ""}
        {read ? (queued ? "read" : "Reading") : queued ? "scan" : "Scanning"}
      </span>
      {!queued && (
        <>
          {read && job.total === null ? (
            <span>starting…</span>
          ) : job.total !== null ? (
            <span className="flex items-center gap-2">
              <span
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={job.total}
                aria-valuenow={job.done}
                aria-label={read ? "Documents read" : "Files scanned"}
                className="h-1.5 w-32 overflow-hidden rounded bg-blue-100"
              >
                <span className="block h-full bg-blue-600" style={{ width: `${pct ?? 0}%` }} />
              </span>
              {job.done}/{job.total}
            </span>
          ) : (
            <span>{job.done} files</span>
          )}
          {job.current && (
            <span className="max-w-xs truncate text-zinc-500" title={job.current}>
              {job.current.split("/").pop()}
            </span>
          )}
          {read && job.current_since && <Waiting key={job.current_since} since={job.current_since} />}
          {read && <span className="text-zinc-500">{money(job.cost_usd)} so far</span>}
        </>
      )}
      {(read || queued) && (
        <button
          onClick={() => onStop(job)}
          disabled={job.stop_requested}
          className="rounded border border-zinc-300 px-2 py-0.5 text-xs hover:bg-white disabled:opacity-60"
          title={read && !queued ? "Stops after the document it's reading" : "Drop it from the queue"}
        >
          {job.stop_requested ? "Stopping…" : queued ? "Cancel" : "Stop"}
        </button>
      )}
    </div>
  );
}

function Finished({ job, onClose }: { job: Job; onClose: () => void }) {
  let text: React.ReactNode;
  let tone = "text-zinc-700";
  const spent = job.kind === "extract" && job.cost_usd ? `; cost ${money(job.cost_usd)}` : "";
  if (job.status === "failed") {
    tone = "text-red-700";
    text = `${verb(job)} failed: ${job.error ?? "unknown error"}${spent}.`;
  } else if (job.status === "stopped" && !job.result) {
    text = `${verb(job)} cancelled.`;
  } else if (job.status === "interrupted" && !job.result) {
    text = `${verb(job)} interrupted (the app or command stopped)${spent}. Start it again to go on.`;
  } else if (job.kind === "scan") {
    const r = job.result as { new: number; updated: number; to_read: number } | null;
    text = r
      ? `Scan done: ${r.new} new, ${r.updated} updated.` +
        (r.to_read > 0 ? ` ${r.to_read} document(s) wait to be read.` : "")
      : "Scan done.";
  } else {
    const r = job.result as ReadResult | null;
    const how =
      job.status === "stopped"
        ? "Read stopped"
        : job.status === "interrupted"
          ? "Read interrupted"
          : "Read done";
    text = r ? (
      <>
        {how}: {r.read} read, {r.accepted} into the library,{" "}
        {r.review > 0 ? (
          <Link href="/review" className="text-blue-600 hover:underline">
            {r.review} for review
          </Link>
        ) : (
          "0 for review"
        )}
        {r.failed > 0 && `, ${r.failed} failed`}, cost {money(r.cost_usd)}.
        {r.stopped && job.status === "done" && (
          <span className="ml-1 text-amber-700">
            Stopped early: {r.stopped.replace(/[.]$/, "")}.
          </span>
        )}
      </>
    ) : (
      `${how}.`
    );
  }
  return (
    <div className={`flex items-center gap-3 ${tone}`}>
      <span>{text}</span>
      <button onClick={onClose} className="text-xs text-zinc-500 hover:underline" aria-label="Dismiss">
        ✕
      </button>
    </div>
  );
}

export default function JobBar() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [finished, setFinished] = useState<Job | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [announce, setAnnounce] = useState(""); // for screen readers: starts and ends only
  const watching = useRef<Set<number>>(new Set()); // active jobs seen here, to report their end
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const latest = useRef(0); // the newest poll: an older answer arriving late is dropped
  const alive = useRef(true);

  const poll = useCallback(async () => {
    if (timer.current) clearTimeout(timer.current);
    const mine = ++latest.current;
    let list: Job[] | null = null;
    try {
      list = await api.jobs(10);
    } catch {
      // the pages say when the backend can't be reached
    }
    if (!alive.current || mine !== latest.current) return; // a newer poll carries on
    let changed = false;
    if (list) {
      setJobs(list);
      for (const job of list) {
        if (ACTIVE(job)) {
          if (!watching.current.has(job.id)) {
            watching.current.add(job.id);
            changed = true; // new here (maybe started from the command line): pages update
            setAnnounce(`${verb(job)} ${job.status === "queued" ? "queued" : "started"}`);
          }
        } else if (watching.current.has(job.id)) {
          watching.current.delete(job.id);
          setFinished(job);
          setAnnounce(`${verb(job)} ${job.status === "done" ? "finished" : job.status}`);
          changed = true;
        }
      }
    }
    const active = list?.some(ACTIVE) ?? false;
    timer.current = setTimeout(() => void poll(), active ? FAST_MS : SLOW_MS);
    if (changed) {
      window.dispatchEvent(new Event(JOBS_CHANGED)); // once per poll, however many changed
      window.dispatchEvent(new Event(REVIEW_CHANGED));
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    void poll();
    // A job started on a page: look at once (finished jobs also send it; that's harmless).
    const now = (e: Event) => {
      const started = (e as CustomEvent<{ started?: number }>).detail?.started;
      if (started !== undefined) watching.current.add(started);
      void poll();
    };
    window.addEventListener(JOBS_CHANGED, now);
    return () => {
      alive.current = false;
      window.removeEventListener(JOBS_CHANGED, now);
      if (timer.current) clearTimeout(timer.current);
    };
  }, [poll]);

  async function stop(job: Job) {
    setProblem(null);
    try {
      await api.stopJob(job.id);
    } catch (e) {
      setProblem(e instanceof ApiError && e.detail ? e.detail : String(e));
    }
    void poll();
  }

  const active = jobs.filter(ACTIVE);
  const live = (
    <p className="sr-only" role="status">
      {announce}
    </p>
  );
  const showBar = active.length > 0 || !!finished || !!problem;
  const running = active.find((j) => j.status === "running");
  const queued = active.filter((j) => j.status === "queued");
  // The announcer stays in one place, so a screen reader hears its text change.
  return (
    <>
      {live}
      {showBar && (
    <div className="space-y-1 border-b border-blue-100 bg-blue-50 px-6 py-2 text-sm">
      {running && <Running job={running} onStop={stop} />}
      {queued.map((j) => (
        <Running key={j.id} job={j} onStop={stop} />
      ))}
      {finished && active.length === 0 && (
        <Finished job={finished} onClose={() => setFinished(null)} />
      )}
      {problem && <p className="text-red-700">{problem}</p>}
    </div>
      )}
    </>
  );
}
