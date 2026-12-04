"use client";

// "Review (n)" in the nav: how many documents wait for a person. Refreshed when an answer is
// saved here, and every half minute (a run elsewhere may add some).

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, REVIEW_CHANGED } from "@/lib/api";

export default function ReviewCount() {
  const [count, setCount] = useState<number | null>(null);

  useEffect(() => {
    let live = true;
    const refresh = () =>
      api
        .review()
        .then((q) => live && setCount(q.length))
        .catch(() => live && setCount(null));
    void refresh();
    const timer = setInterval(refresh, 30_000);
    window.addEventListener(REVIEW_CHANGED, refresh);
    return () => {
      live = false;
      clearInterval(timer);
      window.removeEventListener(REVIEW_CHANGED, refresh);
    };
  }, []);

  return (
    <Link
      href="/review"
      className="text-blue-600 hover:underline"
      aria-label={count ? `Review, ${count} waiting` : "Review"}
    >
      Review
      {count !== null && count > 0 && (
        <span className="ml-1 rounded-full bg-amber-500 px-1.5 text-xs font-medium text-white">
          {count}
        </span>
      )}
    </Link>
  );
}
