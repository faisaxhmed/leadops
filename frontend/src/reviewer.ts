/** The person using this browser. Entered once and kept in this browser only. It is a
 * self-declared name, not a login: it greets the person and is recorded as the reviewer
 * of every decision made here. */
export interface Reviewer {
  displayName: string;
  reviewerId: string;
}

const STORAGE_KEY = "leadops.reviewer";
// The reviewer ID rule the API applies (letters, digits, ".", "_" and "-", 1 to 64).
const REVIEWER_ID = /^[A-Za-z0-9._-]{1,64}$/;

export function isValidReviewerId(value: string): boolean {
  return REVIEWER_ID.test(value);
}

/** A reviewer ID from a display name: accents removed, lowercase, words joined by dots,
 * any other character dropped. Empty when nothing usable is left. */
export function reviewerIdFor(displayName: string): string {
  return displayName
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/ø/gi, "o")
    .replace(/æ/gi, "ae")
    .replace(/å/gi, "a")
    .toLowerCase()
    .trim()
    .split(/\s+/)
    .map((word) => word.replace(/[^a-z0-9_-]/g, ""))
    .filter(Boolean)
    .join(".")
    .slice(0, 64);
}

export function firstName(displayName: string): string {
  return displayName.trim().split(/\s+/)[0] ?? "";
}

export function loadReviewer(): Reviewer | null {
  try {
    const stored = window.localStorage.getItem(STORAGE_KEY);
    if (!stored) return null;
    const parsed = JSON.parse(stored) as Partial<Reviewer>;
    if (
      typeof parsed.displayName === "string" &&
      parsed.displayName.trim() &&
      typeof parsed.reviewerId === "string" &&
      isValidReviewerId(parsed.reviewerId)
    ) {
      return { displayName: parsed.displayName.trim(), reviewerId: parsed.reviewerId };
    }
  } catch {
    // Storage unavailable or unreadable: ask again.
  }
  return null;
}

export function saveReviewer(reviewer: Reviewer): boolean {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(reviewer));
    return true;
  } catch {
    return false;
  }
}
