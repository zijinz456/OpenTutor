import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { NotesSection } from "./notes-section";

vi.mock("@/lib/api", () => ({
  getContentTree: vi.fn().mockResolvedValue([]),
  listGeneratedNoteBatches: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/lib/i18n-context", () => ({ useT: () => (key: string) => key }));
vi.mock("@/components/shared/markdown-renderer", () => ({ MarkdownRenderer: () => null }));

it("waits for the content tree before showing the empty notes state", async () => {
  render(<NotesSection courseId="test" />);
  expect(screen.getByRole("status", { name: "block.loading" })).toBeInTheDocument();
  expect(screen.queryByText("notes.empty")).not.toBeInTheDocument();

  expect(await screen.findByText("notes.empty")).toBeInTheDocument();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});
