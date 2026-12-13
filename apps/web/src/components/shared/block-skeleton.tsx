"use client";

import { Skeleton, SkeletonCard, SkeletonText } from "@/components/ui/skeleton";
import type { BlockType } from "@/lib/block-system/types";
import { useT } from "@/lib/i18n-context";

function Placeholder({ type }: { type?: BlockType }) {
  switch (type) {
    case "notes":
      return (
        <>
          <Skeleton className="h-6 w-1/2" />
          <SkeletonText lines={4} />
          <SkeletonText lines={3} />
        </>
      );
    case "quiz":
      return (
        <>
          <SkeletonText lines={2} />
          {Array.from({ length: 4 }, (_, i) => (
            <Skeleton key={i} className="h-11 rounded-xl" />
          ))}
        </>
      );
    case "flashcards":
      return (
        <div className="mx-auto max-w-md space-y-4">
          <Skeleton className="mx-auto h-4 w-1/4" />
          <Skeleton className="h-48 rounded-xl" />
          <Skeleton className="mx-auto h-9 w-1/2" />
        </div>
      );
    default:
      return <SkeletonCard />;
  }
}

export function BlockSkeleton({ type }: { type?: BlockType }) {
  const t = useT();
  return (
    <div role="status" aria-label={t("block.loading")} className="w-full p-4">
      <div aria-hidden="true" className="space-y-3">
        <Placeholder type={type} />
      </div>
    </div>
  );
}
