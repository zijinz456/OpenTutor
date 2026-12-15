/**
 * Course store using Zustand.
 * Reference: lobe-chat Zustand patterns.
 */

import { create } from "zustand";
import {
  Course,
  CourseMetadata,
  ContentNode,
  IngestionJobSummary,
  listCourseOverview,
  createCourse,
  getContentTree,
  listIngestionJobs,
} from "@/lib/api";
import { ttlCache } from "@/lib/cache";

/** Cache key & TTL for the course overview list (dashboard). */
const COURSES_CACHE_KEY = "courses:overview";
const COURSES_TTL_MS = 60_000; // 60 seconds

export const EMPTY_CONTENT_TREE: ContentNode[] = [];
export const EMPTY_INGESTION_JOBS: IngestionJobSummary[] = [];

const contentTreeRequestIds = new Map<string, number>();
const ingestionJobRequestIds = new Map<string, number>();

function nextRequestId(bucket: Map<string, number>, courseId: string): number {
  const next = (bucket.get(courseId) ?? 0) + 1;
  bucket.set(courseId, next);
  return next;
}

function isLatestRequest(bucket: Map<string, number>, courseId: string, requestId: number): boolean {
  return bucket.get(courseId) === requestId;
}

interface CourseState {
  courses: Course[];
  activeCourse: Course | null;
  /** Visible tree for the active course. Prefer `contentTrees[courseId]`. */
  contentTree: ContentNode[];
  contentTrees: Record<string, ContentNode[]>;
  /** Visible jobs for the active course. Prefer `ingestionJobsByCourse[courseId]`. */
  ingestionJobs: IngestionJobSummary[];
  ingestionJobsByCourse: Record<string, IngestionJobSummary[]>;
  loading: boolean;
  /** Course-list (dashboard) error only. Content and job failures use their own fields. */
  error: string | null;
  contentError: string | null;
  jobsError: string | null;

  fetchCourses: () => Promise<void>;
  setActiveCourse: (course: Course | null) => void;
  addCourse: (name: string, description?: string, metadata?: CourseMetadata) => Promise<Course>;
  fetchContentTree: (courseId: string) => Promise<string | null>;
  fetchIngestionJobs: (courseId: string) => Promise<void>;
}

export const useCourseStore = create<CourseState>((set) => ({
  courses: [],
  activeCourse: null,
  contentTree: EMPTY_CONTENT_TREE,
  contentTrees: {},
  ingestionJobs: EMPTY_INGESTION_JOBS,
  ingestionJobsByCourse: {},
  loading: false,
  error: null,
  contentError: null,
  jobsError: null,

  fetchCourses: async () => {
    // Return cached data immediately if still fresh.
    const cached = ttlCache.get<Course[]>(COURSES_CACHE_KEY);
    if (cached) {
      set({ courses: cached, loading: false, error: null });
      return;
    }

    set({ loading: true, error: null });
    try {
      const courses = await listCourseOverview();
      ttlCache.set(COURSES_CACHE_KEY, courses, COURSES_TTL_MS);
      set({ courses, loading: false, error: null });
    } catch (error) {
      const message = error instanceof Error ? error.message : "Failed to load courses";
      set({ loading: false, error: message });
    }
  },

  setActiveCourse: (course) => {
    set((s) => {
      if (course && s.activeCourse?.id === course.id) {
        return { activeCourse: course };
      }
      return {
        activeCourse: course,
        contentTree: course ? (s.contentTrees[course.id] ?? EMPTY_CONTENT_TREE) : EMPTY_CONTENT_TREE,
        ingestionJobs: course ? (s.ingestionJobsByCourse[course.id] ?? EMPTY_INGESTION_JOBS) : EMPTY_INGESTION_JOBS,
      };
    });
  },

  addCourse: async (name, description, metadata) => {
    const course = await createCourse(name, description, metadata);
    ttlCache.invalidate(COURSES_CACHE_KEY);
    set((s) => ({ courses: [course, ...s.courses], error: null }));
    return course;
  },

  fetchContentTree: async (courseId) => {
    const requestId = nextRequestId(contentTreeRequestIds, courseId);
    try {
      const tree = await getContentTree(courseId);
      if (!isLatestRequest(contentTreeRequestIds, courseId, requestId)) return null;
      set((s) => {
        const visible = s.activeCourse?.id === courseId;
        return {
          contentTrees: { ...s.contentTrees, [courseId]: tree },
          contentError: visible ? null : s.contentError,
          ...(visible ? { contentTree: tree } : {}),
        };
      });
      return null;
    } catch (error) {
      if (!isLatestRequest(contentTreeRequestIds, courseId, requestId)) return null;
      const message = error instanceof Error ? error.message : "Failed to load course content";
      set((s) => ({
        contentError: !s.activeCourse || s.activeCourse.id === courseId ? message : s.contentError,
      }));
      return message;
    }
  },

  fetchIngestionJobs: async (courseId) => {
    const requestId = nextRequestId(ingestionJobRequestIds, courseId);
    try {
      const jobs = await listIngestionJobs(courseId);
      if (!isLatestRequest(ingestionJobRequestIds, courseId, requestId)) return;
      set((s) => {
        const visible = s.activeCourse?.id === courseId;
        return {
          ingestionJobsByCourse: { ...s.ingestionJobsByCourse, [courseId]: jobs },
          jobsError: visible ? null : s.jobsError,
          ...(visible ? { ingestionJobs: jobs } : {}),
        };
      });
    } catch (error) {
      if (!isLatestRequest(ingestionJobRequestIds, courseId, requestId)) return;
      const message = error instanceof Error ? error.message : "Failed to load ingestion jobs";
      set((s) => ({
        jobsError: !s.activeCourse || s.activeCourse.id === courseId ? message : s.jobsError,
      }));
    }
  },
}));
