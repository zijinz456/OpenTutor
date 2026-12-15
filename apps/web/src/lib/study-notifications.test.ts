import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updatePersona } from "./learner-persona";
import { initStudyNotifications } from "./study-notifications";

class FakeNotification {
  static permission: NotificationPermission = "granted";
  static created: Array<{ title: string; body?: string }> = [];

  constructor(title: string, options?: NotificationOptions) {
    FakeNotification.created.push({ title, body: options?.body });
  }
}

describe("study notification locale", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    FakeNotification.created = [];
    FakeNotification.permission = "granted";
    vi.stubGlobal("Notification", FakeNotification);
    const now = new Date();
    updatePersona({
      totalSessions: 6,
      studyTimes: [{ dayOfWeek: now.getDay(), hour: now.getHours(), count: 4 }],
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("uses Chinese copy when opentutor-locale is zh", () => {
    localStorage.setItem("opentutor-locale", "zh");
    const stop = initStudyNotifications();
    vi.advanceTimersByTime(5000);
    expect(FakeNotification.created[0]?.title).toBe("该学习了！");
    expect(FakeNotification.created[0]?.body).toContain("常规学习时间");
    stop();
  });

  it("stays in English when only the underscore locale key is set", () => {
    localStorage.setItem("opentutor_locale", "zh");
    const stop = initStudyNotifications();
    vi.advanceTimersByTime(5000);
    expect(FakeNotification.created[0]?.title).toBe("Time to study!");
    stop();
  });
});
