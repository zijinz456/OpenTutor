import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ReviewBlock from "./review-block";
import { getFeatureFlags, getReviewSession } from "@/lib/api";
import type { BlockComponentProps } from "@/lib/block-system/registry";

vi.mock("@/lib/api", () => ({ getFeatureFlags: vi.fn(), getReviewSession: vi.fn() }));
vi.mock("@/lib/i18n-context", () => {
  const t = (key: string) => key;
  return { useT: () => t };
});
const props = (courseId = "one") => ({ courseId } as BlockComponentProps);
const item = { concept_id: "concept", concept_label: "Algebra", mastery: 0.5, stability_days: 2, retrievability: 0.5, urgency: "urgent", cluster: null, last_reviewed: null };
describe("ReviewBlock states", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(getFeatureFlags).mockResolvedValue({ lector: true, loom: false, browser: false, vision: false, cat_pretest: false, notion_export: false });
    vi.mocked(getReviewSession).mockResolvedValue({ course_id: "one", items: [], count: 0 });
  });
  it("distinguishes disabled review without requesting a session", async () => {
    vi.mocked(getFeatureFlags).mockResolvedValue({ lector: false } as Awaited<ReturnType<typeof getFeatureFlags>>);
    render(<ReviewBlock {...props()} />);
    expect(await screen.findByText("reviewBlock.disabled")).toBeInTheDocument();
    expect(getReviewSession).not.toHaveBeenCalled();
    expect(screen.queryByText("reviewBlock.empty")).not.toBeInTheDocument();
  });
  it("shows a successful empty state only after loading", async () => {
    render(<ReviewBlock {...props()} />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(await screen.findByText("reviewBlock.empty")).toBeInTheDocument();
  });
  it.each(["flags", "session"])("shows %s failure and retries successfully", async (stage) => {
    if (stage === "flags") vi.mocked(getFeatureFlags).mockRejectedValueOnce(new Error("offline"));
    else vi.mocked(getReviewSession).mockRejectedValueOnce(new Error("offline"));
    render(<ReviewBlock {...props()} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("reviewBlock.loadFailed");
    expect(screen.queryByText("reviewBlock.empty")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "reviewBlock.retry" }));
    expect(await screen.findByText("reviewBlock.empty")).toBeInTheDocument();
  });
  it("renders available concepts and links to this course", async () => {
    vi.mocked(getReviewSession).mockResolvedValue({ course_id: "one", items: [item], count: 1 });
    render(<ReviewBlock {...props()} />);
    expect(await screen.findByText("Algebra")).toBeInTheDocument();
    expect(screen.getByRole("link")).toHaveAttribute("href", "/course/one/review");
  });
  it("clears old-course results while the new course loads", async () => {
    vi.mocked(getReviewSession).mockResolvedValueOnce({ course_id: "one", items: [item], count: 1 });
    const view = render(<ReviewBlock {...props()} />);
    await screen.findByText("Algebra");
    vi.mocked(getReviewSession).mockReturnValueOnce(new Promise(() => {}));
    view.rerender(<ReviewBlock {...props("two")} />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByText("Algebra")).not.toBeInTheDocument();
  });
  it("ignores a late response from the previous course", async () => {
    let resolveOld!: (value: Awaited<ReturnType<typeof getReviewSession>>) => void;
    vi.mocked(getReviewSession).mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve; }));
    const view = render(<ReviewBlock {...props()} />);
    await waitFor(() => expect(getReviewSession).toHaveBeenCalledWith("one", 5));
    view.rerender(<ReviewBlock {...props("two")} />);
    await screen.findByText("reviewBlock.empty");
    await act(async () => resolveOld({ course_id: "one", items: [item], count: 1 }));
    expect(screen.queryByText("Algebra")).not.toBeInTheDocument();
  });
});
