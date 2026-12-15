import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useWorkspaceStore } from "@/store/workspace";
import type { SpaceLayout, BlockInstance } from "@/lib/block-system/types";
import { useBlockPersistence } from "./use-block-persistence";

const mockUpdateCourseLayout = vi.fn();

vi.mock("@/lib/api", () => ({
  updateCourseLayout: (...args: unknown[]) => mockUpdateCourseLayout(...args),
}));

function makeLayout(blocks: BlockInstance[]): SpaceLayout {
  return {
    templateId: null,
    mode: "self_paced",
    columns: 2,
    blocks,
  };
}

describe("useBlockPersistence", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    mockUpdateCourseLayout.mockReset();
    mockUpdateCourseLayout.mockResolvedValue({ status: "ok", layout: {} });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("saves an added summary locally and to the server, then restores it on return", async () => {
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });
    const { unmount } = renderHook(() =>
      useBlockPersistence("course-summary", { metadata: {} }),
    );

    act(() => {
      useWorkspaceStore.getState().addBlock("summary", { focus: "recent" });
    });
    const expectedLayout = useWorkspaceStore.getState().spaceLayout;
    expect(expectedLayout.blocks).toHaveLength(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(mockUpdateCourseLayout).toHaveBeenLastCalledWith("course-summary", expectedLayout);
    expect(JSON.parse(localStorage.getItem("opentutor_blocks_course-summary")!)).toEqual(expectedLayout);

    unmount();
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });
    renderHook(() => useBlockPersistence("course-summary", { metadata: {} }));

    expect(useWorkspaceStore.getState().spaceLayout).toEqual(expectedLayout);
  });

  it.each(["local", "server"])("restores an existing summary from %s storage", (source) => {
    const savedLayout = makeLayout([
      {
        id: "summary-existing",
        type: "summary",
        position: 0,
        size: "large",
        config: { focus: "recent" },
        visible: false,
        source: "agent",
        agentMeta: { reason: "Review recent learning", dismissible: true },
      },
    ]);
    if (source === "local") {
      localStorage.setItem("opentutor_blocks_course-summary", JSON.stringify(savedLayout));
    }
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });

    renderHook(() =>
      useBlockPersistence("course-summary", {
        metadata: source === "server" ? { spaceLayout: savedLayout } : {},
      }),
    );

    expect(useWorkspaceStore.getState().spaceLayout).toEqual(savedLayout);
  });

  it("persists empty layouts after all blocks are removed", async () => {
    useWorkspaceStore.setState({
      spaceLayout: makeLayout([
        {
          id: "blk-1",
          type: "quiz",
          position: 0,
          size: "medium",
          config: {},
          visible: true,
          source: "user",
        },
      ]),
    });

    renderHook(() => useBlockPersistence("course-1", { metadata: {} }));
    await act(async () => {});

    act(() => {
      useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(mockUpdateCourseLayout).toHaveBeenCalledWith(
      "course-1",
      expect.objectContaining({ blocks: [] }),
    );

    const saved = JSON.parse(localStorage.getItem("opentutor_blocks_course-1") || "{}");
    expect(saved.blocks).toEqual([]);
  });

  it("flushes immediately on pagehide", async () => {
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });
    renderHook(() => useBlockPersistence("course-2", { metadata: {} }));
    await act(async () => {});

    mockUpdateCourseLayout.mockClear();
    act(() => {
      window.dispatchEvent(new Event("pagehide"));
    });

    expect(mockUpdateCourseLayout).toHaveBeenCalledTimes(1);
    expect(mockUpdateCourseLayout).toHaveBeenCalledWith(
      "course-2",
      expect.objectContaining({ blocks: [] }),
    );
  });

  it("flushes on unmount (route leave)", async () => {
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });
    const { unmount } = renderHook(() => useBlockPersistence("course-3", { metadata: {} }));
    await act(async () => {});

    mockUpdateCourseLayout.mockClear();
    unmount();

    expect(mockUpdateCourseLayout).toHaveBeenCalledTimes(1);
    expect(mockUpdateCourseLayout).toHaveBeenCalledWith(
      "course-3",
      expect.objectContaining({ blocks: [] }),
    );
  });

  it("ignores malformed local storage and falls back to server metadata", async () => {
    localStorage.setItem("opentutor_blocks_course-4", "{\"broken\":true}");
    useWorkspaceStore.setState({ spaceLayout: makeLayout([]) });

    renderHook(() =>
      useBlockPersistence("course-4", {
        metadata: {
          spaceLayout: makeLayout([
            {
              id: "server-notes",
              type: "notes",
              position: 0,
              size: "large",
              config: {},
              visible: true,
              source: "template",
            },
          ]),
        },
      }),
    );

    await act(async () => {});

    expect(useWorkspaceStore.getState().spaceLayout.blocks).toEqual([
      expect.objectContaining({
        id: "server-notes",
        type: "notes",
      }),
    ]);
  });

  it("resets the previous course layout before persisting the next course", async () => {
    const courseALayout = makeLayout([
      {
        id: "block-a",
        type: "quiz",
        position: 0,
        size: "medium",
        config: {},
        visible: true,
        source: "user",
      },
    ]);
    localStorage.setItem("opentutor_blocks_course-a", JSON.stringify(courseALayout));
    useWorkspaceStore.setState({
      spaceLayout: makeLayout([]),
      layoutHistory: [makeLayout([])],
    });

    const { rerender } = renderHook(
      ({ courseId }: { courseId: string }) => useBlockPersistence(courseId, { metadata: {} }),
      { initialProps: { courseId: "course-a" } },
    );
    await act(async () => {});
    expect(useWorkspaceStore.getState().spaceLayout.blocks.map((block) => block.id)).toEqual(["block-a"]);

    mockUpdateCourseLayout.mockClear();
    rerender({ courseId: "course-b" });
    await act(async () => {});

    expect(useWorkspaceStore.getState().spaceLayout.blocks).toEqual([]);
    expect(useWorkspaceStore.getState().layoutHistory).toEqual([]);
    expect(useWorkspaceStore.getState().undoLayout()).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    const courseBLayouts = mockUpdateCourseLayout.mock.calls
      .filter((call) => call[0] === "course-b")
      .map((call) => call[1] as { blocks: Array<{ id: string }> });
    expect(courseBLayouts.length).toBeGreaterThan(0);
    for (const layout of courseBLayouts) {
      expect(layout.blocks).toEqual([]);
    }
    expect(localStorage.getItem("opentutor_blocks_course-b") ?? "").not.toContain("block-a");
  });
});
