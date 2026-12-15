import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useChatStore } from "@/store/chat";
import { getChatGreeting, listChatSessions } from "@/lib/api";
import { useGreeting } from "./use-agent-lifecycle";

vi.mock("@/lib/api", () => ({
  getChatGreeting: vi.fn(),
  getChatSessionMessages: vi.fn(),
  listChatSessions: vi.fn(),
  streamChat: vi.fn(),
}));

vi.mock("@/lib/cache", () => ({
  ttlCache: {
    get: vi.fn(() => null),
    set: vi.fn(),
    invalidate: vi.fn(),
  },
}));

vi.mock("@/store/workspace", () => ({
  useWorkspaceStore: {
    getState: () => ({
      triggerSectionRefresh: vi.fn(),
      spaceLayout: { mode: "course_following", blocks: [] },
    }),
  },
}));

const mockGetChatGreeting = vi.mocked(getChatGreeting);
const mockListChatSessions = vi.mocked(listChatSessions);

describe("useGreeting", () => {
  beforeEach(() => {
    sessionStorage.clear();
    useChatStore.setState(useChatStore.getInitialState(), true);
    vi.clearAllMocks();
    mockListChatSessions.mockResolvedValue([]);
  });

  it("waits until loadSessions confirms there is no server session", async () => {
    renderHook(() => useGreeting("c1", { metadata: {} }, vi.fn()));
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockGetChatGreeting).not.toHaveBeenCalled();

    mockGetChatGreeting.mockResolvedValueOnce({
      greeting: "Welcome",
      course_name: "Course",
      suggested_actions: [],
    });
    useChatStore.getState().setCourseContext("c1");
    await act(async () => {
      await useChatStore.getState().loadSessions("c1", { restoreLatest: true });
    });

    expect(mockGetChatGreeting).toHaveBeenCalledWith("c1");
    expect(useChatStore.getState().messagesByCourse.c1?.[0]?.content).toBe("Welcome");
  });

  it("does not greet when the server already has a session", async () => {
    mockListChatSessions.mockResolvedValueOnce([
      { id: "s1", title: "Earlier", created_at: "2026-01-01", message_count: 4 },
    ] as never);

    renderHook(() => useGreeting("c1", { metadata: {} }, vi.fn()));
    await act(async () => {
      await useChatStore.getState().loadSessions("c1", { restoreLatest: true });
    });

    expect(mockGetChatGreeting).not.toHaveBeenCalled();
    expect(useChatStore.getState().messagesByCourse.c1 ?? []).toEqual([]);
    expect(sessionStorage.getItem("greeting_shown_c1")).toBe("true");
  });

  it("does not overwrite messages that arrived before the greeting resolved", async () => {
    let resolveGreeting: (value: { greeting: string; course_name: string; suggested_actions: [] }) => void = () => {};
    mockGetChatGreeting.mockReturnValueOnce(new Promise((resolve) => {
      resolveGreeting = resolve;
    }));
    useChatStore.getState().setCourseContext("c1");
    renderHook(() => useGreeting("c1", { metadata: {} }, vi.fn()));

    await act(async () => {
      await useChatStore.getState().loadSessions("c1", { restoreLatest: true });
    });
    expect(mockGetChatGreeting).toHaveBeenCalledWith("c1");

    const restored = [{ id: "m1", role: "user" as const, content: "restored history", timestamp: new Date() }];
    useChatStore.setState((s) => ({
      messagesByCourse: { ...s.messagesByCourse, c1: restored },
      messages: restored,
    }));

    await act(async () => {
      resolveGreeting({ greeting: "Welcome", course_name: "Course", suggested_actions: [] });
    });

    expect(useChatStore.getState().messagesByCourse.c1?.[0]?.content).toBe("restored history");
  });
});
