"use client";

import { EMPTY_CONTENT_TREE, useCourseStore } from "@/store/course";
import { ChapterList } from "@/components/course/chapter-list";
import type { BlockComponentProps } from "@/lib/block-system/registry";

export default function ChapterListBlock({ courseId }: BlockComponentProps) {
  const contentTree = useCourseStore((s) => s.contentTrees[courseId] ?? EMPTY_CONTENT_TREE);
  return (
    <div className="p-4">
      <ChapterList courseId={courseId} nodes={contentTree} />
    </div>
  );
}
