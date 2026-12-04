"use client";

// One document and its answer, to look at or correct: also answers already in the library.

import Link from "next/link";
import { useParams } from "next/navigation";
import DocumentReview from "@/app/components/DocumentReview";

export default function DocumentPage() {
  const { id } = useParams<{ id: string }>();
  const docId = Number(id);
  return (
    <section>
      <Link href="/" className="text-sm text-blue-600 hover:underline">
        ← Documents
      </Link>
      <div className="mt-2">
        {Number.isInteger(docId) && docId > 0 ? (
          <DocumentReview docId={docId} />
        ) : (
          <p className="text-sm text-red-600">No such document.</p>
        )}
      </div>
    </section>
  );
}
