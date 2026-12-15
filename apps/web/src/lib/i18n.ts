import en from "@/locales/en.json";
import zh from "@/locales/zh.json";

export type Locale = "en" | "zh";

/** localStorage key written by setLocale. Keep readers on this exact name. */
export const LOCALE_STORAGE_KEY = "opentutor-locale";

const SUPPORTED_LOCALES: Locale[] = ["en", "zh"];

const translations: Record<Locale, Record<string, string>> = { en, zh };

let currentLocale: Locale = "en";

export function setLocale(locale: Locale): void {
  currentLocale = locale;
  if (typeof window !== "undefined") {
    try { localStorage.setItem(LOCALE_STORAGE_KEY, locale); } catch { /* quota */ }
  }
}

export function getLocale(): Locale {
  if (typeof window !== "undefined") {
    const saved = localStorage.getItem(LOCALE_STORAGE_KEY) as Locale | null;
    if (saved && SUPPORTED_LOCALES.includes(saved)) {
      currentLocale = saved;
    }
  }
  return currentLocale;
}

export function t(key: string): string {
  return translations[currentLocale]?.[key] ?? translations.en[key] ?? key;
}

export function tf(
  key: string,
  vars?: Record<string, string | number | null | undefined>,
): string {
  let message = t(key);
  if (!vars) return message;
  for (const [name, value] of Object.entries(vars)) {
    const token = `{${name}}`;
    message = message.split(token).join(value == null ? "" : String(value));
  }
  return message;
}

export function initLocale(): void {
  if (typeof window !== "undefined") {
    const saved = localStorage.getItem(LOCALE_STORAGE_KEY) as Locale | null;
    if (saved && SUPPORTED_LOCALES.includes(saved)) {
      currentLocale = saved;
    } else {
      currentLocale = "en";
    }
  }
}
