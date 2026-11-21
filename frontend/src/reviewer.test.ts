import { describe, expect, it } from "vitest";

import { firstName, isValidReviewerId, loadReviewer, reviewerIdFor, saveReviewer } from "./reviewer";

describe("reviewer", () => {
  it.each([
    ["Faisa Ahmed", "faisa.ahmed"],
    ["  Maria  ", "maria"],
    ["Øystein Lærum", "oystein.laerum"],
    ["José-María O'Neil", "jose-maria.oneil"],
    ["李", ""],
  ])("derives a reviewer ID from %s", (name, expected) => {
    expect(reviewerIdFor(name)).toBe(expected);
  });

  it("keeps derived IDs within the API's rule", () => {
    expect(isValidReviewerId(reviewerIdFor("A".repeat(100)))).toBe(true);
    expect(isValidReviewerId("faisa ahmed")).toBe(false);
  });

  it("greets by the first name", () => {
    expect(firstName(" Maria Holm ")).toBe("Maria");
  });

  it("remembers the reviewer in this browser and rejects unusable stored values", () => {
    expect(loadReviewer()).toBeNull();
    saveReviewer({ displayName: "Maria", reviewerId: "maria" });
    expect(loadReviewer()).toEqual({ displayName: "Maria", reviewerId: "maria" });
    window.localStorage.setItem("leadops.reviewer", JSON.stringify({ displayName: "X", reviewerId: "a b" }));
    expect(loadReviewer()).toBeNull();
    window.localStorage.setItem("leadops.reviewer", "{not json");
    expect(loadReviewer()).toBeNull();
  });
});
