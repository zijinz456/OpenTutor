import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { getContentTree } from "@/lib/api";
import { useCourseStore } from "@/store/course";
import { NotesSection } from "./notes-section";

vi.mock("@/lib/api", () => ({
  getContentTree: vi.fn().mockResolvedValue([]),
  listGeneratedNoteBatches: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/lib/i18n-context", () => ({ useT: () => (key: string) => key }));
vi.mock("@/components/shared/markdown-renderer", () => ({ MarkdownRenderer: () => null }));

beforeEach(() => {
  useCourseStore.setState({
    courses: [],
    activeCourse: null,
    contentTree: [],
    contentTrees: {},
    ingestionJobs: [],
    ingestionJobsByCourse: {},
    loading: false,
    error: null,
    contentError: null,
    jobsError: null,
  });
  vi.mocked(getContentTree).mockReset().mockResolvedValue([]);
});

it("waits for the content tree before showing the empty notes state", async () => {
  render(<NotesSection courseId="test" />);
  expect(screen.getByRole("status", { name: "block.loading" })).toBeInTheDocument();
  expect(screen.queryByText("notes.empty")).not.toBeInTheDocument();

  expect(await screen.findByText("notes.empty")).toBeInTheDocument();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("shows an error and retry when the content tree fails to load", async () => {
  vi.mocked(getContentTree).mockRejectedValue(new Error("network down"));

  render(<NotesSection courseId="test" />);

  expect(await screen.findByTestId("notes-tree-error")).toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("notes.treeLoadFailed");
  expect(screen.getByText("network down")).toBeInTheDocument();
  expect(screen.queryByText("notes.empty")).not.toBeInTheDocument();

  vi.mocked(getContentTree).mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "notes.retry" }));

  expect(await screen.findByText("notes.empty")).toBeInTheDocument();
  expect(screen.queryByTestId("notes-tree-error")).not.toBeInTheDocument();
});
