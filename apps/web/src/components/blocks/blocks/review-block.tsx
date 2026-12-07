"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { RotateCcw, ArrowRight } from "lucide-react";
import type { BlockComponentProps } from "@/lib/block-system/registry";
import { getFeatureFlags, getReviewSession, type ReviewItem } from "@/lib/api";
import { useT } from "@/lib/i18n-context";

const URGENCY_COLORS: Record<string, string> = {
  overdue: "bg-red-100 text-red-700",
  urgent: "bg-orange-100 text-orange-700",
  warning: "bg-yellow-100 text-yellow-700",
  default: "bg-muted text-muted-foreground",
};

export default function ReviewBlock({ courseId }: BlockComponentProps) {
  const t = useT();
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{
    courseId: string;
    attempt: number;
    status: "ready" | "disabled" | "error";
    items: ReviewItem[];
  } | null>(null);
  const current = result?.courseId === courseId && result.attempt === attempt ? result : null;
  const loading = current === null;
  const items = current?.items ?? [];

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const flags = await getFeatureFlags();
        if (cancelled) return;
        if (!flags.lector) {
          setResult({ courseId, attempt, status: "disabled", items: [] });
          return;
        }
        const session = await getReviewSession(courseId, 5);
        if (!cancelled) setResult({ courseId, attempt, status: "ready", items: session.items });
      } catch {
        if (!cancelled) setResult({ courseId, attempt, status: "error", items: [] });
      }
    };
    void load();
    return () => { cancelled = true; };
  }, [courseId, attempt]);

  if (loading) {
    return (
      <div role="status" aria-live="polite" className="flex items-center justify-center py-8 text-xs text-muted-foreground">
        <RotateCcw className="size-3.5 animate-spin mr-2" />
        {t("reviewBlock.loading")}
      </div>
    );
  }

  if (current?.status === "disabled") {
    return <p className="text-center py-8 text-xs text-muted-foreground">{t("reviewBlock.disabled")}</p>;
  }

  if (current?.status === "error") {
    return (
      <div className="text-center py-8 text-xs text-muted-foreground">
        <p role="alert">{t("reviewBlock.loadFailed")}</p>
        <button type="button" onClick={() => setAttempt((value) => value + 1)} className="mt-3 text-brand hover:underline">
          {t("reviewBlock.retry")}
        </button>
      </div>
    );
  }

  if (items.length === 0) {
    return (
      <div className="text-center py-8 text-xs text-muted-foreground">
        {t("reviewBlock.empty")}
      </div>
    );
  }

  const topItems = items.slice(0, 3);

  return (
    <div role="list" aria-label="Concepts to review" className="space-y-2 p-1">
      {topItems.map((item) => (
        <div
          key={item.concept_id}
          role="listitem"
          className="flex items-center gap-3 rounded-xl bg-muted/30 p-3.5"
        >
          <div className="flex-1 min-w-0">
            <p className="text-sm font-medium text-foreground truncate">
              {item.concept_label}
            </p>
            <p className="text-xs text-muted-foreground">
              Mastery: <span className="tabular-nums">{Math.round(item.mastery * 100)}%</span>
            </p>
          </div>
          <span
            className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium shrink-0 ${
              URGENCY_COLORS[item.urgency] ?? URGENCY_COLORS.default
            }`}
          >
            {item.urgency}
          </span>
        </div>
      ))}

      {items.length > 3 && (
        <p className="text-[10px] text-muted-foreground text-center">
          +{items.length - 3} more to review
        </p>
      )}

      <Link
        href={`/course/${courseId}/review`}
        aria-label="Start full review session"
        className="flex items-center justify-center gap-1.5 w-full py-2.5 text-sm font-medium text-brand-foreground bg-brand rounded-xl hover:opacity-90 transition-opacity"
      >
        Start Full Review
        <ArrowRight className="size-3.5" />
      </Link>
    </div>
  );
}
