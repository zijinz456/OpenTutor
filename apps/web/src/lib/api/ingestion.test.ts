import { beforeEach, describe, expect, it, vi } from "vitest";
import { scrapeNow } from "./ingestion";

const mockFetch = vi.fn();
vi.stubGlobal("fetch", mockFetch);

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("scrapeNow", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    localStorage.clear();
    localStorage.setItem("access_token", "token-abc");
    document.cookie = "csrf_token=csrf-abc;path=/";
  });

  it("sends auth and csrf once and uses the 120s timeout", async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({
      status: "ok",
      content_changed: false,
      last_status: "ok",
    }));
    const timeoutSpy = vi.spyOn(globalThis, "setTimeout");

    await scrapeNow("source-1");

    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(url).toBe("/api/scrape/sources/source-1/scrape-now");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(headers.get("Authorization")).toBe("Bearer token-abc");
    expect(headers.get("X-CSRF-Token")).toBe("csrf-abc");
    expect(timeoutSpy).toHaveBeenCalledWith(expect.any(Function), 120_000);
    timeoutSpy.mockRestore();
  });

  it("does not retry a failed scrape", async () => {
    mockFetch.mockResolvedValue(jsonResponse({ detail: "scrape failed" }, 500));

    await expect(scrapeNow("source-1")).rejects.toThrow(/scrape failed/);
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });
});
