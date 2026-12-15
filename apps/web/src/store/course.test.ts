import { describe, it, expect, vi, beforeEach } from "vitest";
import { useCourseStore } from "./course";

// Mock API functions
vi.mock("@/lib/api", () => ({
  listCourseOverview: vi.fn(),
  createCourse: vi.fn(),
  getContentTree: vi.fn(),
  listIngestionJobs: vi.fn(),
}));

vi.mock("@/lib/cache", () => ({
  ttlCache: {
    get: vi.fn(() => null),
    set: vi.fn(),
    invalidate: vi.fn(),
  },
}));

import {
  listCourseOverview,
  createCourse,
  getContentTree,
  listIngestionJobs,
} from "@/lib/api";
import { ttlCache } from "@/lib/cache";

const mockListCourseOverview = vi.mocked(listCourseOverview);
const mockCreateCourse = vi.mocked(createCourse);
const mockGetContentTree = vi.mocked(getContentTree);
const mockListIngestionJobs = vi.mocked(listIngestionJobs);
const mockTtlCache = vi.mocked(ttlCache);

const fakeCourse = {
  id: "c1",
  name: "Math 101",
  description: "Intro math",
  created_at: "2026-01-01",
  metadata: {},
};

describe("useCourseStore", () => {
  beforeEach(() => {
    // Reset store between tests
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
    vi.clearAllMocks();
    mockTtlCache.get.mockReturnValue(null);
  });

  describe("fetchCourses", () => {
    it("fetches and sets courses", async () => {
      mockListCourseOverview.mockResolvedValueOnce([fakeCourse] as never);

      await useCourseStore.getState().fetchCourses();

      const state = useCourseStore.getState();
      expect(state.courses).toEqual([fakeCourse]);
      expect(state.loading).toBe(false);
      expect(state.error).toBeNull();
    });

    it("uses cached data when available", async () => {
      mockTtlCache.get.mockReturnValueOnce([fakeCourse]);

      await useCourseStore.getState().fetchCourses();

      expect(mockListCourseOverview).not.toHaveBeenCalled();
      expect(useCourseStore.getState().courses).toEqual([fakeCourse]);
    });

    it("sets error on failure", async () => {
      mockListCourseOverview.mockRejectedValueOnce(
        new Error("Network error") as never
      );

      await useCourseStore.getState().fetchCourses();

      const state = useCourseStore.getState();
      expect(state.error).toBe("Network error");
      expect(state.loading).toBe(false);
    });
  });

  describe("addCourse", () => {
    it("creates course and prepends to list", async () => {
      mockCreateCourse.mockResolvedValueOnce(fakeCourse as never);

      const result = await useCourseStore.getState().addCourse("Math 101", "Intro math");

      expect(result).toEqual(fakeCourse);
      expect(useCourseStore.getState().courses[0]).toEqual(fakeCourse);
      expect(mockTtlCache.invalidate).toHaveBeenCalled();
    });
  });

  describe("setActiveCourse", () => {
    it("shows the cached tree for that course without fetching", () => {
      const tree = [{ id: "n1" }];
      useCourseStore.setState({
        contentTrees: { c1: tree as never },
        contentTree: [],
      });

      useCourseStore.getState().setActiveCourse(fakeCourse as never);

      const state = useCourseStore.getState();
      expect(state.activeCourse).toEqual(fakeCourse);
      expect(state.contentTree).toEqual(tree);
      expect(mockGetContentTree).not.toHaveBeenCalled();
    });

    it("does not keep the previous course tree when switching", () => {
      useCourseStore.setState({
        activeCourse: fakeCourse as never,
        contentTree: [{ id: "a" }] as never,
        contentTrees: { c1: [{ id: "a" }] as never },
        ingestionJobs: [{ id: "job-a" }] as never,
        ingestionJobsByCourse: { c1: [{ id: "job-a" }] as never },
      });

      useCourseStore.getState().setActiveCourse({ ...fakeCourse, id: "c2" } as never);

      expect(useCourseStore.getState().contentTree).toEqual([]);
      expect(useCourseStore.getState().ingestionJobs).toEqual([]);
      expect(useCourseStore.getState().contentTrees.c1).toEqual([{ id: "a" }]);
    });

    it("clears the visible tree when setting null without clearing the dashboard error", () => {
      useCourseStore.setState({
        contentTree: [{ id: "node1" }] as never,
        error: "Failed to load courses",
      });

      useCourseStore.getState().setActiveCourse(null);

      expect(useCourseStore.getState().contentTree).toEqual([]);
      expect(useCourseStore.getState().error).toBe("Failed to load courses");
      expect(mockGetContentTree).not.toHaveBeenCalled();
    });
  });

  describe("fetchContentTree", () => {
    it("fetches and sets content tree for the active course", async () => {
      const tree = [{ id: "ch1", title: "Chapter 1", children: [] }];
      mockGetContentTree.mockResolvedValueOnce(tree as never);
      useCourseStore.setState({ activeCourse: fakeCourse as never });

      const message = await useCourseStore.getState().fetchContentTree("c1");

      expect(message).toBeNull();
      expect(useCourseStore.getState().contentTrees.c1).toEqual(tree);
      expect(useCourseStore.getState().contentTree).toEqual(tree);
    });

    it("keeps the dashboard error separate from a content failure", async () => {
      useCourseStore.setState({ error: "Failed to load courses", activeCourse: fakeCourse as never });
      mockGetContentTree.mockRejectedValueOnce(new Error("Failed") as never);

      const message = await useCourseStore.getState().fetchContentTree("c1");

      expect(message).toBe("Failed");
      expect(useCourseStore.getState().contentError).toBe("Failed");
      expect(useCourseStore.getState().error).toBe("Failed to load courses");
    });

    it("does not let an older response overwrite a newer tree for the same course", async () => {
      let resolveOld: (value: unknown) => void = () => {};
      const oldPromise = new Promise((resolve) => {
        resolveOld = resolve;
      });
      mockGetContentTree.mockReturnValueOnce(oldPromise as never).mockResolvedValueOnce([{ id: "new" }] as never);
      useCourseStore.setState({ activeCourse: fakeCourse as never });

      const older = useCourseStore.getState().fetchContentTree("c1");
      const newer = useCourseStore.getState().fetchContentTree("c1");
      await newer;
      resolveOld([{ id: "old" }]);
      await older;

      expect(useCourseStore.getState().contentTrees.c1).toEqual([{ id: "new" }]);
      expect(useCourseStore.getState().contentTree).toEqual([{ id: "new" }]);
    });

    it("stores a late response on its own course and leaves the active course tree alone", async () => {
      let resolveOld: (value: unknown) => void = () => {};
      const oldPromise = new Promise((resolve) => {
        resolveOld = resolve;
      });
      mockGetContentTree.mockImplementation(((courseId: string) => {
        if (courseId === "c1") return oldPromise;
        return Promise.resolve([{ id: "b" }]);
      }) as never);
      useCourseStore.setState({ activeCourse: { ...fakeCourse, id: "c2" } as never });

      const older = useCourseStore.getState().fetchContentTree("c1");
      await useCourseStore.getState().fetchContentTree("c2");
      resolveOld([{ id: "a" }]);
      await older;

      expect(useCourseStore.getState().contentTrees.c1).toEqual([{ id: "a" }]);
      expect(useCourseStore.getState().contentTrees.c2).toEqual([{ id: "b" }]);
      expect(useCourseStore.getState().contentTree).toEqual([{ id: "b" }]);
    });
  });

  describe("fetchIngestionJobs", () => {
    it("fetches and sets ingestion jobs for the active course", async () => {
      const jobs = [{ id: "j1", status: "completed" }];
      mockListIngestionJobs.mockResolvedValueOnce(jobs as never);
      useCourseStore.setState({ activeCourse: fakeCourse as never });

      await useCourseStore.getState().fetchIngestionJobs("c1");

      expect(useCourseStore.getState().ingestionJobsByCourse.c1).toEqual(jobs);
      expect(useCourseStore.getState().ingestionJobs).toEqual(jobs);
    });

    it("does not replace the dashboard error or the active course jobs with a stale response", async () => {
      let resolveOld: (value: unknown) => void = () => {};
      const oldPromise = new Promise((resolve) => {
        resolveOld = resolve;
      });
      useCourseStore.setState({
        error: "Failed to load courses",
        activeCourse: { ...fakeCourse, id: "c2" } as never,
      });
      mockListIngestionJobs.mockImplementation(((courseId: string) => {
        if (courseId === "c1") return oldPromise;
        return Promise.resolve([{ id: "job-b" }]);
      }) as never);

      const older = useCourseStore.getState().fetchIngestionJobs("c1");
      await useCourseStore.getState().fetchIngestionJobs("c2");
      resolveOld([{ id: "job-a" }]);
      await older;

      expect(useCourseStore.getState().error).toBe("Failed to load courses");
      expect(useCourseStore.getState().ingestionJobs).toEqual([{ id: "job-b" }]);
      expect(useCourseStore.getState().ingestionJobsByCourse.c1).toEqual([{ id: "job-a" }]);
    });

    it("records a job failure without clobbering the dashboard error", async () => {
      useCourseStore.setState({ error: "Failed to load courses", activeCourse: fakeCourse as never });
      mockListIngestionJobs.mockRejectedValueOnce(new Error("jobs down") as never);

      await useCourseStore.getState().fetchIngestionJobs("c1");

      expect(useCourseStore.getState().jobsError).toBe("jobs down");
      expect(useCourseStore.getState().error).toBe("Failed to load courses");
    });
  });
});
