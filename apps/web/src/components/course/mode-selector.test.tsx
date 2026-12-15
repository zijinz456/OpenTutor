import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useWorkspaceStore } from "@/store/workspace";
import { loadStoredSpaceLayout } from "@/lib/block-system/layout-storage";
import { ModeSelector } from "./mode-selector";

const mocks = vi.hoisted(() => ({ courseId: "course-a", update: vi.fn() }));
vi.mock("next/navigation", () => ({ useParams: () => ({ id: mocks.courseId }) }));
vi.mock("@/lib/i18n-context", () => ({ useT: () => (key: string) => key }));
vi.mock("@/lib/api", () => ({ updateCourseLayout: (...args: unknown[]) => mocks.update(...args) }));

function switchMode() {
  fireEvent.click(screen.getByRole("button", { name: "mode.title" }));
  fireEvent.click(screen.getByRole("tab", { name: /mode.exam_prep/ }));
  fireEvent.click(screen.getByRole("tab", { name: /mode.exam_prep/ }));
}

beforeEach(() => {
  localStorage.clear();
  mocks.courseId = "course-a";
  mocks.update.mockReset().mockResolvedValue({});
  useWorkspaceStore.setState({ spaceLayout: { templateId: null, blocks: [], columns: 3, mode: "self_paced" }, layoutHistory: [] });
  useWorkspaceStore.getState().addBlock("summary", { focus: "custom" }, "user", "full");
});

describe("mode change undo", () => {
  it("keeps confirmation and restores the complete layout, mode and saved copy", async () => {
    const original = useWorkspaceStore.getState().spaceLayout;
    const changed = vi.fn();
    render(<ModeSelector onModeChange={changed} />);
    fireEvent.click(screen.getByRole("button", { name: "mode.title" }));
    fireEvent.click(screen.getByRole("tab", { name: /mode.exam_prep/ }));
    expect(useWorkspaceStore.getState().spaceLayout).toEqual(original);
    expect(mocks.update).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: /mode.exam_prep/ }));
    expect(loadStoredSpaceLayout("course-a")?.mode).toBe("exam_prep");
    fireEvent.click(screen.getByRole("button", { name: "mode.undoSwitch" }));
    expect(useWorkspaceStore.getState().spaceLayout).toEqual(original);
    expect(loadStoredSpaceLayout("course-a")).toEqual(original);
    expect(mocks.update).toHaveBeenLastCalledWith("course-a", original);
    expect(changed.mock.calls).toEqual([["exam_prep"], ["self_paced"]]);
    expect(screen.queryByRole("button", { name: "mode.undoSwitch" })).toBeNull();
    act(() => {
      useWorkspaceStore.setState({ spaceLayout: { templateId: null, blocks: [], columns: 2 } });
      useWorkspaceStore.getState().loadBlocks(loadStoredSpaceLayout("course-a")!);
    });
    expect(useWorkspaceStore.getState().spaceLayout).toEqual(original);
  });

  it("does not undo another edit made after switching modes", () => {
    render(<ModeSelector />);
    switchMode();
    act(() => useWorkspaceStore.getState().addBlock("summary", { focus: "new" }));
    expect(screen.queryByRole("button", { name: "mode.undoSwitch" })).toBeNull();
    expect(useWorkspaceStore.getState().spaceLayout.blocks.some(b => b.config.focus === "new")).toBe(true);
  });

  it("does not offer the previous course's undo action after navigation", () => {
    const { rerender } = render(<ModeSelector />);
    switchMode();
    mocks.courseId = "course-b";
    rerender(<ModeSelector />);
    expect(screen.queryByRole("button", { name: "mode.undoSwitch" })).toBeNull();
    expect(mocks.update.mock.calls.every(call => call[0] === "course-a")).toBe(true);
  });
});
