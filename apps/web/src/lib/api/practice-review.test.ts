import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./client", () => ({
  request: vi.fn(async () => ({ card: {}, next_review: null })),
}));

import { request } from "./client";
import { reviewFlashcard, type Flashcard } from "./practice";

const card: Flashcard = {
  id: "c1",
  front: "Q",
  back: "A",
  difficulty: "easy",
  fsrs: { difficulty: 5, stability: 1, reps: 0, lapses: 0, state: "new", due: null },
  batch_id: "from-card",
  card_index: 2,
};

describe("reviewFlashcard", () => {
  beforeEach(() => {
    vi.mocked(request).mockClear();
  });

  it("sends explicit batch id and card index with the rating", async () => {
    await reviewFlashcard(card, 3, "batch-explicit", 4);
    const body = JSON.parse(String(vi.mocked(request).mock.calls[0][1]?.body));
    expect(vi.mocked(request).mock.calls[0][0]).toBe("/flashcards/review");
    expect(body.rating).toBe(3);
    expect(body.batch_id).toBe("batch-explicit");
    expect(body.card_index).toBe(4);
  });

  it("falls back to the batch id and index carried on the card", async () => {
    await reviewFlashcard(card, 2);
    const body = JSON.parse(String(vi.mocked(request).mock.calls[0][1]?.body));
    expect(body.batch_id).toBe("from-card");
    expect(body.card_index).toBe(2);
  });
});
